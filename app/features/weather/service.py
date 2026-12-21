"""Isolated Open-Meteo service with fixed endpoints and bounded in-memory state.

Endpoint paths and field mappings follow the requested integration contract; external
documentation was unavailable during implementation, so every payload is validated
defensively and unknown/missing values remain ``None`` rather than being fabricated.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
import time
import unicodedata
from collections import OrderedDict
from datetime import date, datetime, timezone
from typing import Any, Callable, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.features.weather.cache import BoundedTTLCache
from app.features.weather.errors import (
    WeatherHTTPError,
    WeatherInputError,
    WeatherLocationError,
    WeatherPayloadError,
    WeatherResponseTooLarge,
    WeatherTimeoutError,
    WeatherTransportError,
)
from app.features.weather.schemas import (
    AirQuality,
    GeocodingCandidate,
    LocationSearchResult,
    TemperatureUnit,
    WeatherCurrent,
    WeatherDay,
    WeatherForecast,
    WeatherLocation,
)

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"

GEOCODING_CACHE_TTL_SECONDS = 24 * 60 * 60
CURRENT_CACHE_TTL_SECONDS = 10 * 60
FORECAST_CACHE_TTL_SECONDS = 30 * 60
AIR_QUALITY_CACHE_TTL_SECONDS = 30 * 60
MAX_LOCATION_QUERY_LENGTH = 100
MAX_FORECAST_DAYS = 7
MAX_RESPONSE_BODY_BYTES = 512 * 1024
MAX_GEOCODING_NAME_LENGTH = 128
MAX_GEOCODING_ADMIN_LENGTH = 128
MAX_GEOCODING_COUNTRY_LENGTH = 128
MAX_GEOCODING_COUNTRY_CODE_LENGTH = 3
MAX_GEOCODING_TIMEZONE_LENGTH = 64
DEFAULT_LOCATION_TTL_SECONDS = 24 * 60 * 60
DEFAULT_LOCATION_REGISTRY_SIZE = 512
DEFAULT_WEATHER_CACHE_SIZE = 256
DEFAULT_MAX_CONCURRENT_REQUESTS = 4
DEFAULT_REQUEST_TIMEOUT_SECONDS = 8.0

_URL_INPUT_CHARS = frozenset(":/?#[]@\\")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WEATHER_CODES: dict[int, tuple[str, str]] = {
    0: ("Trời quang", "☀️"),
    1: ("Ít mây", "🌤️"),
    2: ("Có mây từng đợt", "⛅"),
    3: ("Nhiều mây", "☁️"),
    45: ("Sương mù", "🌫️"),
    48: ("Sương mù đóng băng", "🌫️"),
    51: ("Mưa phùn nhẹ", "🌦️"),
    53: ("Mưa phùn vừa", "🌦️"),
    55: ("Mưa phùn dày", "🌧️"),
    56: ("Mưa phùn đóng băng nhẹ", "🌧️"),
    57: ("Mưa phùn đóng băng dày", "🌧️"),
    61: ("Mưa nhẹ", "🌦️"),
    63: ("Mưa vừa", "🌧️"),
    65: ("Mưa lớn", "🌧️"),
    66: ("Mưa đóng băng nhẹ", "🌧️"),
    67: ("Mưa đóng băng lớn", "🌧️"),
    71: ("Tuyết rơi nhẹ", "🌨️"),
    73: ("Tuyết rơi vừa", "🌨️"),
    75: ("Tuyết rơi dày", "❄️"),
    77: ("Hạt tuyết", "🌨️"),
    80: ("Mưa rào nhẹ", "🌦️"),
    81: ("Mưa rào vừa", "🌧️"),
    82: ("Mưa rào lớn", "⛈️"),
    85: ("Mưa tuyết nhẹ", "🌨️"),
    86: ("Mưa tuyết lớn", "❄️"),
    95: ("Dông", "⛈️"),
    96: ("Dông có mưa đá nhẹ", "⛈️"),
    99: ("Dông có mưa đá lớn", "⛈️"),
}

def describe_weather_code(code: int | None) -> tuple[str | None, str | None]:
    """Return a known WMO-style description/emoji, without guessing unknown codes."""
    if code is None:
        return None, None
    return _WEATHER_CODES.get(code, (None, None))


def default_timezone_for_location(
    name: str,
    country_code: str | None = None,
    country: str | None = None,
) -> str | None:
    """Return the Vietnam default only when country metadata confirms Vietnam."""
    decomposed = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", str(name or "")).casefold())
    normalized_name = " ".join("".join(ch for ch in decomposed if not unicodedata.combining(ch)).split())
    normalized_country = " ".join(str(country or "").casefold().split())
    normalized_country_code = str(country_code or "").strip().upper()
    country_code_known = bool(normalized_country_code)
    country_name_known = bool(normalized_country)
    country_code_is_vietnam = normalized_country_code == "VN"
    country_name_is_vietnam = normalized_country in {"vietnam", "viet nam"}
    country_metadata_conflicts = (
        (country_code_known and not country_code_is_vietnam)
        or (country_name_known and not country_name_is_vietnam)
    )
    is_verified_vietnam = (
        not country_metadata_conflicts
        and (country_code_is_vietnam or country_name_is_vietnam)
    )
    if is_verified_vietnam and normalized_name in {
        "ho chi minh city",
        "ho chi minh",
        "thanh pho ho chi minh",
        "hanoi",
        "ha noi",
        "thu do ha noi",
    }:
        return "Asia/Ho_Chi_Minh"
    return None


def _normalize_query(query: str) -> str:
    if not isinstance(query, str):
        raise WeatherInputError("Location search must be text.")
    unicode_normalized = unicodedata.normalize("NFKC", query)
    if _CONTROL_CHAR_RE.search(unicode_normalized):
        raise WeatherInputError("Location search contains URL or control characters.")
    if len(unicode_normalized) > MAX_LOCATION_QUERY_LENGTH:
        raise WeatherInputError(f"Location search must not exceed {MAX_LOCATION_QUERY_LENGTH} characters.")
    normalized = " ".join(unicode_normalized.split()).strip()
    if not normalized:
        raise WeatherInputError("Location search cannot be empty.")
    if len(normalized) > MAX_LOCATION_QUERY_LENGTH:
        raise WeatherInputError(f"Location search must not exceed {MAX_LOCATION_QUERY_LENGTH} characters.")
    if any(char in _URL_INPUT_CHARS for char in normalized):
        raise WeatherInputError("Location search contains URL or control characters.")
    if re.search(r"(?i)\b(?:https?://|www\.)", normalized) or re.fullmatch(
        r"(?i)(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?", normalized
    ):
        raise WeatherInputError("Location search cannot be a URL.")
    return normalized


def _normalize_unit(unit: TemperatureUnit | str) -> TemperatureUnit:
    if isinstance(unit, TemperatureUnit):
        return unit
    if isinstance(unit, str):
        value = unit.strip().casefold()
        if value in {"c", "celsius", "°c"}:
            return TemperatureUnit.CELSIUS
        if value in {"f", "fahrenheit", "°f"}:
            return TemperatureUnit.FAHRENHEIT
    raise WeatherInputError("Temperature unit must be Celsius or Fahrenheit.")


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _integer(value: Any) -> int | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _valid_timezone(value: Any) -> tuple[str, ZoneInfo]:
    if not isinstance(value, str) or not value.strip():
        raise WeatherPayloadError("Provider response omitted a valid timezone.")
    timezone_name = value.strip()
    try:
        return timezone_name, ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise WeatherPayloadError("Provider response contained an unknown timezone.") from exc


def _local_datetime(value: Any, tz: ZoneInfo) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(tz)
    localized = parsed.replace(tzinfo=tz)
    # A naive local hour in a DST gap is not a real instant; don't shift it silently.
    if localized.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) != parsed:
        return None
    # A repeated local hour has two possible UTC instants. Without an explicit offset,
    # refuse to guess which one a provider value represents.
    alternate = localized.replace(fold=1)
    if localized.utcoffset() != alternate.utcoffset():
        return None
    return localized


def _now_utc(now_fn: Callable[[], datetime]) -> datetime:
    now = now_fn()
    if now.tzinfo is None:
        # An injected naive clock is explicitly interpreted as UTC, never as server-local time.
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _field_array(container: dict[str, Any], key: str) -> list[Any]:
    value = container.get(key)
    return value if isinstance(value, list) else []


def _bounded_provider_text(value: Any, max_length: int) -> tuple[str | None, bool]:
    """Normalize one untrusted provider string and report whether it exceeded its cap."""
    if not isinstance(value, str):
        return None, False
    # Bound normalization work as well as the retained value. A small amount of
    # surrounding whitespace is allowed to normalize away, but never a body-sized field.
    if len(value) > max_length * 4 + 16:
        return None, True
    normalized = unicodedata.normalize("NFKC", value)
    normalized = "".join(
        " " if unicodedata.category(char) in {"Cc", "Cf", "Cs"} else char
        for char in normalized
    )
    normalized = " ".join(normalized.split())
    if len(normalized) > max_length:
        return None, True
    return normalized or None, False


def _candidate_signature(candidate: GeocodingCandidate) -> tuple[Any, ...]:
    return (
        candidate.name,
        candidate.admin,
        candidate.country,
        candidate.latitude,
        candidate.longitude,
        candidate.timezone,
        candidate.country_code,
    )


class WeatherService:
    """Open-Meteo core; owns caches and registries, but never creates/closes the HTTPX client."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        max_response_body_bytes: int = MAX_RESPONSE_BODY_BYTES,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
        cache_max_entries: int = DEFAULT_WEATHER_CACHE_SIZE,
        location_registry_max_entries: int = DEFAULT_LOCATION_REGISTRY_SIZE,
        location_ttl_seconds: float = DEFAULT_LOCATION_TTL_SECONDS,
        geocoding_cache_ttl_seconds: float = GEOCODING_CACHE_TTL_SECONDS,
        current_cache_ttl_seconds: float = CURRENT_CACHE_TTL_SECONDS,
        forecast_cache_ttl_seconds: float = FORECAST_CACHE_TTL_SECONDS,
        air_quality_cache_ttl_seconds: float = AIR_QUALITY_CACHE_TTL_SECONDS,
        monotonic_fn: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if not isinstance(client, httpx.AsyncClient):
            raise TypeError("WeatherService requires an injected httpx.AsyncClient.")
        if request_timeout_seconds <= 0 or max_response_body_bytes < 1 or max_concurrent_requests < 1:
            raise ValueError("Weather request limits must be positive.")
        if location_registry_max_entries < 1 or location_ttl_seconds <= 0:
            raise ValueError("Location registry limits must be positive.")
        self._client = client
        self._request_timeout_seconds = float(request_timeout_seconds)
        self._max_response_body_bytes = int(max_response_body_bytes)
        self._request_semaphore = asyncio.Semaphore(int(max_concurrent_requests))
        self._monotonic = monotonic_fn
        self._now_fn = now_fn
        self._geocoding_cache_ttl = float(geocoding_cache_ttl_seconds)
        self._current_cache_ttl = float(current_cache_ttl_seconds)
        self._forecast_cache_ttl = float(forecast_cache_ttl_seconds)
        self._air_quality_cache_ttl = float(air_quality_cache_ttl_seconds)
        self._location_ttl = float(location_ttl_seconds)
        self._location_registry_max_entries = int(location_registry_max_entries)
        self._geocoding_cache: BoundedTTLCache[str, LocationSearchResult] = BoundedTTLCache(
            max_entries=cache_max_entries,
            monotonic_fn=monotonic_fn,
        )
        self._weather_cache: BoundedTTLCache[tuple[Any, ...], object] = BoundedTTLCache(
            max_entries=cache_max_entries,
            monotonic_fn=monotonic_fn,
        )
        self._locations: OrderedDict[str, tuple[float, WeatherLocation]] = OrderedDict()
        self._location_lock = asyncio.Lock()
        self._verified_candidates: OrderedDict[tuple[Any, ...], float] = OrderedDict()
        self._verified_candidates_lock = asyncio.Lock()
        self._verified_candidate_max_entries = max(32, int(cache_max_entries) * 10)

    async def _request_json(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        """Read one bounded provider response using the injected client and fixed endpoint."""
        if endpoint not in {GEOCODING_URL, FORECAST_URL, AIR_QUALITY_URL}:
            raise WeatherTransportError("Weather provider endpoint is not allowlisted.")
        try:
            async with self._request_semaphore:
                async with self._client.stream(
                    "GET",
                    endpoint,
                    params=params,
                    timeout=self._request_timeout_seconds,
                    headers={"Accept-Encoding": "identity"},
                    follow_redirects=False,
                ) as response:
                    response.raise_for_status()
                    content_encoding = response.headers.get("content-encoding", "identity").strip().casefold()
                    if content_encoding not in {"", "identity"}:
                        raise WeatherPayloadError("Compressed provider responses are not accepted.")
                    content_length = response.headers.get("content-length")
                    if content_length:
                        try:
                            if int(content_length) > self._max_response_body_bytes:
                                raise WeatherResponseTooLarge("Provider response exceeded the configured body limit.")
                        except ValueError:
                            pass
                    body = bytearray()
                    # Compression is disabled/rejected above, so decoded iteration is
                    # byte-identical to the streamed wire body and also supports HTTPX
                    # MockTransport responses whose in-memory content is pre-consumed.
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > self._max_response_body_bytes:
                            raise WeatherResponseTooLarge("Provider response exceeded the configured body limit.")
                        body.extend(chunk)
        except WeatherResponseTooLarge:
            raise
        except httpx.TimeoutException as exc:
            raise WeatherTimeoutError("Weather provider request timed out.") from exc
        except httpx.HTTPStatusError as exc:
            raise WeatherHTTPError(exc.response.status_code) from exc
        except httpx.RequestError as exc:
            raise WeatherTransportError("Weather provider request failed.") from exc

        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
            raise WeatherPayloadError("Provider response was not valid JSON.") from exc
        if not isinstance(payload, dict):
            raise WeatherPayloadError("Provider response must be a JSON object.")
        return payload

    async def _remember_candidates(self, candidates: tuple[GeocodingCandidate, ...]) -> None:
        async with self._verified_candidates_lock:
            now = self._monotonic()
            for signature, expiry in list(self._verified_candidates.items()):
                if expiry <= now:
                    self._verified_candidates.pop(signature, None)
            for candidate in candidates:
                signature = _candidate_signature(candidate)
                self._verified_candidates.pop(signature, None)
                self._verified_candidates[signature] = now + self._geocoding_cache_ttl
            while len(self._verified_candidates) > self._verified_candidate_max_entries:
                self._verified_candidates.popitem(last=False)

    async def search_location(
        self, query: str, *, language: str = "en", country_code: str | None = None,
    ) -> LocationSearchResult:
        """Search city names or postcodes through the fixed geocoding endpoint only."""
        normalized_query = _normalize_query(query)
        if not re.fullmatch(r"[a-z]{2,3}", language):
            raise WeatherInputError("Unsupported geocoding language.")
        if country_code is not None and not re.fullmatch(r"[A-Z]{2}", country_code):
            raise WeatherInputError("Invalid geocoding country code.")
        cache_key = f"{language}:{country_code or ''}:{normalized_query.casefold()}"
        cached = await self._geocoding_cache.get(cache_key)
        if cached is not None:
            await self._remember_candidates(cached.candidates)
            return cached

        params = {"name": normalized_query, "count": 10, "language": language, "format": "json"}
        if country_code:
            params["countryCode"] = country_code
        payload = await self._request_json(GEOCODING_URL, params)
        # Open-Meteo omits results when a valid search has no hits.
        if "results" not in payload and not (
            set(payload) == {"generationtime_ms"} and _number(payload["generationtime_ms"]) is not None
        ):
            raise WeatherPayloadError("Geocoding response omitted the results field.")
        raw_results = payload.get("results")
        had_oversized_field = False
        if raw_results is None:
            candidates: tuple[GeocodingCandidate, ...] = ()
        elif not isinstance(raw_results, list):
            raise WeatherPayloadError("Geocoding response results must be a list or null.")
        else:
            normalized: list[GeocodingCandidate] = []
            for raw in raw_results:
                if not isinstance(raw, dict):
                    continue
                name, name_oversized = _bounded_provider_text(
                    raw.get("name"), MAX_GEOCODING_NAME_LENGTH
                )
                admin, admin_oversized = _bounded_provider_text(
                    raw.get("admin1"), MAX_GEOCODING_ADMIN_LENGTH
                )
                country, country_oversized = _bounded_provider_text(
                    raw.get("country"), MAX_GEOCODING_COUNTRY_LENGTH
                )
                country_code, country_code_oversized = _bounded_provider_text(
                    raw.get("country_code"), MAX_GEOCODING_COUNTRY_CODE_LENGTH
                )
                timezone_name, timezone_oversized = _bounded_provider_text(
                    raw.get("timezone"), MAX_GEOCODING_TIMEZONE_LENGTH
                )
                if any(
                    (
                        name_oversized,
                        admin_oversized,
                        country_oversized,
                        country_code_oversized,
                        timezone_oversized,
                    )
                ):
                    had_oversized_field = True
                    continue
                latitude = _number(raw.get("latitude"))
                longitude = _number(raw.get("longitude"))
                if (
                    name is None
                    or latitude is None
                    or longitude is None
                    or not -90 <= latitude <= 90
                    or not -180 <= longitude <= 180
                ):
                    continue
                normalized.append(
                    GeocodingCandidate(
                        name=name,
                        admin=admin,
                        country=country,
                        latitude=latitude,
                        longitude=longitude,
                        timezone=timezone_name,
                        country_code=country_code,
                        feature_code=_bounded_provider_text(raw.get("feature_code"), 16)[0],
                        population=population if type(population := raw.get("population")) is int
                        and 0 <= population <= 2_000_000_000 else None,
                    )
                )
                if len(normalized) == 10:
                    break
            candidates = tuple(normalized)

        result = LocationSearchResult(query=normalized_query, candidates=candidates)
        # Do not retain an empty cache entry for a response made entirely of oversized
        # candidate fields. Ordinary empty search results remain cacheable as before.
        if candidates or not had_oversized_field:
            await self._geocoding_cache.set(cache_key, result, ttl_seconds=self._geocoding_cache_ttl)
        await self._remember_candidates(candidates)
        return result

    async def register_location(self, candidate: GeocodingCandidate) -> WeatherLocation:
        """Issue an opaque ID only for an exact candidate returned by a successful search."""
        if not isinstance(candidate, GeocodingCandidate):
            raise WeatherLocationError("Only a geocoding candidate can be registered.")
        signature = _candidate_signature(candidate)
        async with self._verified_candidates_lock:
            now = self._monotonic()
            expiry = self._verified_candidates.get(signature)
            if expiry is None or expiry <= now:
                self._verified_candidates.pop(signature, None)
                raise WeatherLocationError("Location candidate is not verified or has expired.")
            self._verified_candidates.move_to_end(signature)

        timezone_name = default_timezone_for_location(
            candidate.name,
            candidate.country_code,
            candidate.country,
        ) or candidate.timezone
        if timezone_name is None:
            raise WeatherLocationError("Verified location is missing a usable timezone.")
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise WeatherLocationError("Verified location timezone is unknown.") from exc
        if (
            not math.isfinite(candidate.latitude)
            or not math.isfinite(candidate.longitude)
            or not -90 <= candidate.latitude <= 90
            or not -180 <= candidate.longitude <= 180
        ):
            raise WeatherLocationError("Verified location coordinates are invalid.")

        location = WeatherLocation(
            location_id=secrets.token_urlsafe(24),
            name=candidate.name,
            admin=candidate.admin,
            country=candidate.country,
            latitude=candidate.latitude,
            longitude=candidate.longitude,
            timezone=timezone_name,
        )
        async with self._location_lock:
            self._purge_locations_locked(self._monotonic())
            self._locations.pop(location.location_id, None)
            self._locations[location.location_id] = (self._monotonic() + self._location_ttl, location)
            while len(self._locations) > self._location_registry_max_entries:
                self._locations.popitem(last=False)
        return location

    def _purge_locations_locked(self, now: float) -> None:
        expired = [key for key, (expires_at, _) in self._locations.items() if expires_at <= now]
        for key in expired:
            self._locations.pop(key, None)

    async def resolve_location_id(self, location_id: str) -> WeatherLocation:
        """Resolve a server-issued opaque ID, rejecting unknown and expired identifiers."""
        if not isinstance(location_id, str) or not location_id or len(location_id) > 128:
            raise WeatherLocationError("Unknown or expired location ID.")
        async with self._location_lock:
            self._purge_locations_locked(self._monotonic())
            entry = self._locations.get(location_id)
            if entry is None:
                raise WeatherLocationError("Unknown or expired location ID.")
            self._locations.move_to_end(location_id)
            return entry[1]

    async def _require_verified_location(self, location: WeatherLocation) -> WeatherLocation:
        if not isinstance(location, WeatherLocation):
            raise WeatherLocationError("Weather requests require a verified WeatherLocation.")
        async with self._location_lock:
            self._purge_locations_locked(self._monotonic())
            entry = self._locations.get(location.location_id)
            if entry is None or entry[1] is not location:
                raise WeatherLocationError("Unknown, expired, or unverified location.")
            self._locations.move_to_end(location.location_id)
            return entry[1]

    def _cache_key(
        self,
        kind: str,
        location: WeatherLocation,
        *,
        unit: TemperatureUnit | None = None,
        days: int | None = None,
    ) -> tuple[Any, ...]:
        return (
            kind,
            location.location_id,
            location.latitude,
            location.longitude,
            location.timezone,
            unit.value if unit is not None else None,
            days,
        )

    def _location_params(self, location: WeatherLocation) -> dict[str, Any]:
        return {
            "latitude": location.latitude,
            "longitude": location.longitude,
            "timezone": "auto",
        }

    def _retrieved_at(self) -> datetime:
        return _now_utc(self._now_fn)

    async def current(
        self,
        location: WeatherLocation,
        *,
        unit: TemperatureUnit | str = TemperatureUnit.CELSIUS,
    ) -> WeatherCurrent:
        verified = await self._require_verified_location(location)
        resolved_unit = _normalize_unit(unit)
        key = self._cache_key("current", verified, unit=resolved_unit)
        cached = await self._weather_cache.get(key)
        if cached is not None:
            return cast(WeatherCurrent, cached)

        params = self._location_params(verified)
        params.update(
            {
                "current": (
                    "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,"
                    "weather_code,uv_index,precipitation,pressure_msl"
                ),
                "daily": "sunrise,sunset",
                "temperature_unit": resolved_unit.value,
                "wind_speed_unit": "kmh",
                "precipitation_unit": "mm",
            }
        )
        payload = await self._request_json(FORECAST_URL, params)
        timezone_name, tz = _valid_timezone(payload.get("timezone"))
        raw_current = payload.get("current")
        if not isinstance(raw_current, dict):
            raise WeatherPayloadError("Forecast response omitted the current data object.")
        raw_daily = payload.get("daily")
        daily = raw_daily if isinstance(raw_daily, dict) else {}
        daily_sunrise = _field_array(daily, "sunrise")
        daily_sunset = _field_array(daily, "sunset")
        code = _integer(raw_current.get("weather_code"))
        description, emoji = describe_weather_code(code)
        result = WeatherCurrent(
            location_id=verified.location_id,
            timezone=timezone_name,
            unit=resolved_unit,
            time=_local_datetime(raw_current.get("time"), tz),
            temperature=_number(raw_current.get("temperature_2m")),
            apparent_temperature=_number(raw_current.get("apparent_temperature")),
            humidity=_number(raw_current.get("relative_humidity_2m")),
            wind_speed=_number(raw_current.get("wind_speed_10m")),
            weather_code=code,
            weather_description=description,
            weather_emoji=emoji,
            uv_index=_number(raw_current.get("uv_index")),
            precipitation=_number(raw_current.get("precipitation")),
            pressure=_number(raw_current.get("pressure_msl")),
            sunrise=_local_datetime(daily_sunrise[0] if daily_sunrise else None, tz),
            sunset=_local_datetime(daily_sunset[0] if daily_sunset else None, tz),
            retrieved_at=self._retrieved_at(),
        )
        await self._weather_cache.set(key, result, ttl_seconds=self._current_cache_ttl)
        return result

    async def forecast(
        self,
        location: WeatherLocation,
        *,
        days: int = MAX_FORECAST_DAYS,
        unit: TemperatureUnit | str = TemperatureUnit.CELSIUS,
    ) -> WeatherForecast:
        verified = await self._require_verified_location(location)
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_FORECAST_DAYS:
            raise WeatherInputError(f"Forecast days must be between 1 and {MAX_FORECAST_DAYS}.")
        resolved_unit = _normalize_unit(unit)
        key = self._cache_key("forecast", verified, unit=resolved_unit, days=days)
        cached = await self._weather_cache.get(key)
        if cached is not None:
            return cast(WeatherForecast, cached)

        params = self._location_params(verified)
        params.update(
            {
                "daily": (
                    "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                    "precipitation_probability_max,uv_index_max,sunrise,sunset"
                ),
                "forecast_days": min(days, MAX_FORECAST_DAYS),
                "temperature_unit": resolved_unit.value,
                "wind_speed_unit": "kmh",
                "precipitation_unit": "mm",
            }
        )
        payload = await self._request_json(FORECAST_URL, params)
        timezone_name, tz = _valid_timezone(payload.get("timezone"))
        raw_daily = payload.get("daily")
        if not isinstance(raw_daily, dict):
            raise WeatherPayloadError("Forecast response omitted the daily data object.")

        raw_dates = _field_array(raw_daily, "time")[:days]
        forecast_days: list[WeatherDay] = []
        for index, raw_date in enumerate(raw_dates):
            if not isinstance(raw_date, str):
                continue
            try:
                local_date = date.fromisoformat(raw_date)
            except ValueError:
                continue
            code = _integer(_field_array(raw_daily, "weather_code")[index]) if index < len(_field_array(raw_daily, "weather_code")) else None
            description, emoji = describe_weather_code(code)
            forecast_days.append(
                WeatherDay(
                    date=local_date,
                    temperature_min=_number(_field_array(raw_daily, "temperature_2m_min")[index])
                    if index < len(_field_array(raw_daily, "temperature_2m_min"))
                    else None,
                    temperature_max=_number(_field_array(raw_daily, "temperature_2m_max")[index])
                    if index < len(_field_array(raw_daily, "temperature_2m_max"))
                    else None,
                    precipitation_sum=_number(_field_array(raw_daily, "precipitation_sum")[index])
                    if index < len(_field_array(raw_daily, "precipitation_sum"))
                    else None,
                    precipitation_probability_max=_number(
                        _field_array(raw_daily, "precipitation_probability_max")[index]
                    ) if index < len(_field_array(raw_daily, "precipitation_probability_max")) else None,
                    uv_index_max=_number(_field_array(raw_daily, "uv_index_max")[index])
                    if index < len(_field_array(raw_daily, "uv_index_max"))
                    else None,
                    weather_code=code,
                    weather_description=description,
                    weather_emoji=emoji,
                    sunrise=_local_datetime(_field_array(raw_daily, "sunrise")[index], tz)
                    if index < len(_field_array(raw_daily, "sunrise"))
                    else None,
                    sunset=_local_datetime(_field_array(raw_daily, "sunset")[index], tz)
                    if index < len(_field_array(raw_daily, "sunset"))
                    else None,
                )
            )
        result = WeatherForecast(
            location_id=verified.location_id,
            timezone=timezone_name,
            unit=resolved_unit,
            days=tuple(forecast_days[:MAX_FORECAST_DAYS]),
            retrieved_at=self._retrieved_at(),
        )
        await self._weather_cache.set(key, result, ttl_seconds=self._forecast_cache_ttl)
        return result

    async def air_quality(self, location: WeatherLocation) -> AirQuality:
        verified = await self._require_verified_location(location)
        key = self._cache_key("air_quality", verified)
        cached = await self._weather_cache.get(key)
        if cached is not None:
            return cast(AirQuality, cached)

        params = self._location_params(verified)
        params.update(
            {
                "hourly": "us_aqi,pm2_5,pm10,ozone",
                "past_days": 1,
                "forecast_days": 1,
            }
        )
        payload = await self._request_json(AIR_QUALITY_URL, params)
        timezone_name, tz = _valid_timezone(payload.get("timezone"))
        raw_hourly = payload.get("hourly")
        if not isinstance(raw_hourly, dict):
            raise WeatherPayloadError("Air quality response omitted the hourly data object.")
        raw_times = _field_array(raw_hourly, "time")
        now = _now_utc(self._now_fn)
        selected_index: int | None = None
        selected_instant: datetime | None = None
        for index, raw_time in enumerate(raw_times):
            local_time = _local_datetime(raw_time, tz)
            if local_time is None:
                continue
            instant = local_time.astimezone(timezone.utc)
            if instant <= now and (selected_instant is None or instant > selected_instant):
                selected_index = index
                selected_instant = instant

        def hourly_value(field: str) -> float | None:
            values = _field_array(raw_hourly, field)
            if selected_index is None or selected_index >= len(values):
                return None
            return _number(values[selected_index])

        result = AirQuality(
            location_id=verified.location_id,
            timezone=timezone_name,
            time=selected_instant.astimezone(tz) if selected_instant is not None else None,
            us_aqi=hourly_value("us_aqi"),
            pm2_5=hourly_value("pm2_5"),
            pm10=hourly_value("pm10"),
            ozone=hourly_value("ozone"),
            retrieved_at=self._retrieved_at(),
        )
        await self._weather_cache.set(key, result, ttl_seconds=self._air_quality_cache_ttl)
        return result

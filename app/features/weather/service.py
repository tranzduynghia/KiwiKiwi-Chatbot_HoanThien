"""Isolated Open-Meteo service with fixed endpoints and bounded in-memory state."""

from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
import time
import unicodedata
from collections import Counter, OrderedDict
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
    WeatherHour,
    WeatherLocation,
)
from app.features.weather.semantics import (
    ValueStatus,
    WEATHER_FIELD_DICTIONARY,
    canonicalize_weather_payload,
    describe_wmo,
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
MAX_HOURLY_ROWS_PER_LOCAL_DAY = 25
AIR_QUALITY_MAX_HOURLY_ROWS = 2 * MAX_HOURLY_ROWS_PER_LOCAL_DAY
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
DEFAULT_MAX_ADMITTED_REQUESTS = 12
MAX_ADMITTED_REQUESTS_HARD_CAP = 16
DEFAULT_REQUEST_TIMEOUT_SECONDS = 8.0
DEFAULT_GEOCODING_TIMEOUT_SECONDS = 2.5
MAX_GEOCODING_RESULTS = 25
MAX_GEOCODING_INFLIGHT = 32
HOURLY_WEATHER_API_FIELDS = (
    "temperature_2m",
    "apparent_temperature",
    "relative_humidity_2m",
    "precipitation_probability",
    "precipitation",
    "weather_code",
    "wind_speed_10m",
    "wind_gusts_10m",
    "uv_index",
)
HOURLY_WEATHER_SEMANTICS = (
    ("temperature", "temperature_2m", "number"),
    ("apparent_temperature", "apparent_temperature", "number"),
    ("humidity", "relative_humidity_2m", "number"),
    ("precipitation_probability", "precipitation_probability", "number"),
    ("precipitation", "precipitation", "number"),
    ("weather_code", "weather_code", "integer"),
    ("wind_speed", "wind_speed_10m", "number"),
    ("wind_gusts", "wind_gusts_10m", "number"),
    ("uv_index", "uv_index", "number"),
)

_URL_INPUT_CHARS = frozenset(":/?#[]@\\")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
def describe_weather_code(code: int | None) -> tuple[str | None, str | None]:
    """Return a bilingual-table WMO description; unknown numeric codes remain visible."""
    return describe_wmo(code, locale="vi")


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


def _local_hour_datetime(
    value: Any,
    tz: ZoneInfo,
    *,
    duplicate_ordinal: int = 0,
    duplicate_count: int = 1,
) -> datetime | None:
    """Resolve provider local hourly times, retaining both real fall-back DST slots."""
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

    first = parsed.replace(tzinfo=tz, fold=0)
    second = parsed.replace(tzinfo=tz, fold=1)
    first_valid = first.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) == parsed
    second_valid = second.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) == parsed
    if not first_valid and not second_valid:
        return None
    if first.utcoffset() != second.utcoffset():
        # A provider's repeated local wall-clock label is only unambiguous when both
        # real slots appear in its ordered series. Never guess a lone fall-back slot.
        if duplicate_count != 2 or duplicate_ordinal not in (0, 1):
            return None
        return first if duplicate_ordinal == 0 else second
    return first if first_valid else second


def _hourly_rows(
    canonical: Any,
    raw_hourly: dict[str, Any],
    raw_hourly_units: Any,
    tz: ZoneInfo,
) -> tuple[tuple[WeatherHour, ...], tuple[tuple[str, str], ...], bool]:
    """Build bounded hourly DTO rows from same-index canonical provider values."""
    count = canonical.row_count("hourly")
    raw_times = raw_hourly.get("time")
    timestamp_values = raw_times[:count] if isinstance(raw_times, list) else []
    duplicate_counts = Counter(value for value in timestamp_values if isinstance(value, str))
    duplicate_seen: Counter[str] = Counter()
    rows: list[WeatherHour] = []

    for index in range(count):
        timestamp_item = canonical.get("hourly", "time", index)
        raw_timestamp = timestamp_item.value if timestamp_item.status == ValueStatus.VALUE else None
        duplicate_ordinal = duplicate_seen[raw_timestamp] if isinstance(raw_timestamp, str) else 0
        if isinstance(raw_timestamp, str):
            duplicate_seen[raw_timestamp] += 1
        timestamp = _local_hour_datetime(
            raw_timestamp,
            tz,
            duplicate_ordinal=duplicate_ordinal,
            duplicate_count=duplicate_counts.get(raw_timestamp, 1) if isinstance(raw_timestamp, str) else 1,
        )
        values: dict[str, float | int | None] = {}
        missing: list[str] = []
        null: list[str] = []
        invalid: list[str] = []
        unsupported: list[str] = []
        for semantic_name, _api_field, value_kind in HOURLY_WEATHER_SEMANTICS:
            item = canonical.get("hourly", semantic_name, index)
            if item.status == ValueStatus.VALUE:
                values[semantic_name] = _integer(item.value) if value_kind == "integer" else _number(item.value)
                if values[semantic_name] is None:
                    invalid.append(semantic_name)
            elif item.status == ValueStatus.NULL:
                values[semantic_name] = None
                null.append(semantic_name)
            elif item.status == ValueStatus.MODEL_UNSUPPORTED:
                values[semantic_name] = None
                unsupported.append(semantic_name)
            elif item.status == ValueStatus.INVALID:
                values[semantic_name] = None
                invalid.append(semantic_name)
            else:
                values[semantic_name] = None
                missing.append(semantic_name)
        rows.append(WeatherHour(
            index=index,
            time=timestamp,
            temperature=values["temperature"],
            apparent_temperature=values["apparent_temperature"],
            humidity=values["humidity"],
            precipitation_probability=values["precipitation_probability"],
            precipitation=values["precipitation"],
            weather_code=values["weather_code"],
            wind_speed=values["wind_speed"],
            wind_gusts=values["wind_gusts"],
            uv_index=values["uv_index"],
            missing_fields=tuple(missing),
            null_fields=tuple(null),
            invalid_fields=tuple(invalid),
            unsupported_fields=tuple(unsupported),
        ))

    unit_map = raw_hourly_units if isinstance(raw_hourly_units, dict) else {}
    units_list: list[tuple[str, str]] = []
    for _semantic_name, api_field, _value_kind in HOURLY_WEATHER_SEMANTICS:
        unit, _oversized = _bounded_provider_text(unit_map.get(api_field), 32)
        if unit is not None:
            units_list.append((api_field, unit))
    units = tuple(units_list)
    units_verified = all(field in dict(units) for field in HOURLY_WEATHER_API_FIELDS)
    return tuple(rows), units, units_verified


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
        candidate.feature_code,
        candidate.population,
        candidate.provider_id,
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
        max_admitted_requests: int = DEFAULT_MAX_ADMITTED_REQUESTS,
        geocoding_timeout_seconds: float = DEFAULT_GEOCODING_TIMEOUT_SECONDS,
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
        if (request_timeout_seconds <= 0 or geocoding_timeout_seconds <= 0
                or max_response_body_bytes < 1 or max_concurrent_requests < 1
                or max_admitted_requests < max_concurrent_requests
                or max_admitted_requests > MAX_ADMITTED_REQUESTS_HARD_CAP):
            raise ValueError("Weather request limits must be positive.")
        if location_registry_max_entries < 1 or location_ttl_seconds <= 0:
            raise ValueError("Location registry limits must be positive.")
        self._client = client
        self._request_timeout_seconds = float(request_timeout_seconds)
        self._geocoding_timeout_seconds = min(float(geocoding_timeout_seconds), float(request_timeout_seconds))
        self._max_response_body_bytes = int(max_response_body_bytes)
        self._request_semaphore = asyncio.Semaphore(int(max_concurrent_requests))
        self._max_admitted_requests = int(max_admitted_requests)
        self._admitted_requests = 0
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
        self._geocoding_inflight: OrderedDict[str, asyncio.Task[LocationSearchResult]] = OrderedDict()
        self._geocoding_inflight_lock = asyncio.Lock()

    async def _request_json(
        self, endpoint: str, params: dict[str, Any], *, timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Read one bounded provider response using the injected client and fixed endpoint."""
        if endpoint not in {GEOCODING_URL, FORECAST_URL, AIR_QUALITY_URL}:
            raise WeatherTransportError("Weather provider endpoint is not allowlisted.")
        operation_timeout = (
            min(self._request_timeout_seconds, float(timeout_seconds))
            if timeout_seconds is not None else self._request_timeout_seconds
        )
        if not math.isfinite(operation_timeout) or operation_timeout <= 0:
            raise WeatherTimeoutError("Weather provider request timed out.")
        # Admission is synchronous on this single asyncio loop, so the count and cap
        # check cannot be interleaved. A full queue fails fast instead of retaining
        # an unbounded number of semaphore waiters.
        if self._admitted_requests >= self._max_admitted_requests:
            raise WeatherTransportError("Weather provider request capacity is full.")
        self._admitted_requests += 1
        try:
            try:
                # The total deadline covers both waiting for an active slot and all
                # provider I/O/body decoding, not just HTTPX's network timeout.
                async with asyncio.timeout(operation_timeout):
                    async with self._request_semaphore:
                        async with self._client.stream(
                            "GET",
                            endpoint,
                            params=params,
                            timeout=operation_timeout,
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
                                        raise WeatherResponseTooLarge(
                                            "Provider response exceeded the configured body limit."
                                        )
                                except ValueError:
                                    pass
                            body = bytearray()
                            # Compression is disabled/rejected above, so decoded iteration is
                            # byte-identical to the streamed wire body and also supports HTTPX
                            # MockTransport responses whose in-memory content is pre-consumed.
                            async for chunk in response.aiter_bytes():
                                if len(body) + len(chunk) > self._max_response_body_bytes:
                                    raise WeatherResponseTooLarge(
                                        "Provider response exceeded the configured body limit."
                                    )
                                body.extend(chunk)
                    payload = json.loads(body)
            except WeatherResponseTooLarge:
                raise
            except httpx.TimeoutException as exc:
                raise WeatherTimeoutError("Weather provider request timed out.") from exc
            except TimeoutError as exc:
                raise WeatherTimeoutError("Weather provider request timed out.") from exc
            except httpx.HTTPStatusError as exc:
                raise WeatherHTTPError(exc.response.status_code) from exc
            except httpx.RequestError as exc:
                raise WeatherTransportError("Weather provider request failed.") from exc

            if not isinstance(payload, dict):
                raise WeatherPayloadError("Provider response must be a JSON object.")
            return payload
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
            raise WeatherPayloadError("Provider response was not valid JSON.") from exc
        finally:
            self._admitted_requests -= 1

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
        self,
        query: str,
        *,
        language: str = "en",
        country_code: str | None = None,
        timeout_seconds: float | None = None,
    ) -> LocationSearchResult:
        """Search through the fixed geocoder with a bounded timeout and coalesced requests."""
        normalized_query = _normalize_query(query)
        if not re.fullmatch(r"[a-z]{2,3}", language):
            raise WeatherInputError("Unsupported geocoding language.")
        if country_code is not None and not re.fullmatch(r"[A-Z]{2}", country_code):
            raise WeatherInputError("Invalid geocoding country code.")
        if timeout_seconds is not None and (
            isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0
        ):
            raise WeatherInputError("Geocoding timeout must be positive.")
        request_timeout = min(
            self._geocoding_timeout_seconds,
            float(timeout_seconds) if timeout_seconds is not None else self._geocoding_timeout_seconds,
        )
        cache_key = f"{language}:{country_code or ''}:{normalized_query.casefold()}"
        cached = await self._geocoding_cache.get(cache_key)
        if cached is not None:
            await self._remember_candidates(cached.candidates)
            return cached

        flight_key = f"{cache_key}:{request_timeout:.3f}"
        async with self._geocoding_inflight_lock:
            task = self._geocoding_inflight.get(flight_key)
            if task is None:
                for key, pending in tuple(self._geocoding_inflight.items()):
                    if pending.done():
                        self._geocoding_inflight.pop(key, None)
                if len(self._geocoding_inflight) >= MAX_GEOCODING_INFLIGHT:
                    raise WeatherTransportError("Weather geocoding is temporarily at capacity.")
                task = asyncio.create_task(
                    self._search_location_uncached(
                        cache_key, normalized_query, language, country_code, request_timeout,
                    )
                )
                self._geocoding_inflight[flight_key] = task
                task.add_done_callback(
                    lambda completed, key=flight_key: self._schedule_flight_cleanup(key, completed)
                )
            else:
                self._geocoding_inflight.move_to_end(flight_key)

        # A cancelled waiter must not cancel the provider request for other waiters.
        return await asyncio.shield(task)

    def _schedule_flight_cleanup(
        self, cache_key: str, task: asyncio.Task[LocationSearchResult],
    ) -> None:
        """Observe failures and remove a completed, bounded coalescing entry."""
        try:
            task.exception()
        except asyncio.CancelledError:
            pass

        async def cleanup() -> None:
            async with self._geocoding_inflight_lock:
                if self._geocoding_inflight.get(cache_key) is task:
                    self._geocoding_inflight.pop(cache_key, None)

        try:
            asyncio.get_running_loop().create_task(cleanup())
        except RuntimeError:
            pass

    async def _search_location_uncached(
        self,
        cache_key: str,
        normalized_query: str,
        language: str,
        country_code: str | None,
        request_timeout: float,
    ) -> LocationSearchResult:

        params = {
            "name": normalized_query,
            "count": MAX_GEOCODING_RESULTS,
            "language": language,
            "format": "json",
        }
        if country_code:
            params["countryCode"] = country_code
        try:
            async with asyncio.timeout(request_timeout):
                payload = await self._request_json(
                    GEOCODING_URL, params, timeout_seconds=request_timeout,
                )
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            raise WeatherTimeoutError("Weather geocoding request timed out.") from exc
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
                feature_code, _feature_code_oversized = _bounded_provider_text(raw.get("feature_code"), 16)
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
                        feature_code=feature_code,
                        population=population if type(population := raw.get("population")) is int
                        and 0 <= population <= 2_000_000_000 else None,
                        provider_id=provider_id if type(provider_id := raw.get("id")) is int
                        and 0 < provider_id <= 2_000_000_000 else None,
                    )
                )
                if len(normalized) == MAX_GEOCODING_RESULTS:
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
                    "wind_gusts_10m,is_day,weather_code,uv_index,precipitation,pressure_msl"
                ),
                "hourly": ",".join(HOURLY_WEATHER_API_FIELDS),
                "daily": "sunrise,sunset",
                "forecast_days": 1,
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
        canonical = canonicalize_weather_payload(
            payload,
            max_rows={"current": 1, "daily": 1, "hourly": MAX_HOURLY_ROWS_PER_LOCAL_DAY, "minutely_15": 0},
        )

        def current_value(name: str) -> Any:
            item = canonical.get("current", name)
            return item.value if item.status == ValueStatus.VALUE else None

        code = _integer(current_value("weather_code"))
        description, emoji = describe_weather_code(code)
        daily_sunrise = canonical.get("daily", "sunrise")
        daily_sunset = canonical.get("daily", "sunset")
        unit_fields = {
            "temperature_2m": "temperature",
            "apparent_temperature": "apparent_temperature",
            "relative_humidity_2m": "humidity",
            "wind_speed_10m": "wind_speed",
            "wind_gusts_10m": "wind_gusts",
            "precipitation": "precipitation",
            "pressure_msl": "pressure_msl",
            "uv_index": "uv_index",
        }
        units = tuple(
            (field, item.unit)
            for field, semantic_name in unit_fields.items()
            if (item := canonical.get("current", semantic_name)).unit is not None
        )
        units_verified = all(field in dict(units) for field in unit_fields if field in raw_current)
        raw_hourly = payload.get("hourly")
        hourly, hourly_units, hourly_units_verified = _hourly_rows(
            canonical,
            raw_hourly if isinstance(raw_hourly, dict) else {},
            payload.get("hourly_units"),
            tz,
        )
        result = WeatherCurrent(
            location_id=verified.location_id,
            timezone=timezone_name,
            unit=resolved_unit,
            time=_local_datetime(current_value("time"), tz),
            temperature=_number(current_value("temperature")),
            apparent_temperature=_number(current_value("apparent_temperature")),
            humidity=_number(current_value("humidity")),
            wind_speed=_number(current_value("wind_speed")),
            weather_code=code,
            weather_description=description,
            weather_emoji=emoji,
            uv_index=_number(current_value("uv_index")),
            precipitation=_number(current_value("precipitation")),
            pressure=_number(current_value("pressure_msl")),
            sunrise=_local_datetime(daily_sunrise.value if daily_sunrise.status == ValueStatus.VALUE else None, tz),
            sunset=_local_datetime(daily_sunset.value if daily_sunset.status == ValueStatus.VALUE else None, tz),
            retrieved_at=self._retrieved_at(),
            units=units,
            units_verified=units_verified,
            wind_gusts=_number(current_value("wind_gusts")),
            is_day=(bool(current_value("is_day")) if current_value("is_day") in (0, 1) else None),
            hourly=hourly,
            hourly_units=hourly_units,
            hourly_units_verified=hourly_units_verified,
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
                    "precipitation_probability_max,uv_index_max,sunrise,sunset,"
                    "wind_speed_10m_max,wind_gusts_10m_max"
                ),
                "hourly": ",".join(HOURLY_WEATHER_API_FIELDS),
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
        canonical = canonicalize_weather_payload(
            payload,
            max_rows={
                "current": 0,
                "daily": days,
                "hourly": days * MAX_HOURLY_ROWS_PER_LOCAL_DAY,
                "minutely_15": 0,
            },
        )
        raw_hourly = payload.get("hourly")
        hourly, hourly_units, hourly_units_verified = _hourly_rows(
            canonical,
            raw_hourly if isinstance(raw_hourly, dict) else {},
            payload.get("hourly_units"),
            tz,
        )
        daily_semantics = (
            "temperature_min", "temperature_max", "precipitation_sum", "precipitation_probability_max",
            "uv_index_max", "wind_speed_max", "wind_gusts_max",
        )
        units = tuple(
            (WEATHER_FIELD_DICTIONARY[("daily", name)].api_field, item.unit)
            for name in daily_semantics
            if (item := canonical.get("daily", name)).unit is not None
        )
        raw_dates = _field_array(raw_daily, "time")[:days]
        forecast_days: list[WeatherDay] = []
        for index, raw_date in enumerate(raw_dates):
            day_value = canonical.get("daily", "date", index)
            if day_value.status != ValueStatus.VALUE or not isinstance(day_value.value, str):
                continue
            try:
                local_date = date.fromisoformat(day_value.value)
            except ValueError:
                continue

            def daily_value(name: str) -> Any:
                item = canonical.get("daily", name, index)
                return item.value if item.status == ValueStatus.VALUE else None

            code = _integer(daily_value("weather_code"))
            description, emoji = describe_weather_code(code)
            forecast_days.append(
                WeatherDay(
                    date=local_date,
                    temperature_min=_number(daily_value("temperature_min")),
                    temperature_max=_number(daily_value("temperature_max")),
                    precipitation_sum=_number(daily_value("precipitation_sum")),
                    precipitation_probability_max=_number(daily_value("precipitation_probability_max")),
                    uv_index_max=_number(daily_value("uv_index_max")),
                    wind_speed_max=_number(daily_value("wind_speed_max")),
                    wind_gusts_max=_number(daily_value("wind_gusts_max")),
                    weather_code=code,
                    weather_description=description,
                    weather_emoji=emoji,
                    sunrise=_local_datetime(daily_value("sunrise"), tz),
                    sunset=_local_datetime(daily_value("sunset"), tz),
                )
            )
        retrieved_at = self._retrieved_at()
        result = WeatherForecast(
            location_id=verified.location_id,
            timezone=timezone_name,
            unit=resolved_unit,
            days=tuple(forecast_days[:MAX_FORECAST_DAYS]),
            retrieved_at=retrieved_at,
            units=units,
            units_verified=all(
                api_field in dict(units)
                for api_field in (WEATHER_FIELD_DICTIONARY[("daily", name)].api_field for name in daily_semantics)
                if api_field in raw_daily
            ),
            hourly=hourly,
            hourly_units=hourly_units,
            hourly_units_verified=hourly_units_verified,
            reference_time=retrieved_at.astimezone(tz),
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
        canonical = canonicalize_weather_payload(
            payload,
            max_rows={"current": 0, "daily": 0, "hourly": AIR_QUALITY_MAX_HOURLY_ROWS, "minutely_15": 0},
        )
        raw_times = _field_array(raw_hourly, "time")[:canonical.row_count("hourly")]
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
            if selected_index is None:
                return None
            item = canonical.get("hourly", {
                "us_aqi": "us_aqi", "pm2_5": "pm2_5", "pm10": "pm10", "ozone": "ozone",
            }[field], selected_index)
            return _number(item.value) if item.status == ValueStatus.VALUE else None

        hourly_units = payload.get("hourly_units")
        units = tuple(
            (field, item.unit)
            for field in ("us_aqi", "pm2_5", "pm10", "ozone")
            if (item := canonical.get("hourly", field)).unit is not None
        )
        result = AirQuality(
            location_id=verified.location_id,
            timezone=timezone_name,
            time=selected_instant.astimezone(tz) if selected_instant is not None else None,
            us_aqi=hourly_value("us_aqi"),
            pm2_5=hourly_value("pm2_5"),
            pm10=hourly_value("pm10"),
            ozone=hourly_value("ozone"),
            retrieved_at=self._retrieved_at(),
            units=units,
            units_verified=len(units) == 4,
        )
        await self._weather_cache.set(key, result, ttl_seconds=self._air_quality_cache_ttl)
        return result

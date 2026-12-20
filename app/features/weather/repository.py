"""Shared, validated storage for global weather settings and per-guild overrides."""
from __future__ import annotations

import asyncio
import copy
import logging
import math
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Any, TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.settings import build_default_weather_config
from app.core.utils import deep_merge
from app.features.weather.schemas import WeatherLocation

if TYPE_CHECKING:
    from app.features.config.service import ConfigService

log = logging.getLogger("gemini-bot.weather-config")

GUILD_WEATHER_COLLECTION = "weather_guild_config"
WEATHER_TIMEZONE = "Asia/Ho_Chi_Minh"
WEATHER_LANGUAGES = frozenset({"en", "vi", "follow_user"})
WEATHER_UNITS = frozenset({"celsius", "fahrenheit"})
WEATHER_FORECAST_DAYS = frozenset({1, 3, 5, 7})
FALLBACK_CITIES = frozenset({"ho_chi_minh", "hanoi"})
_GLOBAL_FIELDS = frozenset({
    "enabled", "features", "language", "unit", "forecast_days",
    "default_location", "fallback_city", "fallback_location",
})
_GUILD_FIELDS = frozenset({"location", "language", "unit", "forecast_days"})
_FEATURE_FIELDS = frozenset({"current", "forecast", "air_quality"})
_LOCATION_FIELDS = frozenset({
    "name", "admin", "country", "country_code", "latitude", "longitude", "timezone",
})
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DECIMAL_ID = re.compile(r"[0-9]{1,20}\Z", re.ASCII)
_GUILD_ID_MAX = (1 << 64) - 1

LocationResolver = Callable[[str], Awaitable[WeatherLocation]]


def _copy_defaults() -> dict[str, Any]:
    return copy.deepcopy(build_default_weather_config())


def _string(value: Any, field: str, *, max_length: int, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Weather {field} phải là chuỗi hợp lệ.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_length or _CONTROL_CHARS.search(cleaned):
        raise ValueError(f"Weather {field} vượt giới hạn hoặc chứa ký tự không hợp lệ.")
    return cleaned


def normalize_guild_id(guild_id: int | str) -> str:
    """Chuẩn hóa Discord guild ID về decimal ASCII, không chấp nhận ID rỗng/giả."""
    if isinstance(guild_id, bool):
        raise ValueError("guild_id không hợp lệ.")
    if isinstance(guild_id, int):
        number = guild_id
    elif isinstance(guild_id, str) and _DECIMAL_ID.fullmatch(guild_id):
        number = int(guild_id, 10)
    else:
        raise ValueError("guild_id phải là số thập phân Discord hợp lệ.")
    if number <= 0 or number > _GUILD_ID_MAX:
        raise ValueError("guild_id nằm ngoài miền Discord hợp lệ.")
    return str(number)


def _fallback_placeholder(city: str) -> dict[str, Any]:
    if city == "hanoi":
        name, admin = "Hanoi", "Hanoi"
    else:
        name, admin = "Ho Chi Minh City", "Ho Chi Minh"
    return {
        "name": name,
        "admin": admin,
        "country": "Vietnam",
        "latitude": None,
        "longitude": None,
        "timezone": WEATHER_TIMEZONE,
    }


def _canonical_location_payload(raw: Any, *, allow_ungeocoded: bool = False) -> dict[str, Any] | None:
    """Validate and copy only bounded geocoding fields; never retain IDs or caller extras."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) - _LOCATION_FIELDS:
        raise ValueError("Payload vị trí weather không hợp lệ.")

    name = _string(raw.get("name"), "location.name", max_length=100)
    admin = _string(raw.get("admin"), "location.admin", max_length=100, optional=True)
    country = _string(raw.get("country"), "location.country", max_length=100, optional=True)
    country_code = _string(raw.get("country_code"), "location.country_code", max_length=3, optional=True)
    if country_code is not None:
        country_code = country_code.upper()
        if not country_code.isascii() or not country_code.isalpha() or len(country_code) not in (2, 3):
            raise ValueError("Mã quốc gia của vị trí weather không hợp lệ.")

    latitude, longitude = raw.get("latitude"), raw.get("longitude")
    if latitude is None and longitude is None and allow_ungeocoded:
        clean_latitude = clean_longitude = None
    else:
        if (
            isinstance(latitude, bool) or not isinstance(latitude, (int, float))
            or isinstance(longitude, bool) or not isinstance(longitude, (int, float))
        ):
            raise ValueError("Vị trí weather cần tọa độ đã được geocode.")
        clean_latitude, clean_longitude = float(latitude), float(longitude)
        if (
            not math.isfinite(clean_latitude) or not math.isfinite(clean_longitude)
            or not -90 <= clean_latitude <= 90 or not -180 <= clean_longitude <= 180
        ):
            raise ValueError("Tọa độ vị trí weather nằm ngoài miền hợp lệ.")

    timezone_name = _string(raw.get("timezone"), "location.timezone", max_length=64)
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValueError("Múi giờ vị trí weather không hợp lệ.") from None

    payload: dict[str, Any] = {
        "name": name,
        "admin": admin,
        "country": country,
        "latitude": clean_latitude,
        "longitude": clean_longitude,
        "timezone": timezone_name,
    }
    if country_code is not None:
        payload["country_code"] = country_code
    if sum(len(value.encode("utf-8")) for value in (name, admin or "", country or "", timezone_name)) > 512:
        raise ValueError("Payload vị trí weather vượt giới hạn kích thước.")
    return payload


def _normalize_city(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("fallback_city không hợp lệ.")
    decomposed = unicodedata.normalize("NFKD", value.strip().casefold())
    ascii_city = "".join(char for char in decomposed if not unicodedata.combining(char))
    city = "_".join(ascii_city.replace("-", " ").split())
    aliases = {
        "hcmc": "ho_chi_minh", "hcm": "ho_chi_minh", "saigon": "ho_chi_minh",
        "sai_gon": "ho_chi_minh", "ho_chi_minh_city": "ho_chi_minh",
        "ha_noi": "hanoi",
    }
    city = aliases.get(city, city)
    if city not in FALLBACK_CITIES:
        raise ValueError("fallback_city chỉ nhận Ho Chi Minh City hoặc Hanoi.")
    return city


def _location_matches_city(location: Mapping[str, Any], city: str) -> bool:
    def normalize(value: Any) -> str:
        text = unicodedata.normalize("NFKD", str(value or "").casefold())
        text = "".join(char for char in text if not unicodedata.combining(char))
        return " ".join(text.replace("-", " ").replace("_", " ").split())

    identity = {normalize(location.get("name")), normalize(location.get("admin"))}
    if city == "hanoi":
        return bool(identity & {"hanoi", "ha noi", "thanh pho ha noi"})
    return bool(identity & {
        "ho chi minh city", "ho chi minh", "saigon", "sai gon", "thanh pho ho chi minh",
    })


def _normalize_global_weather(raw: Any) -> dict[str, Any]:
    defaults = _copy_defaults()
    if not isinstance(raw, Mapping):
        return defaults
    result = copy.deepcopy(defaults)
    if type(raw.get("enabled")) is bool:
        result["enabled"] = raw["enabled"]
    features = raw.get("features")
    if isinstance(features, Mapping):
        for key in _FEATURE_FIELDS:
            if type(features.get(key)) is bool:
                result["features"][key] = features[key]
    language = raw.get("language")
    if isinstance(language, str) and language in WEATHER_LANGUAGES:
        result["language"] = language
    unit = raw.get("unit")
    if isinstance(unit, str) and unit in WEATHER_UNITS:
        result["unit"] = unit
    days = raw.get("forecast_days")
    if type(days) is int and days in WEATHER_FORECAST_DAYS:
        result["forecast_days"] = days
    default_location = raw.get("default_location")
    if isinstance(default_location, Mapping):
        try:
            result["default_location"] = _canonical_location_payload(default_location)
        except (TypeError, ValueError):
            result["default_location"] = None
    try:
        city = _normalize_city(raw.get("fallback_city", result["fallback_city"]))
    except ValueError:
        city = result["fallback_city"]
    result["fallback_city"] = city
    location = raw.get("fallback_location")
    try:
        if isinstance(location, Mapping):
            normalized = _canonical_location_payload(location, allow_ungeocoded=True)
            if normalized is not None and _location_matches_city(normalized, city):
                if normalized["timezone"] == WEATHER_TIMEZONE:
                    result["fallback_location"] = normalized
                else:
                    result["fallback_location"] = _fallback_placeholder(city)
            else:
                result["fallback_location"] = _fallback_placeholder(city)
        else:
            result["fallback_location"] = _fallback_placeholder(city)
    except (TypeError, ValueError):
        result["fallback_location"] = _fallback_placeholder(city)
    return result


def _normalize_guild_settings(raw: Any) -> dict[str, Any]:
    result = {"location": None, "language": None, "unit": None, "forecast_days": None}
    if not isinstance(raw, Mapping):
        return result
    location = raw.get("location")
    if isinstance(location, Mapping):
        try:
            result["location"] = _canonical_location_payload(location)
        except (TypeError, ValueError):
            result["location"] = None
    language = raw.get("language")
    if language is None or (isinstance(language, str) and language in WEATHER_LANGUAGES):
        result["language"] = language
    unit = raw.get("unit")
    if unit is None or (isinstance(unit, str) and unit in WEATHER_UNITS):
        result["unit"] = unit
    days = raw.get("forecast_days")
    if days is None or (type(days) is int and days in WEATHER_FORECAST_DAYS):
        result["forecast_days"] = days
    return result


class WeatherConfigRepository:
    """Facade over `bot_config` global settings and atomic per-guild weather documents.

    Global writes always use ConfigService so its update lock, audit trail and sequenced
    write-behind remain authoritative. Guild writes are bounded, serialized read/merge/
    upserts owned only by this repository. When MongoDB is unavailable, guild changes are
    kept in a bounded process-local cache and are intentionally not persisted.
    """

    def __init__(
        self,
        database: Any = None,
        config_service: ConfigService | None = None,
        *,
        location_resolver: LocationResolver | None = None,
        cache_max_entries: int = 128,
        cache_ttl_seconds: float = 5.0,
    ):
        self._database = database
        self._config_service = config_service
        self._location_resolver = location_resolver
        self._cache_max_entries = max(1, min(4096, int(cache_max_entries)))
        self._cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._guild_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._guild_lock = asyncio.Lock()

    async def attach_db(self, db: Any) -> None:
        """Attach the shared Mongo database handle, or its manager, after connection."""
        self._database = db
        self.invalidate()

    def _database_handle(self) -> Any:
        if self._database is None:
            return None
        # MongoDatabaseManager is the shared application facade; tests and small tools
        # may pass a database object directly.
        if hasattr(self._database, "db"):
            return self._database.db
        return self._database

    def _guild_collection(self) -> Any:
        db = self._database_handle()
        return db[GUILD_WEATHER_COLLECTION] if db is not None else None

    def invalidate(self, guild_id: int | str | None = None) -> None:
        """Invalidate one normalized guild entry or the entire bounded local cache."""
        if guild_id is None:
            self._guild_cache.clear()
            return
        self._guild_cache.pop(normalize_guild_id(guild_id), None)

    async def get_global(self) -> dict[str, Any]:
        """Return the validated global weather branch from the existing bot config."""
        if self._config_service is None:
            return _copy_defaults()
        config = await self._config_service.get_config()
        return _normalize_global_weather(config.get("weather") if isinstance(config, Mapping) else None)

    async def update_global(
        self,
        patch: Mapping[str, Any],
        *,
        updated_by: str = "weather-config",
        actor_type: str = "system",
        actor_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate a whitelisted partial update and delegate it through ConfigService."""
        if self._config_service is None:
            raise RuntimeError("WeatherConfigRepository chưa được gắn ConfigService.")
        if not isinstance(patch, Mapping) or set(patch) - _GLOBAL_FIELDS:
            raise ValueError("Bản cập nhật weather toàn cục chứa trường không được phép.")
        clean: dict[str, Any] = {}
        if "enabled" in patch:
            if type(patch["enabled"]) is not bool:
                raise ValueError("weather.enabled phải là boolean.")
            clean["enabled"] = patch["enabled"]
        if "features" in patch:
            features = patch["features"]
            if not isinstance(features, Mapping) or set(features) - _FEATURE_FIELDS:
                raise ValueError("weather.features chỉ nhận current, forecast và air_quality.")
            clean_features: dict[str, bool] = {}
            for key, value in features.items():
                if type(value) is not bool:
                    raise ValueError(f"weather.features.{key} phải là boolean.")
                clean_features[key] = value
            clean["features"] = clean_features
        if "language" in patch:
            language = patch["language"]
            if not isinstance(language, str) or language not in WEATHER_LANGUAGES:
                raise ValueError("weather.language chỉ nhận en, vi hoặc follow_user.")
            clean["language"] = language
        if "unit" in patch:
            unit = patch["unit"]
            if not isinstance(unit, str) or unit not in WEATHER_UNITS:
                raise ValueError("weather.unit chỉ nhận celsius hoặc fahrenheit.")
            clean["unit"] = unit
        if "forecast_days" in patch:
            days = patch["forecast_days"]
            if type(days) is not int or days not in WEATHER_FORECAST_DAYS:
                raise ValueError("weather.forecast_days chỉ nhận 1, 3, 5 hoặc 7.")
            clean["forecast_days"] = days
        if "default_location" in patch:
            location_id = patch["default_location"]
            clean["default_location"] = None if location_id is None else await self._resolve_location(location_id)
        if "fallback_city" in patch:
            clean["fallback_city"] = _normalize_city(patch["fallback_city"])
        if "fallback_location" in patch:
            location_id = patch["fallback_location"]
            if location_id is None:
                clean["fallback_location"] = None
            else:
                clean["fallback_location"] = await self._resolve_location(location_id)

        def merge_weather(current: dict[str, Any]) -> dict[str, Any]:
            existing = current.get("weather")
            weather = _normalize_global_weather(existing)
            update = copy.deepcopy(clean)
            try:
                city = _normalize_city(update.get("fallback_city", weather.get("fallback_city", "ho_chi_minh")))
            except ValueError:
                city = "ho_chi_minh"
            if "fallback_city" not in update and weather.get("fallback_city") != city:
                update["fallback_city"] = city
            if "fallback_city" in update and "fallback_location" not in update:
                # Coordinates belong to a specific geocoded city; never carry them over.
                update["fallback_location"] = _fallback_placeholder(city)
            elif update.get("fallback_location") is None and "fallback_location" in update:
                update["fallback_location"] = _fallback_placeholder(city)
            if "fallback_location" in update:
                location = _canonical_location_payload(update["fallback_location"], allow_ungeocoded=True)
                if location is None or not _location_matches_city(location, city):
                    raise ValueError("fallback_location phải khớp fallback_city đã chọn.")
                if location["timezone"] != WEATHER_TIMEZONE:
                    raise ValueError("Múi giờ global fallback phải là Asia/Ho_Chi_Minh.")
                update["fallback_location"] = location
            return {"weather": deep_merge(weather, update)}

        await self._config_service.update_config(
            merge_weather,
            updated_by=updated_by,
            actor_type=actor_type,
            actor_meta=actor_meta,
            section="weather",
            summary="Cập nhật cấu hình ASK weather",
        )
        return await self.get_global()

    async def get_guild(self, guild_id: int | str) -> dict[str, Any]:
        """Return one guild's validated override, never using a dashboard user identity."""
        normalized_id = normalize_guild_id(guild_id)
        async with self._guild_lock:
            now = time.monotonic()
            cached = self._guild_cache.get(normalized_id)
            collection = self._guild_collection()
            if collection is None:
                if cached is not None:
                    self._guild_cache.move_to_end(normalized_id)
                    return copy.deepcopy(cached[1])
                return self._remember_guild(normalized_id, _normalize_guild_settings(None))
            if cached is not None and now - cached[0] < self._cache_ttl_seconds:
                self._guild_cache.move_to_end(normalized_id)
                return copy.deepcopy(cached[1])

            try:
                doc = await collection.find_one({"_id": normalized_id})
            except Exception as exc:
                log.warning("Không đọc được weather guild config (%s).", type(exc).__name__)
                stale = self._guild_cache.get(normalized_id)
                return copy.deepcopy(stale[1]) if stale else _normalize_guild_settings(None)
            settings = _normalize_guild_settings(doc.get("settings") if isinstance(doc, Mapping) else None)
            return self._remember_guild(normalized_id, settings)

    async def update_guild(self, guild_id: int | str, patch: Mapping[str, Any]) -> dict[str, Any]:
        """Apply one guild-scoped partial update; guild_id is explicit and cannot be patched."""
        normalized_id = normalize_guild_id(guild_id)
        if not isinstance(patch, Mapping) or set(patch) - _GUILD_FIELDS:
            raise ValueError("Bản cập nhật weather guild chứa trường không được phép.")
        clean: dict[str, Any] = {}
        if "location" in patch:
            location_id = patch["location"]
            clean["location"] = None if location_id is None else await self._resolve_location(location_id)
        if "language" in patch:
            language = patch["language"]
            if language is not None and (not isinstance(language, str) or language not in WEATHER_LANGUAGES):
                raise ValueError("weather guild language chỉ nhận en, vi, follow_user hoặc null.")
            clean["language"] = language
        if "unit" in patch:
            unit = patch["unit"]
            if unit is not None and (not isinstance(unit, str) or unit not in WEATHER_UNITS):
                raise ValueError("weather guild unit chỉ nhận celsius, fahrenheit hoặc null.")
            clean["unit"] = unit
        if "forecast_days" in patch:
            days = patch["forecast_days"]
            if days is not None and (type(days) is not int or days not in WEATHER_FORECAST_DAYS):
                raise ValueError("weather guild forecast_days chỉ nhận 1, 3, 5, 7 hoặc null.")
            clean["forecast_days"] = days

        async with self._guild_lock:
            collection = self._guild_collection()
            if collection is None:
                current = await self._cached_or_default(normalized_id)
                merged = {**current, **copy.deepcopy(clean)}
                return self._remember_guild(normalized_id, merged)
            try:
                existing = await collection.find_one({"_id": normalized_id})
                current = _normalize_guild_settings(
                    existing.get("settings") if isinstance(existing, Mapping) else None
                )
                merged = {**current, **copy.deepcopy(clean)}
                now_iso = datetime.now(timezone.utc).isoformat()
                doc = {
                    "_id": normalized_id,
                    "guild_id": normalized_id,
                    "settings": copy.deepcopy(merged),
                    "updated_at": now_iso,
                }
                result = await collection.replace_one({"_id": normalized_id}, doc, upsert=True)
                if getattr(result, "acknowledged", None) is not True:
                    raise RuntimeError("MongoDB không xác nhận weather guild config.")
            except Exception as exc:
                if isinstance(exc, (ValueError, RuntimeError)):
                    raise
                raise RuntimeError(f"Không lưu được weather guild config ({type(exc).__name__}).") from None
            return self._remember_guild(normalized_id, merged)

    async def reset_guild(self, guild_id: int | str) -> dict[str, Any]:
        """Delete one guild's overrides and return inherited defaults."""
        normalized_id = normalize_guild_id(guild_id)
        async with self._guild_lock:
            collection = self._guild_collection()
            if collection is not None:
                try:
                    await collection.delete_one({"_id": normalized_id})
                except Exception as exc:
                    raise RuntimeError(f"Không reset được weather guild config ({type(exc).__name__}).") from None
            return self._remember_guild(normalized_id, _normalize_guild_settings(None))

    async def _cached_or_default(self, normalized_id: str) -> dict[str, Any]:
        cached = self._guild_cache.get(normalized_id)
        return copy.deepcopy(cached[1]) if cached is not None else _normalize_guild_settings(None)

    def _remember_guild(self, normalized_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        snapshot = copy.deepcopy(settings)
        self._guild_cache.pop(normalized_id, None)
        self._guild_cache[normalized_id] = (time.monotonic(), snapshot)
        while len(self._guild_cache) > self._cache_max_entries:
            self._guild_cache.popitem(last=False)
        return copy.deepcopy(snapshot)

    async def _resolve_location(self, location_id: Any) -> dict[str, Any]:
        if (
            not isinstance(location_id, str) or not location_id.strip()
            or len(location_id) > 128 or _CONTROL_CHARS.search(location_id)
        ):
            raise ValueError("Vị trí weather phải là ID geocoding đã xác minh.")
        if self._location_resolver is None:
            raise ValueError("Chưa có bộ xác minh vị trí weather phía server.")
        try:
            location = await self._location_resolver(location_id)
        except Exception as exc:
            raise ValueError(f"Không xác minh được vị trí weather ({type(exc).__name__}).") from None
        if not isinstance(location, WeatherLocation):
            raise ValueError("Bộ xác minh không trả về WeatherLocation hợp lệ.")
        if location.location_id != location_id:
            raise ValueError("Bộ xác minh trả về ID vị trí không khớp yêu cầu.")
        return _canonical_location_payload({
            "name": location.name,
            "admin": location.admin,
            "country": location.country,
            "latitude": location.latitude,
            "longitude": location.longitude,
            "timezone": location.timezone,
        }) or {}

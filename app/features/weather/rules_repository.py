"""MongoDB-backed, bounded storage for authoritative weather-advisory rules.

The repository uses the application's injected database handle only. Default rule data
is inserted with ``$setOnInsert`` so startup never resets Dashboard-managed edits.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import re
import secrets
from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

from pymongo.errors import PyMongoError
from pydantic import ValidationError

from app.features.weather.advisory import (
    MAX_ADVISORY_MESSAGES,
    AdvisoryCode,
    AdvisoryMessage,
    AdvisoryThresholds,
    Severity,
    _to_celsius,
    _to_kmh,
    _to_mm,
    advisory_emoji,
    localized_advisory,
)
from app.features.weather.cache import BoundedTTLCache
from app.features.weather.dashboard_schemas import AdvisoryRuleDraft, MAX_CUSTOM_RULES

log = logging.getLogger("gemini-bot.weather-advisory-rules")

ADVISORY_RULES_COLLECTION = "weather_advisory_rules"
ADVISORY_RULES_DOCUMENT_ID = "weather-advisory-v1"
ADVISORY_RULES_INITIALIZATION_MARKER_ID = "weather-advisory-initialized-v1"
ADVISORY_RULES_CACHE_TTL_SECONDS = 30.0
ADVISORY_RULES_MAX_BYTES = 32 * 1024
ADVISORY_RULE_QUERY_TIMEOUT_SECONDS = 1.5
_ALLOWED_TAGS = frozenset({
    "rain", "precipitation", "thunder", "thunderstorm", "hail", "snow", "fog", "freezing",
    "heat", "temperature", "uv", "wind", "humidity", "cold", "cloud", "mild", "clear",
})
_THRESHOLD_BOUNDS: dict[str, tuple[float, float]] = {
    "rain_probability_percent": (0, 100),
    "meaningful_precipitation_mm": (0, 1000),
    "heavy_hourly_precipitation_mm": (0, 1000),
    "extreme_heat_celsius": (-100, 100),
    "high_temperature_celsius": (-100, 100),
    "high_uv_index": (0, 100),
    "cold_temperature_celsius": (-100, 100),
    "temperature_drop_celsius": (0, 100),
    "strong_wind_kmh": (0, 1000),
    "strong_gust_kmh": (0, 1000),
    "fog_visibility_m": (0, 100000),
    "high_humidity_percent": (0, 100),
    "pleasant_min_celsius": (-100, 100),
    "pleasant_max_celsius": (-100, 100),
    "pleasant_max_humidity_percent": (0, 100),
    "pleasant_max_wind_kmh": (0, 1000),
}


def _default_config() -> dict[str, Any]:
    rules: list[dict[str, Any]] = []
    for code in AdvisoryCode:
        vi = localized_advisory(code, "vi")
        en = localized_advisory(code, "en")
        if vi is None or en is None:
            continue
        rules.append({
            "id": code.value,
            "enabled": True,
            "severity": en.severity.value,
            "priority": en.priority,
            "tags": list(en.condition_tags),
            "emoji": advisory_emoji(code, en.condition_tags),
            "text": {"vi": vi.text, "en": en.text},
        })
    return {
        "schema_version": 2,
        "version": 1,
        "thresholds": asdict(AdvisoryThresholds()),
        "rules": rules,
        "custom_rules": [],
        "updated_by": "system-default",
        "updated_at": datetime.now(timezone.utc),
    }


def _normalize_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping) or raw.get("schema_version") not in {1, 2}:
        raise ValueError("invalid_schema")
    raw_thresholds = raw.get("thresholds")
    if not isinstance(raw_thresholds, Mapping) or set(raw_thresholds) != set(_THRESHOLD_BOUNDS):
        raise ValueError("invalid_thresholds")
    thresholds: dict[str, float] = {}
    for name, (minimum, maximum) in _THRESHOLD_BOUNDS.items():
        value = raw_thresholds.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError("invalid_threshold_value")
        clean_value = float(value)
        if not minimum <= clean_value <= maximum:
            raise ValueError("threshold_out_of_range")
        thresholds[name] = clean_value
    if thresholds["pleasant_min_celsius"] > thresholds["pleasant_max_celsius"]:
        raise ValueError("invalid_pleasant_temperature_range")

    raw_rules = raw.get("rules")
    known_ids = {item.value for item in AdvisoryCode}
    if not isinstance(raw_rules, (list, tuple)) or len(raw_rules) > len(known_ids):
        raise ValueError("invalid_rule_list")
    seen: set[str] = set()
    rules: list[dict[str, Any]] = []
    for raw_rule in raw_rules:
        if not isinstance(raw_rule, Mapping):
            raise ValueError("invalid_rule_shape")
        expected_keys = {"id", "enabled", "severity", "priority", "tags", "text"}
        if raw.get("schema_version") == 2:
            expected_keys.add("emoji")
        if set(raw_rule) != expected_keys:
            raise ValueError("invalid_rule_shape")
        rule_id = raw_rule.get("id")
        if not isinstance(rule_id, str) or rule_id not in known_ids or rule_id in seen:
            raise ValueError("invalid_rule_id")
        seen.add(rule_id)
        enabled = raw_rule.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("invalid_rule_enabled")
        try:
            severity = Severity(raw_rule.get("severity"))
        except (TypeError, ValueError):
            raise ValueError("invalid_rule_severity") from None
        priority = raw_rule.get("priority")
        if type(priority) is not int or not 0 <= priority <= 100:
            raise ValueError("invalid_rule_priority")
        raw_tags = raw_rule.get("tags")
        if not isinstance(raw_tags, (list, tuple)) or len(raw_tags) > 4:
            raise ValueError("invalid_rule_tags")
        tags: list[str] = []
        for tag in raw_tags:
            if not isinstance(tag, str) or tag.casefold() not in _ALLOWED_TAGS:
                raise ValueError("invalid_rule_tag")
            if tag.casefold() not in tags:
                tags.append(tag.casefold())
        raw_text = raw_rule.get("text")
        if not isinstance(raw_text, Mapping) or set(raw_text) != {"vi", "en"}:
            raise ValueError("invalid_rule_text")
        text: dict[str, str] = {}
        for language in ("vi", "en"):
            value = raw_text.get(language)
            if (not isinstance(value, str) or not value.strip() or len(value) > 500
                    or any(ord(char) < 32 and char not in "\n\t" for char in value)
                    or "<" in value or ">" in value):
                raise ValueError("invalid_rule_text")
            text[language] = re.sub(r"@(?!\u200b)", "@\u200b", " ".join(value.split()))
        raw_emoji = raw_rule.get("emoji", advisory_emoji(AdvisoryCode(rule_id), tags))
        if (not isinstance(raw_emoji, str) or not raw_emoji.strip() or len(raw_emoji) > 16
                or any(ord(char) < 32 or char in "<>@" for char in raw_emoji)):
            raise ValueError("invalid_rule_emoji")
        rules.append({
            "id": rule_id,
            "enabled": enabled,
            "severity": severity.value,
            "priority": priority,
            "tags": tags,
            "emoji": raw_emoji.strip(),
            "text": text,
        })

    raw_custom = raw.get("custom_rules", [])
    if not isinstance(raw_custom, (list, tuple)) or len(raw_custom) > MAX_CUSTOM_RULES:
        raise ValueError("invalid_custom_rule_list")
    custom_rules: list[dict[str, Any]] = []
    custom_ids: set[str] = set()
    for raw_custom_rule in raw_custom:
        if not isinstance(raw_custom_rule, Mapping):
            raise ValueError("invalid_custom_rule")
        rule_id = raw_custom_rule.get("id")
        if (not isinstance(rule_id, str) or not re.fullmatch(r"custom-[a-f0-9]{16,32}", rule_id)
                or rule_id in custom_ids):
            raise ValueError("invalid_custom_rule_id")
        custom_ids.add(rule_id)
        values = dict(raw_custom_rule)
        values.pop("id", None)
        try:
            rule = AdvisoryRuleDraft.model_validate(values).model_dump()
        except (TypeError, ValueError, ValidationError) as exc:
            raise ValueError("invalid_custom_rule") from exc
        custom_rules.append({"id": rule_id, **rule})

    version = raw.get("version", 1)
    if type(version) is not int or version < 1:
        raise ValueError("invalid_version")
    updated_by = raw.get("updated_by", "system-default")
    if not isinstance(updated_by, str):
        updated_by = "system-default"
    updated_by = " ".join(re.sub(r"@(?!\u200b)", "@\u200b", updated_by).split())[:80] or "system-default"
    updated_at = raw.get("updated_at")
    if not isinstance(updated_at, datetime):
        updated_at = None

    normalized = {
        "schema_version": 2,
        "version": version,
        "thresholds": thresholds,
        "rules": rules,
        "custom_rules": custom_rules,
        "updated_by": updated_by,
        "updated_at": updated_at,
    }
    try:
        size_check = {**normalized, "updated_at": updated_at.isoformat() if updated_at else None}
        encoded = json.dumps(size_check, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("invalid_rule_document") from None
    if len(encoded.encode("utf-8")) > ADVISORY_RULES_MAX_BYTES:
        raise ValueError("rule_document_too_large")
    return normalized


class WeatherAdvisoryRuleRepository:
    """Read and update one bounded MongoDB rule document using the shared DB handle."""

    def __init__(
        self,
        database: Any = None,
        *,
        cache_ttl_seconds: float = ADVISORY_RULES_CACHE_TTL_SECONDS,
        query_timeout_seconds: float = ADVISORY_RULE_QUERY_TIMEOUT_SECONDS,
    ) -> None:
        self._database = database
        self._manager = database if hasattr(database, "db") else None
        self._collection: Any = None
        self._cache: BoundedTTLCache[str, dict[str, Any]] = BoundedTTLCache(max_entries=1)
        self._cache_ttl = max(0.0, min(300.0, float(cache_ttl_seconds)))
        self._query_timeout = max(0.05, min(5.0, float(query_timeout_seconds)))
        self._outage_detected = False
        self._manager_error_suppressed: str | None = None
        self._load_lock = asyncio.Lock()
        self._initialization_observed = False
        self._initialization_marker_written = False

    @property
    def connected(self) -> bool:
        return self._collection is not None

    def _database_handle(self) -> Any:
        if self._manager is not None:
            return getattr(self._manager, "db", None)
        return self._database

    def _current_collection(self) -> Any:
        db = self._database_handle()
        if db is not None:
            self._collection = db[ADVISORY_RULES_COLLECTION]
        return self._collection

    def _known_mongo_outage(self) -> bool:
        manager_error = getattr(self._manager, "last_error", None) if self._manager is not None else None
        if not manager_error:
            self._manager_error_suppressed = None
        new_manager_error = bool(manager_error and manager_error != self._manager_error_suppressed)
        return self._outage_detected or new_manager_error

    def _mark_healthy(self) -> None:
        self._outage_detected = False
        manager_error = getattr(self._manager, "last_error", None) if self._manager is not None else None
        self._manager_error_suppressed = str(manager_error) if manager_error else None

    async def attach_db(self, db: Any) -> None:
        """Attach an already-created shared database and seed defaults idempotently."""
        self._database = db
        self._manager = None
        self._collection = db[ADVISORY_RULES_COLLECTION] if db is not None else None
        self._initialization_observed = False
        self._initialization_marker_written = False
        await self._cache.clear()
        if self._collection is not None:
            await self.seed_defaults()

    async def _write_initialization_marker(self, collection: Any) -> bool:
        try:
            result = await asyncio.wait_for(
                collection.update_one(
                    {"_id": ADVISORY_RULES_INITIALIZATION_MARKER_ID},
                    {"$setOnInsert": {"_id": ADVISORY_RULES_INITIALIZATION_MARKER_ID}},
                    upsert=True,
                ),
                timeout=self._query_timeout,
            )
        except asyncio.CancelledError:
            raise
        except (PyMongoError, asyncio.TimeoutError, TimeoutError, OSError, ConnectionError):
            self._outage_detected = True
            log.info(
                "WEATHER_ADVISORY_RULES_DB_FAILURE stage=initialization_marker_write "
                "failure_code=mongo_unavailable"
            )
            return False
        if not bool(getattr(result, "acknowledged", True)):
            self._outage_detected = True
            log.info(
                "WEATHER_ADVISORY_RULES_DB_FAILURE stage=initialization_marker_write "
                "failure_code=write_unconfirmed"
            )
            return False
        return True

    async def seed_defaults(self) -> bool:
        """Initialize defaults once, adopting legacy config without replacing it."""
        collection = self._current_collection()
        if collection is None:
            return False
        try:
            config = await asyncio.wait_for(
                collection.find_one({"_id": ADVISORY_RULES_DOCUMENT_ID}),
                timeout=self._query_timeout,
            )
        except asyncio.CancelledError:
            raise
        except (PyMongoError, asyncio.TimeoutError, TimeoutError, OSError, ConnectionError):
            self._outage_detected = True
            log.info(
                "WEATHER_ADVISORY_RULES_DB_FAILURE stage=initialization_config_read "
                "failure_code=mongo_unavailable"
            )
            return False

        if config is None:
            if self._initialization_observed:
                self._mark_healthy()
                return False
            try:
                marker = await asyncio.wait_for(
                    collection.find_one({"_id": ADVISORY_RULES_INITIALIZATION_MARKER_ID}),
                    timeout=self._query_timeout,
                )
            except asyncio.CancelledError:
                raise
            except (PyMongoError, asyncio.TimeoutError, TimeoutError, OSError, ConnectionError):
                self._outage_detected = True
                log.info(
                    "WEATHER_ADVISORY_RULES_DB_FAILURE stage=initialization_marker_read "
                    "failure_code=mongo_unavailable"
                )
                return False
            if marker is not None:
                # A marker with no config means the singleton was removed after
                # initialization. Keep that intentional deletion; do not reseed.
                self._initialization_observed = True
                self._initialization_marker_written = True
                self._mark_healthy()
                return False

            try:
                result = await asyncio.wait_for(
                    collection.update_one(
                        {"_id": ADVISORY_RULES_DOCUMENT_ID},
                        {"$setOnInsert": {**_default_config(), "_id": ADVISORY_RULES_DOCUMENT_ID,
                                          "updated_by": "system-default"}},
                        upsert=True,
                    ),
                    timeout=self._query_timeout,
                )
            except asyncio.CancelledError:
                raise
            except (PyMongoError, asyncio.TimeoutError, TimeoutError, OSError, ConnectionError):
                self._outage_detected = True
                log.info("WEATHER_ADVISORY_RULES_DB_FAILURE stage=seed failure_code=mongo_unavailable")
                return False
            if not bool(getattr(result, "acknowledged", True)):
                self._outage_detected = True
                log.info("WEATHER_ADVISORY_RULES_DB_FAILURE stage=seed failure_code=write_unconfirmed")
                return False

        self._initialization_observed = True
        # This is deliberately after the existing-config adoption or successful
        # $setOnInsert. A crash before here leaves no marker and startup can retry.
        if not await self._write_initialization_marker(collection):
            return False
        self._initialization_marker_written = True
        self._mark_healthy()
        return True

    async def get_config(self, *, refresh: bool = False) -> dict[str, Any] | None:
        """Return a fresh validated copy or `None` when MongoDB/config is unavailable."""
        collection = self._current_collection()
        if collection is None:
            return None
        if not refresh and not self._known_mongo_outage():
            cached = await self._cache.get(ADVISORY_RULES_DOCUMENT_ID)
            if cached is not None:
                return copy.deepcopy(cached)

        async with self._load_lock:
            if not refresh and not self._known_mongo_outage():
                cached = await self._cache.get(ADVISORY_RULES_DOCUMENT_ID)
                if cached is not None:
                    return copy.deepcopy(cached)
            try:
                raw = await asyncio.wait_for(
                    collection.find_one({"_id": ADVISORY_RULES_DOCUMENT_ID}),
                    timeout=self._query_timeout,
                )
            except asyncio.CancelledError:
                raise
            except (PyMongoError, asyncio.TimeoutError, TimeoutError, OSError, ConnectionError):
                self._outage_detected = True
                log.info("WEATHER_ADVISORY_RULES_DB_FAILURE stage=read failure_code=mongo_unavailable")
                return None
            if raw is None:
                # Only a database with no config and no durable initialization
                # marker may receive defaults. A marker with a missing config is
                # treated as an intentional deletion and remains unusable.
                if not await self.seed_defaults():
                    return None
                try:
                    raw = await asyncio.wait_for(
                        collection.find_one({"_id": ADVISORY_RULES_DOCUMENT_ID}),
                        timeout=self._query_timeout,
                    )
                except asyncio.CancelledError:
                    raise
                except (PyMongoError, asyncio.TimeoutError, TimeoutError, OSError, ConnectionError):
                    self._outage_detected = True
                    log.info("WEATHER_ADVISORY_RULES_DB_FAILURE stage=read failure_code=mongo_unavailable")
                    return None
            if raw is None:
                self._mark_healthy()
                return None
            if self._initialization_marker_written:
                self._mark_healthy()
            else:
                # Backward-compatible adoption for callers that read from a
                # repository constructed with a DB handle without attach_db().
                marker_written = await self._write_initialization_marker(collection)
                # The observed config establishes state locally even if the
                # marker write fails; do not reseed after a later local deletion.
                self._initialization_observed = True
                self._initialization_marker_written = marker_written
                if marker_written:
                    self._mark_healthy()
            try:
                config = _normalize_config(raw)
            except ValueError as exc:
                await self._cache.clear()
                log.warning("WEATHER_ADVISORY_RULES_INVALID stage=validation failure_code=%s", str(exc)[:48])
                return None
            await self._cache.set(ADVISORY_RULES_DOCUMENT_ID, config, ttl_seconds=self._cache_ttl)
            return copy.deepcopy(config)

    @property
    def persistence_state(self) -> str:
        if self._current_collection() is None or self._outage_detected:
            return "unavailable"
        return "connected"

    async def update_config(
        self,
        config: Mapping[str, Any],
        *,
        updated_by: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Atomically persist a validated document with an optimistic version check."""
        normalized = _normalize_config(config)
        actor = " ".join(re.sub(r"@(?!\u200b)", "@\u200b", str(updated_by or "dashboard")).split())[:80] or "dashboard"
        collection = self._current_collection()
        if collection is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        current = await self.get_config(refresh=True)
        if current is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        current_version = current["version"]
        if expected_version is not None and expected_version != current_version:
            raise WeatherAdvisoryConflict(current_version)
        normalized["version"] = current_version + 1
        normalized["updated_by"] = actor
        updated_at = datetime.now(timezone.utc)
        normalized["updated_at"] = updated_at
        document = {
            "_id": ADVISORY_RULES_DOCUMENT_ID,
            **normalized,
        }
        # Schema-v1 documents predate the revision field. Matching their schema version
        # makes their first Dashboard update atomic; schema-v2 documents use version CAS.
        selector = {
            "_id": ADVISORY_RULES_DOCUMENT_ID,
            "$or": [{"version": current_version}, {"schema_version": 1}],
        }
        try:
            result = await asyncio.wait_for(
                collection.replace_one(selector, document, upsert=False),
                timeout=self._query_timeout,
            )
        except asyncio.CancelledError:
            raise
        except (PyMongoError, asyncio.TimeoutError, TimeoutError, OSError, ConnectionError):
            self._outage_detected = True
            log.info("WEATHER_ADVISORY_RULES_DB_FAILURE stage=write failure_code=mongo_unavailable")
            raise RuntimeError("weather_advisory_rules_unavailable") from None
        if not bool(getattr(result, "acknowledged", True)):
            self._outage_detected = True
            raise RuntimeError("weather_advisory_rules_write_unconfirmed")
        if getattr(result, "matched_count", 1) != 1:
            latest = await self.get_config(refresh=True)
            raise WeatherAdvisoryConflict(latest["version"] if latest else current_version)
        try:
            persisted = await asyncio.wait_for(
                collection.find_one({"_id": ADVISORY_RULES_DOCUMENT_ID}), timeout=self._query_timeout,
            )
        except asyncio.CancelledError:
            raise
        except (PyMongoError, asyncio.TimeoutError, TimeoutError, OSError, ConnectionError):
            self._outage_detected = True
            log.info("WEATHER_ADVISORY_RULES_DB_FAILURE stage=verify failure_code=mongo_unavailable")
            raise RuntimeError("weather_advisory_rules_write_unconfirmed") from None
        if not isinstance(persisted, Mapping) or persisted.get("version") != normalized["version"]:
            latest = _normalize_config(persisted) if isinstance(persisted, Mapping) else None
            raise WeatherAdvisoryConflict(latest["version"] if latest else current_version)
        try:
            confirmed = _normalize_config(persisted)
        except ValueError as exc:
            self._outage_detected = True
            raise RuntimeError("weather_advisory_rules_write_unconfirmed") from exc
        self._mark_healthy()
        await self._cache.set(ADVISORY_RULES_DOCUMENT_ID, confirmed, ttl_seconds=self._cache_ttl)
        return copy.deepcopy(confirmed)

    async def restore_default(self, rule_id: str, *, expected_version: int, updated_by: str) -> dict[str, Any]:
        """Restore one built-in advisory's author-maintained copy without resetting peers."""
        try:
            code = AdvisoryCode(rule_id)
        except (TypeError, ValueError):
            raise KeyError("default_rule_not_found") from None
        config = await self.get_config(refresh=True)
        if config is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        rule = next((item for item in config["rules"] if item["id"] == code.value), None)
        base = localized_advisory(code, "en")
        vi = localized_advisory(code, "vi")
        if rule is None or base is None or vi is None:
            raise KeyError("default_rule_not_found")
        rule.update({
            "enabled": True,
            "severity": base.severity.value,
            "priority": base.priority,
            "tags": list(base.condition_tags),
            "emoji": advisory_emoji(code, base.condition_tags),
            "text": {"vi": vi.text, "en": base.text},
        })
        return await self.update_config(config, updated_by=updated_by, expected_version=expected_version)

    async def dashboard_list(
        self,
        *,
        search: str = "",
        enabled: bool | None = None,
        severity: str | None = None,
        kind: str = "all",
        limit: int = 100,
    ) -> dict[str, Any] | None:
        """Return a bounded, filtered projection sourced from the authoritative document."""
        config = await self.get_config(refresh=True)
        if config is None:
            return None
        query = " ".join(str(search or "").split()).casefold()[:80]
        entries: list[dict[str, Any]] = []
        for item in config["rules"]:
            entries.append({**copy.deepcopy(item), "kind": "default", "editable": True, "deletable": False})
        for item in config["custom_rules"]:
            entries.append({**copy.deepcopy(item), "kind": "custom", "editable": True, "deletable": True})
        entries = [
            item for item in entries
            if (enabled is None or item["enabled"] is enabled)
            and (severity is None or item["severity"] == severity)
            and (kind == "all" or item["kind"] == kind)
            and (not query or query in json.dumps(item, ensure_ascii=False).casefold())
        ]
        entries.sort(key=lambda item: (-item["priority"], item["id"]))
        safe_limit = max(1, min(100, int(limit)))
        return {
            "rules": entries[:safe_limit],
            "total": len(entries),
            "version": config["version"],
            "updated_at": config["updated_at"],
            "updated_by": config["updated_by"],
            "persistence": self.persistence_state,
        }

    async def create_custom_rule(self, rule: Mapping[str, Any], *, updated_by: str) -> dict[str, Any]:
        config = await self.get_config(refresh=True)
        if config is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        if len(config["custom_rules"]) >= MAX_CUSTOM_RULES:
            raise ValueError("maximum_custom_rules_reached")
        try:
            clean = AdvisoryRuleDraft.model_validate(rule).model_dump()
        except (TypeError, ValueError, ValidationError) as exc:
            raise ValueError("invalid_custom_rule") from exc
        clean["id"] = f"custom-{secrets.token_hex(12)}"
        config["custom_rules"].append(clean)
        saved = await self.update_config(config, updated_by=updated_by, expected_version=config["version"])
        return {"rule": copy.deepcopy(clean), "version": saved["version"], "updated_at": saved["updated_at"],
                "updated_by": saved["updated_by"]}

    async def update_custom_rule(
        self, rule_id: str, rule: Mapping[str, Any], *, expected_version: int, updated_by: str,
    ) -> dict[str, Any]:
        config = await self.get_config(refresh=True)
        if config is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        try:
            clean = AdvisoryRuleDraft.model_validate(rule).model_dump()
        except (TypeError, ValueError, ValidationError) as exc:
            raise ValueError("invalid_custom_rule") from exc
        target = next((item for item in config["custom_rules"] if item["id"] == rule_id), None)
        if target is None:
            raise KeyError("custom_rule_not_found")
        clean["id"] = rule_id
        config["custom_rules"][config["custom_rules"].index(target)] = clean
        saved = await self.update_config(config, updated_by=updated_by, expected_version=expected_version)
        return {"rule": copy.deepcopy(clean), "version": saved["version"], "updated_at": saved["updated_at"],
                "updated_by": saved["updated_by"]}

    async def update_default_rule(
        self, rule_id: str, patch: Mapping[str, Any], *, expected_version: int, updated_by: str,
    ) -> dict[str, Any]:
        config = await self.get_config(refresh=True)
        if config is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        try:
            code = AdvisoryCode(rule_id)
        except (TypeError, ValueError):
            raise KeyError("default_rule_not_found") from None
        target = next((item for item in config["rules"] if item["id"] == code.value), None)
        if target is None:
            raise KeyError("default_rule_not_found")
        for key in ("enabled", "severity", "priority", "tags", "emoji", "text"):
            if key in patch and patch[key] is not None:
                target[key] = copy.deepcopy(patch[key])
        normalized = _normalize_config(config)
        saved = await self.update_config(normalized, updated_by=updated_by, expected_version=expected_version)
        updated = next(item for item in saved["rules"] if item["id"] == code.value)
        return {"rule": copy.deepcopy(updated), "version": saved["version"], "updated_at": saved["updated_at"],
                "updated_by": saved["updated_by"]}

    async def update_rule_state(
        self,
        rule_id: str,
        *,
        expected_version: int,
        updated_by: str,
        enabled: bool | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        config = await self.get_config(refresh=True)
        if config is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        target = next((item for item in (*config["rules"], *config["custom_rules"]) if item["id"] == rule_id), None)
        if target is None:
            raise KeyError("rule_not_found")
        if enabled is not None:
            target["enabled"] = enabled
        if priority is not None:
            target["priority"] = priority
        saved = await self.update_config(config, updated_by=updated_by, expected_version=expected_version)
        updated = next(item for item in (*saved["rules"], *saved["custom_rules"]) if item["id"] == rule_id)
        return {"rule": copy.deepcopy(updated), "version": saved["version"], "updated_at": saved["updated_at"],
                "updated_by": saved["updated_by"]}

    async def delete_custom_rule(self, rule_id: str, *, expected_version: int, updated_by: str) -> dict[str, Any]:
        config = await self.get_config(refresh=True)
        if config is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        before = len(config["custom_rules"])
        config["custom_rules"] = [item for item in config["custom_rules"] if item["id"] != rule_id]
        if len(config["custom_rules"]) == before:
            raise KeyError("custom_rule_not_found")
        saved = await self.update_config(config, updated_by=updated_by, expected_version=expected_version)
        return {"deleted": rule_id, "version": saved["version"], "updated_at": saved["updated_at"],
                "updated_by": saved["updated_by"]}

    async def preview_rule(self, rule: Mapping[str, Any]) -> dict[str, str]:
        """Render both validated languages without calling Gemini, Discord, or persistence."""
        try:
            clean = AdvisoryRuleDraft.model_validate(rule).model_dump()
        except (TypeError, ValueError, ValidationError) as exc:
            raise ValueError("invalid_custom_rule") from exc
        first = clean["conditions"][0]
        context = {
            "value": _format_number(first["value"]), "threshold": _format_number(first["value"]),
            "unit": first["unit"], "field": first["field"], "scope": first["scope"],
            "window_hours": str(first["window_hours"]), "window_days": str(first["window_days"]),
            "rule_name": clean["name"],
        }
        return {language: _render_template(text, context) for language, text in clean["text"].items()}

    async def test_sample(
        self,
        selected_rule_id: str,
        sample: Mapping[str, Any],
        *,
        draft: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        config = await self.get_config(refresh=True)
        if config is None:
            raise RuntimeError("weather_advisory_rules_unavailable")
        all_rules = [{**item, "kind": "default"} for item in config["rules"]]
        all_rules.extend({**item, "kind": "custom"} for item in config["custom_rules"])
        selected = None
        if draft is not None:
            try:
                clean = AdvisoryRuleDraft.model_validate(draft).model_dump()
            except (TypeError, ValueError, ValidationError) as exc:
                raise ValueError("invalid_custom_rule") from exc
            selected = {"id": selected_rule_id, "kind": "custom", **clean}
            all_rules.append(selected)
        else:
            selected = next((item for item in all_rules if item["id"] == selected_rule_id), None)
        if selected is None:
            raise KeyError("rule_not_found")
        matches = [
            {"id": item["id"], "name": item.get("name", item["id"]), "kind": item["kind"],
             "priority": item["priority"], "severity": item["severity"]}
            for item in all_rules
            if item["enabled"] and (
                _custom_rule_matches(item, sample) if item["kind"] == "custom"
                else _default_rule_matches(item["id"], config, sample)
            )
        ]
        matches.sort(key=lambda item: (-item["priority"], item["id"]))
        selected_condition_match = (
            _custom_rule_matches(selected, sample) if selected["kind"] == "custom"
            else _default_rule_matches(selected["id"], config, sample)
        )
        selected_match = bool(selected.get("enabled")) and selected_condition_match
        selected_position = next((index + 1 for index, item in enumerate(matches) if item["id"] == selected_rule_id), None)
        return {
            "selected": {"id": selected_rule_id, "kind": selected["kind"], "enabled": bool(selected.get("enabled")),
                         "matched": selected_match, "conditions_match": selected_condition_match,
                         "priority": selected["priority"], "rank": selected_position},
            "matches": matches[:MAX_ADVISORY_MESSAGES],
            "competing": matches[:10],
            "version": config["version"],
        }

    async def resolve(
        self,
        current: Any,
        forecast: Any,
        *,
        locale: str,
    ) -> tuple[AdvisoryMessage, ...] | None:
        """Evaluate the shared semantic rules with persisted thresholds and localized data."""
        config = await self.get_config()
        if config is None:
            return None
        from app.features.weather.advisory import rule_based_advisories

        emergency = rule_based_advisories(
            current,
            forecast,
            locale=locale,
            thresholds=AdvisoryThresholds(**config["thresholds"]),
        )
        language = "vi" if locale.split("-", 1)[0].casefold() == "vi" else "en"
        configured = {rule["id"]: rule for rule in config["rules"]}
        results: list[AdvisoryMessage] = []
        for match in emergency:
            rule = configured.get(match.code.value)
            if rule is None or not rule["enabled"]:
                continue
            results.append(AdvisoryMessage(
                code=match.code,
                severity=Severity(rule["severity"]),
                priority=rule["priority"],
                text=rule["text"][language],
                language=language,
                emoji=rule.get("emoji") or advisory_emoji(match.code),
                source="mongodb",
                rule_id=rule["id"],
                condition_tags=tuple(rule["tags"]),
                evidence=match.evidence,
            ))
        sample = _sample_from_weather(current, forecast)
        for rule in config["custom_rules"]:
            if not rule["enabled"] or not _custom_rule_matches(rule, sample):
                continue
            condition = rule["conditions"][0]
            result_value = _aggregate_condition_values(condition, sample)
            value = result_value if isinstance(result_value, (int, float)) else condition["value"]
            context = {
                "value": _format_number(value), "threshold": _format_number(condition["value"]),
                "unit": condition["unit"], "field": condition["field"], "scope": condition["scope"],
                "window_hours": str(condition["window_hours"]), "window_days": str(condition["window_days"]),
                "rule_name": rule["name"],
            }
            results.append(AdvisoryMessage(
                code=AdvisoryCode.INSUFFICIENT_DATA,
                severity=Severity(rule["severity"]),
                priority=rule["priority"],
                text=_render_template(rule["text"][language], context),
                language=language,
                emoji=rule["emoji"],
                source="mongodb",
                rule_id=rule["id"],
                condition_tags=tuple(rule["tags"]),
            ))
        results.sort(key=lambda item: (-item.priority, item.code.value))
        return tuple(results[:MAX_ADVISORY_MESSAGES])


class WeatherAdvisoryConflict(RuntimeError):
    """Raised when the Dashboard writes against an obsolete document revision."""

    def __init__(self, current_version: int) -> None:
        super().__init__("weather_advisory_rules_conflict")
        self.current_version = current_version


def _format_number(value: Any) -> str:
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return f"{float(value):g}"
    return "—"


def _render_template(template: str, context: Mapping[str, str]) -> str:
    return re.sub(r"\{([a-z_]+)\}", lambda match: context.get(match.group(1), ""), template)


def _sample_from_weather(current: Any, forecast: Any) -> dict[str, Any]:
    current_units = dict(getattr(current, "units", ()) or ()) if current is not None else {}
    sample_current = None
    if current is not None:
        sample_current = {
            "temperature": _to_celsius(current.temperature, current.unit, current_units.get("temperature_2m")),
            "precipitation": _to_mm(current.precipitation, current_units.get("precipitation")),
            "humidity": current.humidity,
            "wind_speed": _to_kmh(current.wind_speed, current_units.get("wind_speed_10m")),
            "wind_gust": _to_kmh(current.wind_gusts, current_units.get("wind_gusts_10m")),
            "uv_index": current.uv_index,
            "weather_code": current.weather_code,
        }
    hourly: list[dict[str, Any]] = []
    current_hourly = getattr(current, "hourly", ()) if current is not None else ()
    forecast_hourly = getattr(forecast, "hourly", ()) if forecast is not None else ()
    for hour, units in (
        *((item, dict(getattr(current, "hourly_units", ()) or ())) for item in current_hourly),
        *((item, dict(getattr(forecast, "hourly_units", ()) or ())) for item in forecast_hourly),
    ):
        hourly.append({
            "temperature": _to_celsius(hour.temperature, getattr(current, "unit", None) or getattr(forecast, "unit", None), units.get("temperature_2m")),
            "precipitation": _to_mm(hour.precipitation, units.get("precipitation")),
            "precipitation_probability": hour.precipitation_probability,
            "humidity": hour.humidity,
            "wind_speed": _to_kmh(hour.wind_speed, units.get("wind_speed_10m")),
            "wind_gust": _to_kmh(hour.wind_gusts, units.get("wind_gusts_10m")),
            "uv_index": hour.uv_index,
            "weather_code": hour.weather_code,
        })
    daily: list[dict[str, Any]] = []
    if forecast is not None:
        forecast_units = dict(getattr(forecast, "units", ()) or ())
        for day in tuple(getattr(forecast, "days", ()) or ())[:7]:
            daily.append({
                "temperature_max": _to_celsius(day.temperature_max, forecast.unit, forecast_units.get("temperature_2m_max")),
                "temperature_min": _to_celsius(day.temperature_min, forecast.unit, forecast_units.get("temperature_2m_min")),
                "precipitation": _to_mm(day.precipitation_sum, forecast_units.get("precipitation_sum")),
                "precipitation_probability": day.precipitation_probability_max,
                "uv_index": day.uv_index_max,
                "wind_speed": _to_kmh(day.wind_speed_max, forecast_units.get("wind_speed_10m_max")),
                "wind_gust": _to_kmh(day.wind_gusts_max, forecast_units.get("wind_gusts_10m_max")),
                "weather_code": day.weather_code,
            })
    return {"current": sample_current, "hourly": hourly, "daily": daily}


def _condition_values(condition: Mapping[str, Any], sample: Mapping[str, Any]) -> list[float]:
    scope = condition["scope"]
    if scope == "current":
        rows = [sample.get("current")] if sample.get("current") is not None else []
    else:
        rows = list(sample.get(scope) or [])
    if scope == "hourly":
        rows = rows[-int(condition["window_hours"]):]
    elif scope == "daily":
        rows = rows[:int(condition["window_days"])]
    field_name = condition["field"]
    values = [row.get(field_name) for row in rows if isinstance(row, Mapping) and row.get(field_name) is not None]
    normalized: list[float] = []
    for raw_value in values:
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)) or not math.isfinite(float(raw_value)):
            continue
        normalized.append(float(raw_value))
    return normalized


def _threshold_in_canonical_unit(condition: Mapping[str, Any], value: float) -> float:
    unit = condition["unit"]
    if condition["field"].startswith("temperature") and unit == "fahrenheit":
        return (value - 32.0) * 5.0 / 9.0
    if condition["field"] == "precipitation" and unit == "inch":
        return value * 25.4
    if condition["field"] in {"wind_speed", "wind_gust"}:
        if unit == "mph":
            return value * 1.609344
        if unit == "mps":
            return value * 3.6
    return value


def _compare(value: float, operator: str, threshold: float, upper: float | None) -> bool:
    return {
        "gt": value > threshold, "gte": value >= threshold, "lt": value < threshold, "lte": value <= threshold,
        "eq": math.isclose(value, threshold, rel_tol=0.0, abs_tol=1e-9),
        "neq": not math.isclose(value, threshold, rel_tol=0.0, abs_tol=1e-9),
        "between": threshold <= value <= (upper if upper is not None else threshold),
    }.get(operator, False)


def _aggregate_condition_values(condition: Mapping[str, Any], sample: Mapping[str, Any]) -> float | bool | None:
    values = _condition_values(condition, sample)
    if not values:
        return None
    aggregation = condition["aggregation"]
    if aggregation == "any":
        return any(_compare(value, condition["operator"], _threshold_in_canonical_unit(condition, condition["value"]),
                            _threshold_in_canonical_unit(condition, condition["value_to"]) if condition.get("value_to") is not None else None)
                   for value in values)
    if aggregation == "all":
        return all(_compare(value, condition["operator"], _threshold_in_canonical_unit(condition, condition["value"]),
                            _threshold_in_canonical_unit(condition, condition["value_to"]) if condition.get("value_to") is not None else None)
                   for value in values)
    if aggregation == "max":
        return max(values)
    if aggregation == "min":
        return min(values)
    if aggregation == "mean":
        return sum(values) / len(values)
    return values[-1]


def _condition_matches(condition: Mapping[str, Any], sample: Mapping[str, Any]) -> bool:
    aggregate = _aggregate_condition_values(condition, sample)
    if aggregate is None:
        return False
    if isinstance(aggregate, bool):
        return aggregate
    return _compare(
        aggregate,
        condition["operator"],
        _threshold_in_canonical_unit(condition, condition["value"]),
        _threshold_in_canonical_unit(condition, condition["value_to"]) if condition.get("value_to") is not None else None,
    )


def _custom_rule_matches(rule: Mapping[str, Any], sample: Mapping[str, Any]) -> bool:
    conditions = rule.get("conditions") or []
    results = [_condition_matches(condition, sample) for condition in conditions]
    return bool(results) and (all(results) if rule.get("condition_mode") == "all" else any(results))


def _default_rule_matches(rule_id: str, config: Mapping[str, Any], sample: Mapping[str, Any]) -> bool:
    thresholds = config["thresholds"]
    definitions: dict[str, tuple[str, str, str, str, str]] = {
        "RAIN_EXPECTED": ("precipitation_probability", "hourly", "gte", "rain_probability_percent", "percent"),
        "ONGOING": ("precipitation", "current", "gte", "meaningful_precipitation_mm", "mm"),
        "HEAVY_RAIN": ("precipitation", "current", "gte", "heavy_hourly_precipitation_mm", "mm"),
        "HIGH_TEMPERATURE": ("temperature_max", "daily", "gte", "high_temperature_celsius", "celsius"),
        "EXTREME_HEAT": ("temperature_max", "daily", "gte", "extreme_heat_celsius", "celsius"),
        "HIGH_UV": ("uv_index", "current", "gte", "high_uv_index", "index"),
        "STRONG_WIND": ("wind_speed", "current", "gte", "strong_wind_kmh", "kmh"),
        "STRONG_WIND_GUSTS": ("wind_gust", "current", "gte", "strong_gust_kmh", "kmh"),
        "HIGH_HUMIDITY": ("humidity", "current", "gte", "high_humidity_percent", "percent"),
        "FOG": ("weather_code", "current", "eq", "__fog_code", "code"),
        "SNOW": ("weather_code", "current", "eq", "__snow_code", "code"),
        "THUNDERSTORM": ("weather_code", "current", "eq", "__thunder_code", "code"),
        "HAIL": ("weather_code", "current", "eq", "__hail_code", "code"),
    }
    definition = definitions.get(rule_id)
    if definition is None:
        return False
    field_name, scope, operator, threshold_key, unit = definition
    if threshold_key.startswith("__"):
        code_sets = {
            "__fog_code": {45, 48}, "__snow_code": {71, 73, 75, 77, 85, 86},
            "__thunder_code": {95, 96, 99}, "__hail_code": {96, 99},
        }
        code = sample.get("current", {}).get("weather_code") if isinstance(sample.get("current"), Mapping) else None
        return code in code_sets[threshold_key]
    threshold = float(thresholds[threshold_key])
    condition = {
        "field": field_name, "scope": scope, "operator": operator, "value": threshold, "value_to": None,
        "unit": unit, "aggregation": "max", "window_hours": 48 if scope == "hourly" else 0,
        "window_days": 7 if scope == "daily" else 0,
    }
    return _condition_matches(condition, sample)

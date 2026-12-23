from __future__ import annotations

import asyncio
import copy
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pymongo.errors import PyMongoError

from app.features.weather.advisory import AdvisoryCode
from app.features.weather.rules_repository import (
    ADVISORY_RULES_DOCUMENT_ID,
    ADVISORY_RULES_INITIALIZATION_MARKER_ID,
    WeatherAdvisoryConflict,
    WeatherAdvisoryRuleRepository,
    _default_config,
)
from app.features.weather.schemas import TemperatureUnit, WeatherCurrent


class _RulesCollection:
    def __init__(self, *, initialization_barrier: bool = False):
        self.documents = {}
        self.fail_reads = False
        self.fail_marker_reads = False
        self.fail_marker_writes = False
        self.find_calls = 0
        self.update_calls = 0
        self.insert_calls = {}
        self.initialization_barrier = asyncio.Barrier(2) if initialization_barrier else None

    @property
    def document(self):
        return self.documents.get(ADVISORY_RULES_DOCUMENT_ID)

    @document.setter
    def document(self, value):
        if value is None:
            self.documents.pop(ADVISORY_RULES_DOCUMENT_ID, None)
        else:
            self.documents[ADVISORY_RULES_DOCUMENT_ID] = value

    @property
    def marker(self):
        return self.documents.get(ADVISORY_RULES_INITIALIZATION_MARKER_ID)

    @marker.setter
    def marker(self, value):
        if value is None:
            self.documents.pop(ADVISORY_RULES_INITIALIZATION_MARKER_ID, None)
        else:
            self.documents[ADVISORY_RULES_INITIALIZATION_MARKER_ID] = value

    async def update_one(self, query, update, *, upsert=False):
        self.update_calls += 1
        document_id = query["_id"]
        if document_id == ADVISORY_RULES_INITIALIZATION_MARKER_ID and self.fail_marker_writes:
            raise PyMongoError("simulated marker write failure")
        inserted = document_id not in self.documents
        if inserted and upsert:
            self.documents[document_id] = copy.deepcopy(update.get("$setOnInsert", {}))
            self.insert_calls[document_id] = self.insert_calls.get(document_id, 0) + 1
        return SimpleNamespace(acknowledged=True, matched_count=int(not inserted))

    async def find_one(self, query):
        self.find_calls += 1
        document_id = query["_id"]
        if self.fail_reads:
            raise PyMongoError("simulated database outage")
        if document_id == ADVISORY_RULES_INITIALIZATION_MARKER_ID and self.fail_marker_reads:
            raise PyMongoError("simulated marker read failure")
        document = copy.deepcopy(self.documents.get(document_id))
        if document is None and self.initialization_barrier is not None:
            await self.initialization_barrier.wait()
        return document

    async def replace_one(self, query, document, *, upsert=False):
        document_id = query["_id"]
        if document_id in self.documents or upsert:
            self.documents[document_id] = copy.deepcopy(document)
        return SimpleNamespace(acknowledged=True, matched_count=1)


class _Database:
    def __init__(self, *, initialization_barrier: bool = False):
        self.collections = {}
        self.initialization_barrier = initialization_barrier

    def __getitem__(self, name):
        if name not in self.collections:
            self.collections[name] = _RulesCollection(initialization_barrier=self.initialization_barrier)
        return self.collections[name]


class _Manager:
    def __init__(self):
        self.db = _Database()
        self.last_error = None


def _current() -> WeatherCurrent:
    return WeatherCurrent(
        location_id="verified",
        timezone="UTC",
        unit=TemperatureUnit.CELSIUS,
        time=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
        temperature=36.0,
        apparent_temperature=38.0,
        humidity=60.0,
        wind_speed=10.0,
        weather_code=0,
        weather_description="Clear sky",
        weather_emoji="☀️",
        uv_index=8.0,
        precipitation=0.0,
        pressure=1010.0,
        sunrise=None,
        sunset=None,
        retrieved_at=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
        units=(
            ("temperature_2m", "°C"), ("apparent_temperature", "°C"),
            ("relative_humidity_2m", "%"), ("wind_speed_10m", "km/h"),
            ("uv_index", ""), ("precipitation", "mm"),
        ),
        units_verified=True,
    )


@pytest.mark.asyncio
async def test_default_seed_is_idempotent_and_mongodb_rules_keep_backend_emoji():
    database = _Database()
    repository = WeatherAdvisoryRuleRepository(database)
    await repository.attach_db(database)
    collection = database["weather_advisory_rules"]
    collection.document["rules"][0]["text"]["en"] = "Admin-authored rain note."

    assert await repository.seed_defaults() is True
    config = await repository.get_config()
    assert collection.document["rules"][0]["text"]["en"] == "Admin-authored rain note."
    assert config is not None

    messages = await repository.resolve(_current(), None, locale="en")
    assert messages
    assert all(message.source == "mongodb" for message in messages)
    assert all(message.emoji != "" for message in messages)
    assert all(message.rule_id == message.code.value for message in messages)
    assert any(message.code is AdvisoryCode.HIGH_TEMPERATURE for message in messages)


@pytest.mark.asyncio
async def test_concurrent_first_initialization_is_idempotent():
    database = _Database(initialization_barrier=True)
    collection = database["weather_advisory_rules"]
    repositories = [WeatherAdvisoryRuleRepository(database) for _ in range(2)]

    assert await asyncio.gather(*(repository.seed_defaults() for repository in repositories)) == [True, True]
    assert set(collection.documents) == {
        ADVISORY_RULES_DOCUMENT_ID,
        ADVISORY_RULES_INITIALIZATION_MARKER_ID,
    }
    assert collection.insert_calls[ADVISORY_RULES_DOCUMENT_ID] == 1
    assert collection.insert_calls[ADVISORY_RULES_INITIALIZATION_MARKER_ID] == 1
    assert collection.document["updated_by"] == "system-default"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["configured", "empty", "disabled", "admin-edited"])
async def test_existing_configs_are_adopted_without_modification(kind):
    database = _Database()
    collection = database["weather_advisory_rules"]
    existing = _default_config()
    existing["_id"] = ADVISORY_RULES_DOCUMENT_ID
    if kind == "empty":
        existing.update({"rules": [], "custom_rules": [], "updated_by": "admin-empty"})
    elif kind == "disabled":
        for rule in existing["rules"]:
            rule["enabled"] = False
        existing["updated_by"] = "admin-disabled"
    elif kind == "admin-edited":
        existing["version"] = 47
        existing["rules"][0]["priority"] = 99
        existing["rules"][0]["text"]["en"] = "Admin-authored advisory."
        existing["updated_by"] = "weather-admin"
    collection.document = copy.deepcopy(existing)
    before = copy.deepcopy(collection.document)

    repository = WeatherAdvisoryRuleRepository(database)
    await repository.attach_db(database)

    assert collection.document == before
    assert collection.marker == {"_id": ADVISORY_RULES_INITIALIZATION_MARKER_ID}


@pytest.mark.asyncio
async def test_deleted_config_is_not_reseeded_after_initialization_marker_exists():
    database = _Database()
    collection = database["weather_advisory_rules"]
    repository = WeatherAdvisoryRuleRepository(database)
    assert await repository.seed_defaults() is True
    del collection.documents[ADVISORY_RULES_DOCUMENT_ID]

    restarted_repository = WeatherAdvisoryRuleRepository(database)
    await restarted_repository.attach_db(database)

    assert collection.document is None
    assert collection.marker == {"_id": ADVISORY_RULES_INITIALIZATION_MARKER_ID}
    assert await restarted_repository.get_config(refresh=True) is None
    assert await restarted_repository.resolve(_current(), None, locale="en") is None
    assert collection.document is None


@pytest.mark.asyncio
async def test_initialization_database_and_marker_failures_are_distinguished(caplog):
    caplog.set_level(logging.INFO, logger="gemini-bot.weather-advisory-rules")
    database = _Database()
    collection = database["weather_advisory_rules"]
    repository = WeatherAdvisoryRuleRepository(database)
    collection.fail_reads = True

    assert await repository.seed_defaults() is False
    assert collection.documents == {}
    assert "stage=initialization_config_read" in caplog.text

    collection.fail_reads = False
    collection.fail_marker_reads = True
    assert await repository.seed_defaults() is False
    assert collection.documents == {}
    assert "stage=initialization_marker_read" in caplog.text

    collection.fail_marker_reads = False
    collection.fail_marker_writes = True
    assert await repository.seed_defaults() is False
    assert collection.document is not None
    assert collection.marker is None
    assert "stage=initialization_marker_write" in caplog.text

    collection.fail_marker_writes = False
    assert await repository.seed_defaults() is True
    assert collection.marker == {"_id": ADVISORY_RULES_INITIALIZATION_MARKER_ID}


@pytest.mark.asyncio
async def test_cached_rules_are_bypassed_during_outage_and_database_recovery_is_probed():
    manager = _Manager()
    repository = WeatherAdvisoryRuleRepository(manager, cache_ttl_seconds=60)
    assert await repository.seed_defaults() is True
    initial = await repository.get_config()
    assert initial is not None

    collection = manager.db["weather_advisory_rules"]
    rain_rule = next(rule for rule in collection.document["rules"] if rule["id"] == AdvisoryCode.RAIN_EXPECTED.value)
    rain_rule["text"]["en"] = "Updated after recovery."
    manager.last_error = "connection lost"
    collection.fail_reads = True
    reads_before_failure = collection.find_calls

    assert await repository.get_config() is None
    assert collection.find_calls == reads_before_failure + 1

    collection.fail_reads = False
    recovered = await repository.get_config()
    assert recovered is not None
    assert next(rule for rule in recovered["rules"] if rule["id"] == AdvisoryCode.RAIN_EXPECTED.value)["text"]["en"] == "Updated after recovery."
    assert repository._outage_detected is False
    reads_after_recovery = collection.find_calls

    # A successful probe suppresses the manager's stale last_error and refreshes the cache.
    assert await repository.get_config() == recovered
    assert collection.find_calls == reads_after_recovery


@pytest.mark.asyncio
async def test_dashboard_custom_rule_updates_are_versioned_cache_visible_and_use_authored_emoji():
    database = _Database()
    repository = WeatherAdvisoryRuleRepository(database, cache_ttl_seconds=60)
    await repository.attach_db(database)
    rule = {
        "name": "Hot current conditions",
        "enabled": True,
        "severity": "high",
        "priority": 100,
        "tags": ["heat"],
        "emoji": "🔥",
        "condition_mode": "all",
        "conditions": [{
            "field": "temperature", "operator": "gte", "value": 35, "unit": "celsius",
            "scope": "current", "aggregation": "latest", "window_hours": 0, "window_days": 0,
        }],
        "text": {"vi": "Nóng {value}{unit}", "en": "Hot {value}{unit}"},
    }
    created = await repository.create_custom_rule(rule, updated_by="test-admin")
    custom_id = created["rule"]["id"]
    assert created["version"] == 2

    messages = await repository.resolve(_current(), None, locale="en")
    custom = next(message for message in messages if message.rule_id == custom_id)
    assert custom.text == "Hot 36celsius"
    assert custom.emoji == "🔥"

    disabled = await repository.update_rule_state(
        custom_id, expected_version=created["version"], updated_by="test-admin", enabled=False,
    )
    assert disabled["version"] == 3
    assert all(message.rule_id != custom_id for message in await repository.resolve(_current(), None, locale="en"))

    with pytest.raises(WeatherAdvisoryConflict) as stale:
        await repository.update_rule_state(
            custom_id, expected_version=created["version"], updated_by="other-admin", enabled=True,
        )
    assert getattr(stale.value, "current_version", None) == disabled["version"]

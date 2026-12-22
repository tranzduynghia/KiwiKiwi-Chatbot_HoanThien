from __future__ import annotations

import copy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pymongo.errors import PyMongoError

from app.features.weather.advisory import AdvisoryCode
from app.features.weather.rules_repository import WeatherAdvisoryConflict, WeatherAdvisoryRuleRepository
from app.features.weather.schemas import TemperatureUnit, WeatherCurrent


class _RulesCollection:
    def __init__(self):
        self.document = None
        self.fail_reads = False
        self.find_calls = 0
        self.update_calls = 0

    async def update_one(self, _query, update, *, upsert=False):
        self.update_calls += 1
        if self.document is None and upsert:
            self.document = copy.deepcopy(update.get("$setOnInsert", {}))
        return SimpleNamespace(acknowledged=True)

    async def find_one(self, _query):
        self.find_calls += 1
        if self.fail_reads:
            raise PyMongoError("simulated database outage")
        return copy.deepcopy(self.document)

    async def replace_one(self, _query, document, *, upsert=False):
        self.document = copy.deepcopy(document)
        return SimpleNamespace(acknowledged=True)


class _Database:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, _RulesCollection())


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

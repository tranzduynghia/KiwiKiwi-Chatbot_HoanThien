from __future__ import annotations

import asyncio

import pytest

from app.core.settings import build_default_config
from app.features.weather import WeatherConfigRepository
from app.features.weather.schemas import WeatherLocation
from app.features.weather.repository import GUILD_WEATHER_COLLECTION


def _verified_location() -> WeatherLocation:
    return WeatherLocation(
        location_id="opaque-server-verified-id",
        name="Hanoi",
        admin="Hanoi",
        country="Vietnam",
        latitude=21.0285,
        longitude=105.8542,
        timezone="Asia/Ho_Chi_Minh",
    )


@pytest.mark.asyncio
async def test_weather_defaults_have_feature_switches_inherited_language_and_no_hardcoded_coordinates(
    app_container,
):
    defaults = build_default_config()["weather"]
    repository = WeatherConfigRepository(config_service=app_container.config_service)

    assert defaults["enabled"] is True
    assert defaults["features"] == {"current": True, "forecast": True, "air_quality": True}
    assert defaults["language"] == "follow_user"
    assert defaults["unit"] == "celsius"
    assert defaults["forecast_days"] in {1, 3, 5, 7}
    assert defaults["fallback_city"] == "ho_chi_minh"
    assert defaults["fallback_location"]["timezone"] == "Asia/Ho_Chi_Minh"
    assert defaults["fallback_location"]["latitude"] is None
    assert defaults["fallback_location"]["longitude"] is None
    assert await repository.get_global() == defaults
    assert await repository.get_guild("123456789") == {
        "location": None, "language": None, "unit": None, "forecast_days": None,
    }


@pytest.mark.asyncio
async def test_global_weather_updates_validate_whitelisted_partials_and_preserve_config_branches(
    app_container, fake_db,
):
    await app_container.sync_coordinator.attach_db(fake_db)
    repository = WeatherConfigRepository(fake_db, app_container.config_service)
    before = await app_container.config_service.get_config()

    changed = await repository.update_global({"features": {"current": False}})
    changed = await repository.update_global({"unit": "fahrenheit", "forecast_days": 7})

    assert changed["enabled"] is True
    assert changed["features"] == {"current": False, "forecast": True, "air_quality": True}
    assert changed["unit"] == "fahrenheit"
    assert changed["forecast_days"] == 7
    config = await app_container.config_service.get_config()
    assert config["ask"] == before["ask"]
    assert config["session"] == before["session"]
    persisted = await fake_db["bot_config"].find_one({"_id": "global"})
    assert persisted["weather"] == changed
    assert any(
        doc.get("section") == "weather" and doc.get("action") == "update_config"
        for doc in fake_db["audit_logs"].docs
    )

    with pytest.raises(ValueError):
        await repository.update_global({"unknown": True})
    with pytest.raises(ValueError):
        await repository.update_global({"enabled": 1})
    with pytest.raises(ValueError):
        await repository.update_global({"forecast_days": 2})
    with pytest.raises(ValueError):
        await repository.update_global({"features": {"current": "false"}})


@pytest.mark.asyncio
async def test_global_default_location_is_verified_distinct_from_fallback_and_partial(app_container):
    async def resolve_location(location_id: str) -> WeatherLocation:
        assert location_id == "opaque-server-verified-id"
        return _verified_location()

    repository = WeatherConfigRepository(
        config_service=app_container.config_service,
        location_resolver=resolve_location,
    )
    before = await app_container.config_service.get_config()

    changed = await repository.update_global({"default_location": "opaque-server-verified-id"})

    assert changed["default_location"] == {
        "name": "Hanoi",
        "admin": "Hanoi",
        "country": "Vietnam",
        "latitude": 21.0285,
        "longitude": 105.8542,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    assert changed["fallback_city"] == "ho_chi_minh"
    assert changed["fallback_location"]["latitude"] is None
    assert "opaque-server-verified-id" not in repr(changed["default_location"])
    config = await app_container.config_service.get_config()
    assert config["ask"] == before["ask"]
    assert config["session"] == before["session"]

    cleared = await repository.update_global({"default_location": None})
    assert cleared["default_location"] is None

    with pytest.raises(ValueError):
        await repository.update_global({"default_location": {"latitude": 21.0, "longitude": 105.0}})


@pytest.mark.asyncio
async def test_global_concurrent_partial_updates_preserve_weather_siblings_and_unrelated_config(
    app_container, fake_db,
):
    await app_container.sync_coordinator.attach_db(fake_db)
    repository = WeatherConfigRepository(fake_db, app_container.config_service)
    before = await app_container.config_service.get_config()

    await asyncio.gather(
        repository.update_global({"features": {"current": False}}),
        repository.update_global({"language": "vi"}),
        repository.update_global({"unit": "fahrenheit"}),
    )

    weather = await repository.get_global()
    config = await app_container.config_service.get_config()
    assert weather["features"]["current"] is False
    assert weather["features"]["forecast"] is True
    assert weather["language"] == "vi"
    assert weather["unit"] == "fahrenheit"
    assert config["ask"] == before["ask"]
    assert config["session"] == before["session"]


@pytest.mark.asyncio
async def test_global_fallback_city_is_allowlisted_and_switching_city_never_reuses_coordinates(
    app_container,
):
    repository = WeatherConfigRepository(config_service=app_container.config_service)

    hanoi = await repository.update_global({"fallback_city": "Hanoi"})
    assert hanoi["fallback_city"] == "hanoi"
    assert hanoi["fallback_location"]["name"] == "Hanoi"
    assert hanoi["fallback_location"]["timezone"] == "Asia/Ho_Chi_Minh"
    assert hanoi["fallback_location"]["latitude"] is None
    assert hanoi["fallback_location"]["longitude"] is None

    with pytest.raises(ValueError):
        await repository.update_global({"fallback_city": "Da Nang"})


@pytest.mark.asyncio
async def test_guild_weather_settings_are_normalized_persisted_and_isolated(fake_db):
    async def resolve_location(location_id: str) -> WeatherLocation:
        assert location_id == "opaque-server-verified-id"
        return _verified_location()

    repository = WeatherConfigRepository(
        fake_db,
        location_resolver=resolve_location,
        cache_ttl_seconds=0,
    )
    first = await repository.update_guild(
        "123456789012345678",
        {"location": "opaque-server-verified-id", "language": "vi", "forecast_days": 5},
    )
    second = await repository.update_guild("223456789012345678", {"unit": "fahrenheit"})

    assert first["location"] == {
        "name": "Hanoi",
        "admin": "Hanoi",
        "country": "Vietnam",
        "latitude": 21.0285,
        "longitude": 105.8542,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    assert "opaque-server-verified-id" not in repr(first["location"])
    assert second == {"location": None, "language": None, "unit": "fahrenheit", "forecast_days": None}

    reloaded = WeatherConfigRepository(fake_db, location_resolver=resolve_location, cache_ttl_seconds=0)
    assert await reloaded.get_guild(123456789012345678) == first
    assert await reloaded.get_guild("223456789012345678") == second
    assert await reloaded.get_guild("323456789012345678") == {
        "location": None, "language": None, "unit": None, "forecast_days": None,
    }
    docs = fake_db[GUILD_WEATHER_COLLECTION].docs
    assert len(docs) == 2
    assert {doc["_id"] for doc in docs} == {"123456789012345678", "223456789012345678"}
    assert all(not ({"token", "secret", "api_key"} & set(doc)) for doc in docs)


@pytest.mark.asyncio
async def test_guild_updates_merge_concurrently_reset_and_reject_invalid_scope_or_location(fake_db):
    repository = WeatherConfigRepository(fake_db, cache_ttl_seconds=0)
    await asyncio.gather(
        repository.update_guild("123456789", {"language": "en"}),
        repository.update_guild("123456789", {"unit": "fahrenheit"}),
        repository.update_guild("123456789", {"forecast_days": 3}),
    )
    assert await repository.get_guild("123456789") == {
        "location": None, "language": "en", "unit": "fahrenheit", "forecast_days": 3,
    }

    with pytest.raises(ValueError):
        await repository.update_guild("123456789", {"guild_id": "987654321", "unit": "celsius"})
    with pytest.raises(ValueError):
        await repository.update_guild("not-a-decimal-id", {"unit": "celsius"})
    with pytest.raises(ValueError):
        await repository.update_guild("123456789", {"location": "unverified-location-id"})
    with pytest.raises(ValueError):
        await repository.update_guild("123456789", {"forecast_days": 2})

    reset = await repository.reset_guild("123456789")
    assert reset == {"location": None, "language": None, "unit": None, "forecast_days": None}
    assert await fake_db[GUILD_WEATHER_COLLECTION].find_one({"_id": "123456789"}) is None


@pytest.mark.asyncio
async def test_guild_location_requires_verified_bounded_payload_and_rejects_forged_values(fake_db):
    async def reject(_: str) -> WeatherLocation:
        raise LookupError("expired/unverified")

    repository = WeatherConfigRepository(fake_db, location_resolver=reject)
    with pytest.raises(ValueError):
        await repository.update_guild("123456789", {"location": "expired-id"})

    async def forged(_: str) -> WeatherLocation:
        return WeatherLocation(
            location_id="id",
            name="x" * 101,
            admin=None,
            country="Vietnam",
            latitude=10.0,
            longitude=106.0,
            timezone="Asia/Ho_Chi_Minh",
        )

    repository = WeatherConfigRepository(fake_db, location_resolver=forged)
    with pytest.raises(ValueError):
        await repository.update_guild("123456789", {"location": "opaque-id"})


@pytest.mark.asyncio
async def test_disabled_storage_uses_only_bounded_process_local_guild_cache(app_container):
    repository = WeatherConfigRepository(
        config_service=app_container.config_service,
        cache_max_entries=2,
        cache_ttl_seconds=60,
    )

    updated = await repository.update_guild("100", {"language": "vi"})
    assert updated["language"] == "vi"
    assert (await repository.get_guild("100"))["language"] == "vi"
    await repository.update_guild("200", {"unit": "fahrenheit"})
    await repository.update_guild("300", {"forecast_days": 7})
    assert len(repository._guild_cache) == 2
    assert await repository.get_guild("300") == {
        "location": None, "language": None, "unit": None, "forecast_days": 7,
    }

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord import app_commands

from app.features.weather.commands import (
    LocationSelectionView,
    MAX_EMBED_TEXT_CHARS,
    _build_current_embed,
    _build_forecast_embed,
    register_weather_commands,
)
from app.features.weather.schemas import (
    AirQuality,
    GeocodingCandidate,
    TemperatureUnit,
    WeatherCurrent,
    WeatherDay,
    WeatherForecast,
    WeatherLocation,
)


class _Response:
    def __init__(self) -> None:
        self.done = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def is_done(self) -> bool:
        return self.done

    async def defer(self, **kwargs: Any) -> None:
        self.calls.append(("defer", kwargs))
        self.done = True

    async def send_message(self, content: str, **kwargs: Any) -> None:
        self.calls.append((content, kwargs))
        self.done = True


class _Followup:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def send(self, content: str | None = None, **kwargs: Any) -> None:
        self.calls.append({"content": content, **kwargs})


class _Service:
    def __init__(self, candidates: tuple[GeocodingCandidate, ...] = ()) -> None:
        self.candidates = candidates
        self.searches: list[str] = []
        self.registered: list[GeocodingCandidate] = []
        self.current_calls: list[tuple[WeatherLocation, Any]] = []
        self.forecast_calls: list[tuple[WeatherLocation, Any, Any]] = []
        self.air_calls: list[WeatherLocation] = []
        self._locations: dict[str, WeatherLocation] = {}
        self.current_result = WeatherCurrent(
            location_id="",
            timezone="Asia/Ho_Chi_Minh",
            unit=TemperatureUnit.CELSIUS,
            time=datetime(2026, 12, 19, 19, 30, tzinfo=timezone.utc),
            temperature=29.5,
            apparent_temperature=33.0,
            humidity=70,
            wind_speed=8.0,
            weather_code=3,
            weather_description="Nhiều mây",
            weather_emoji="☁️",
            uv_index=None,
            precipitation=0,
            pressure=1008.0,
            sunrise=None,
            sunset=None,
            retrieved_at=datetime(2026, 12, 19, tzinfo=timezone.utc),
        )
        self.forecast_result = WeatherForecast(
            location_id="",
            timezone="Asia/Ho_Chi_Minh",
            unit=TemperatureUnit.CELSIUS,
            days=(
                WeatherDay(
                    date=date(2026, 12, 19),
                    temperature_min=22.0,
                    temperature_max=30.0,
                    precipitation_sum=2.0,
                    uv_index_max=6.5,
                    weather_code=3,
                    weather_description="Nhiều mây",
                    weather_emoji="☁️",
                    sunrise=None,
                    sunset=None,
                    precipitation_probability_max=40,
                ),
            ),
            retrieved_at=datetime(2026, 12, 19, tzinfo=timezone.utc),
        )

    async def search_location(self, query: str):
        self.searches.append(query)
        return SimpleNamespace(query=query, candidates=self.candidates)

    async def register_location(self, candidate: GeocodingCandidate) -> WeatherLocation:
        self.registered.append(candidate)
        location = WeatherLocation(
            location_id=f"verified-{len(self.registered)}",
            name=candidate.name,
            admin=candidate.admin,
            country=candidate.country,
            latitude=candidate.latitude,
            longitude=candidate.longitude,
            timezone=candidate.timezone or "Asia/Ho_Chi_Minh",
        )
        self._locations[location.location_id] = location
        return location

    async def resolve_location_id(self, location_id: str) -> WeatherLocation:
        return self._locations[location_id]

    async def current(self, location: WeatherLocation, *, unit: Any):
        self.current_calls.append((location, unit))
        return self.current_result

    async def forecast(self, location: WeatherLocation, *, days: Any, unit: Any):
        self.forecast_calls.append((location, days, unit))
        return self.forecast_result

    async def air_quality(self, location: WeatherLocation):
        self.air_calls.append(location)
        return AirQuality(
            location_id=location.location_id,
            timezone=location.timezone,
            time=None,
            us_aqi=35,
            pm2_5=6.0,
            pm10=None,
            ozone=13.0,
            retrieved_at=datetime(2026, 12, 19, tzinfo=timezone.utc),
        )


class _Repository:
    def __init__(self, guild: dict[str, Any] | None = None, global_config: dict[str, Any] | None = None) -> None:
        self.guild = guild or {"location": None, "language": None, "unit": None, "forecast_days": None}
        self.global_config = global_config or {
            "fallback_city": "ho_chi_minh",
            "fallback_location": {
                "name": "Ho Chi Minh City",
                "admin": "Ho Chi Minh",
                "country": "Vietnam",
                "latitude": None,
                "longitude": None,
                "timezone": "Asia/Ho_Chi_Minh",
            },
            "language": "vi",
            "unit": "celsius",
            "forecast_days": 7,
        }
        self.guild_reads: list[str] = []
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.resets: list[str] = []

    async def get_guild(self, guild_id: str):
        self.guild_reads.append(guild_id)
        return self.guild

    async def get_global(self):
        return self.global_config

    async def update_guild(self, guild_id: str, patch: dict[str, Any]):
        self.writes.append((guild_id, patch))
        self.guild = {**self.guild, **patch}
        return self.guild

    async def reset_guild(self, guild_id: str):
        self.resets.append(guild_id)
        self.guild = {"location": None, "language": None, "unit": None, "forecast_days": None}
        return self.guild


def _interaction(
    *,
    user_id: int = 100,
    guild_id: int | None = 10,
    administrator: bool = False,
    locale: str = "vi",
) -> Any:
    original_calls = []

    async def edit_original_response(**kwargs):
        original_calls.append(("edit", kwargs))

    async def delete_original_response():
        original_calls.append(("delete", {}))

    return SimpleNamespace(
        user=SimpleNamespace(
            id=user_id,
            guild_permissions=SimpleNamespace(administrator=administrator),
            name="tester",
        ),
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        locale=locale,
        user_locale=locale,
        extras={},
        response=_Response(),
        followup=_Followup(),
        original_calls=original_calls,
        edit_original_response=edit_original_response,
        delete_original_response=delete_original_response,
        data={},
        message=None,
    )


def _commands(service: _Service, repository: _Repository, *, maintenance_gate: Any = None):
    client = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(client)
    register_weather_commands(
        tree,
        weather_service=service,
        weather_config_repo=repository,
        maintenance_gate=maintenance_gate,
    )
    return tree, tree.get_command("weather"), tree.get_command("weatherconfig")


def _candidate(
    name: str = "Ho Chi Minh City",
    admin: str = "Ho Chi Minh",
    country: str = "Vietnam",
    latitude: float = 10.82,
    longitude: float = 106.63,
) -> GeocodingCandidate:
    return GeocodingCandidate(
        name=name,
        admin=admin,
        country=country,
        latitude=latitude,
        longitude=longitude,
        timezone="Asia/Ho_Chi_Minh",
        country_code="VN",
    )


@pytest.mark.asyncio
async def test_register_weather_commands_and_weather_defers_then_uses_verified_explicit_location():
    candidate = _candidate(admin="Ho Chi Minh City (HCMC)")
    service = _Service((candidate,))
    repository = _Repository()

    class _Gate:
        async def check_interaction(self, interaction: Any) -> bool:
            assert not interaction.response.is_done()
            return True

    tree, weather, group = _commands(service, repository, maintenance_gate=_Gate())
    assert weather is not None
    assert group is not None
    assert {command.name for command in tree.get_commands()} == {"weather", "weatherconfig"}
    assert {command.name for command in group.commands} == {"set_location", "set_language", "view", "reset"}

    interaction = _interaction()
    await weather.callback(interaction, location="Ho Chi Minh", view="current", unit="fahrenheit")

    assert interaction.response.calls[0] == ("defer", {"thinking": True, "ephemeral": False})
    assert service.searches == ["Ho Chi Minh"]
    assert service.registered == [candidate]
    assert service.current_calls[0][0] is service.air_calls[0]
    assert service.current_calls[0][1] == "fahrenheit"
    assert not interaction.followup.calls
    [(action, result)] = interaction.original_calls
    assert action == "edit"
    embed = result["embed"]
    assert "Thời tiết hiện tại" in embed.title
    assert embed.title.endswith("Ho Chi Minh City, Vietnam")
    assert all(not field.inline for field in embed.fields)
    assert "🌡️ Nhiệt độ:" in embed.fields[0].value
    assert "\n💧 Độ ẩm:" in embed.fields[0].value
    assert "US AQI:" in embed.fields[1].value and "\nPM2.5:" in embed.fields[1].value
    mentions = result["allowed_mentions"]
    assert mentions.everyone is False and mentions.users is False and mentions.roles is False


@pytest.mark.asyncio
async def test_weather_location_priority_is_guild_then_global_default_then_canonical_fallback():
    hanoi = _candidate("Hanoi", "Hanoi", "Vietnam", 21.0285, 105.8542)
    service = _Service((hanoi,))
    repository = _Repository(
        guild={
            "location": {
                "name": "Hanoi",
                "admin": "Hanoi",
                "country": "Vietnam",
                "latitude": 21.0285,
                "longitude": 105.8542,
                "timezone": "Asia/Ho_Chi_Minh",
            },
            "language": None,
            "unit": None,
            "forecast_days": None,
        },
        global_config={
            "enabled": False,
            "fallback_city": "ho_chi_minh",
            "fallback_location": {"name": "Ho Chi Minh City"},
            "default_location": {
                "name": "Ho Chi Minh City",
                "admin": "Ho Chi Minh",
                "country": "Vietnam",
                "latitude": 10.82,
                "longitude": 106.63,
                "timezone": "Asia/Ho_Chi_Minh",
            },
            "language": "vi",
            "unit": "celsius",
            "forecast_days": 7,
        },
    )
    _tree, weather, _group = _commands(service, repository)
    guild_interaction = _interaction()
    await weather.callback(guild_interaction, location=None, view="current", unit=None)
    assert service.searches == ["Hanoi, Hanoi, Vietnam"]
    assert len(service.current_calls) == 1

    service = _Service((hanoi,))
    repository = _Repository(
        global_config={
            "enabled": False,
            "fallback_city": "ho_chi_minh",
            "fallback_location": {"name": "Ho Chi Minh City"},
            "default_location": {
                "name": "Hanoi",
                "admin": "Hanoi",
                "country": "Vietnam",
                "latitude": 21.0285,
                "longitude": 105.8542,
                "timezone": "Asia/Ho_Chi_Minh",
            },
            "language": "vi",
            "unit": "celsius",
            "forecast_days": 7,
        },
    )
    _tree, weather, _group = _commands(service, repository)
    no_override_interaction = _interaction()
    await weather.callback(no_override_interaction, location=None, view="current", unit=None)
    assert service.searches == ["Hanoi, Hanoi, Vietnam"]
    assert len(service.current_calls) == 1

    hcmc = _candidate()
    service = _Service((hcmc,))
    repository = _Repository()
    _tree, weather, _group = _commands(service, repository)
    dm_interaction = _interaction(guild_id=None)
    await weather.callback(dm_interaction, location=None, view="forecast", unit=None)
    assert service.searches == ["Ho Chi Minh City"]
    assert len(service.forecast_calls) == 1
    assert dm_interaction.response.calls[0][1]["ephemeral"] is False
    assert "Dự báo" in dm_interaction.original_calls[0][1]["embed"].title


@pytest.mark.asyncio
async def test_ambiguous_weather_candidate_selection_is_ephemeral_and_uses_selected_verified_result():
    candidates = (
        _candidate("Springfield", "Illinois", "United States", 39.78, -89.64),
        _candidate("Springfield", "Missouri", "United States", 37.21, -93.29),
    )
    service = _Service(candidates)
    repository = _Repository()
    _tree, weather, _group = _commands(service, repository)
    interaction = _interaction()
    await weather.callback(interaction, location="Springfield", view="current", unit=None)

    prompt = interaction.followup.calls[0]
    selection = prompt["view"]
    assert isinstance(selection, LocationSelectionView)
    assert prompt["ephemeral"] is True
    assert [action for action, _ in interaction.original_calls] == ["edit", "delete"]
    assert [option.value for option in selection.children[0].options] == ["0", "1"]
    assert service.current_calls == []

    selected_interaction = _interaction()
    selected_interaction.data = {"values": ["1"]}
    await selection._select_candidate(selected_interaction)
    assert selected_interaction.response.calls[0] == ("defer", {"thinking": False, "ephemeral": False})
    assert service.registered == [candidates[1]]
    assert len(service.current_calls) == 1
    assert service.current_calls[0][0].longitude == -93.29
    assert selected_interaction.followup.calls[0]["ephemeral"] is False


@pytest.mark.asyncio
async def test_weather_both_posts_forecast_publicly_but_keeps_errors_private():
    service = _Service((_candidate(),))
    _tree, weather, _group = _commands(service, _Repository())
    interaction = _interaction()
    await weather.callback(interaction, location="Ho Chi Minh City", view="both", unit=None)
    assert "Thời tiết hiện tại" in interaction.original_calls[0][1]["embed"].title
    [forecast] = interaction.followup.calls
    assert forecast["ephemeral"] is False
    [day] = forecast["embed"].fields
    assert "☁️ 19/12" in day.name and not day.inline
    assert "Thấp / cao" in day.value and "\n🌧️ Khả năng mưa: 40% · Lượng mưa: 2.0 mm" in day.value

    async def fail_forecast(*args, **kwargs):
        raise RuntimeError("provider-internal-detail")

    service.forecast = fail_forecast
    partial = _interaction()
    await weather.callback(partial, location="Ho Chi Minh City", view="both", unit=None)
    assert "embed" in partial.original_calls[0][1]
    [error] = partial.followup.calls
    assert error["ephemeral"] is True and "provider-internal-detail" not in error["content"]

    failed = _interaction()
    await weather.callback(failed, location="Ho Chi Minh City", view="forecast", unit=None)
    assert [action for action, _ in failed.original_calls] == ["edit", "delete"]
    assert failed.followup.calls[0]["ephemeral"] is True


@pytest.mark.asyncio
async def test_ambiguous_weatherconfig_location_persists_the_selected_candidate_only():
    candidates = (
        _candidate("Springfield", "Illinois", "United States", 39.78, -89.64),
        _candidate("Springfield", "Missouri", "United States", 37.21, -93.29),
    )
    service = _Service(candidates)
    repository = _Repository()
    _tree, _weather, group = _commands(service, repository)
    set_location = group.get_command("set_location")
    interaction = _interaction(administrator=True)
    await set_location.callback(interaction, location="Springfield")

    selection = interaction.followup.calls[0]["view"]
    selected_interaction = _interaction(administrator=True)
    selected_interaction.data = {"values": ["0"]}
    await selection._select_candidate(selected_interaction)

    assert service.registered == [candidates[0]]
    assert repository.writes == [("10", {"location": "verified-1"})]
    assert any("Illinois" in call["content"] for call in selected_interaction.followup.calls)


@pytest.mark.asyncio
async def test_weatherconfig_permissions_persistence_reset_and_dm_safety():
    candidate = _candidate("Hanoi", "Hanoi", "Vietnam", 21.0285, 105.8542)
    service = _Service((candidate,))
    repository = _Repository()
    _tree, _weather, group = _commands(service, repository)
    set_location = group.get_command("set_location")
    set_language = group.get_command("set_language")
    view_config = group.get_command("view")
    reset = group.get_command("reset")

    ordinary = _interaction(administrator=False)
    await set_location.callback(ordinary, location="Hanoi")
    assert repository.writes == []
    assert ordinary.response.calls and ordinary.response.calls[0][0] != "defer"

    ordinary_language = _interaction(administrator=False)
    await set_language.callback(ordinary_language, language="en")
    ordinary_reset = _interaction(administrator=False)
    await reset.callback(ordinary_reset)
    assert repository.writes == []
    assert repository.resets == []

    view_interaction = _interaction(administrator=False)
    await view_config.callback(view_interaction)
    assert view_interaction.response.calls[0][0] == "defer"
    assert "Cấu hình thời tiết" in view_interaction.followup.calls[0]["embed"].title

    admin = _interaction(administrator=True)
    await set_location.callback(admin, location="Hanoi")
    assert admin.response.calls[0][0] == "defer"
    assert repository.writes == [("10", {"location": "verified-1"})]

    admin_language = _interaction(administrator=True)
    await set_language.callback(admin_language, language="en")
    assert repository.writes[-1] == ("10", {"language": "en"})

    admin_reset = _interaction(administrator=True)
    await reset.callback(admin_reset)
    assert repository.resets == ["10"]

    dm = _interaction(guild_id=None, administrator=True)
    before = len(repository.writes)
    await set_language.callback(dm, language="vi")
    assert repository.writes and len(repository.writes) == before
    assert "máy chủ" in dm.response.calls[0][0]


@pytest.mark.asyncio
async def test_weatherconfig_view_prefers_global_default_location_over_fallback():
    service = _Service()
    repository = _Repository(
        global_config={
            "fallback_city": "ho_chi_minh",
            "fallback_location": {
                "name": "Ho Chi Minh City",
                "admin": "Ho Chi Minh",
                "country": "Vietnam",
            },
            "default_location": {
                "name": "Osaka",
                "admin": "Osaka Prefecture",
                "country": "Japan",
            },
            "language": "vi",
            "unit": "celsius",
            "forecast_days": 5,
        }
    )
    _tree, _weather, group = _commands(service, repository)
    view_config = group.get_command("view")
    interaction = _interaction()

    await view_config.callback(interaction)

    location = interaction.followup.calls[0]["embed"].fields[0].value
    assert "Osaka" in location
    assert "Japan" in location
    assert "Ho Chi Minh City" not in location


@pytest.mark.asyncio
async def test_weather_no_results_is_friendly_and_standalone_ignores_ask_weather_switches():
    candidate = _candidate()
    service = _Service((candidate,))
    repository = _Repository()
    repository.global_config["enabled"] = False
    repository.global_config["features"] = {"current": False, "forecast": False, "air_quality": False}
    _tree, weather, _group = _commands(service, repository)
    interaction = _interaction()
    await weather.callback(interaction, location="HCMC", view="current", unit=None)
    assert service.current_calls
    assert service.air_calls

    no_match_service = _Service(())
    _tree, weather, _group = _commands(no_match_service, repository)
    missing = _interaction()
    await weather.callback(missing, location="Nowhere", view="both", unit=None)
    assert no_match_service.current_calls == []
    assert "Không tìm thấy" in missing.followup.calls[0]["content"]


def test_weather_embed_construction_omits_missing_values_and_caps_forecast_fields():
    location = WeatherLocation("id", "Hanoi", "Hanoi", "Vietnam", 21.0, 105.0, "Asia/Ho_Chi_Minh")
    current = WeatherCurrent(
        location_id="id",
        timezone="Asia/Ho_Chi_Minh",
        unit=TemperatureUnit.CELSIUS,
        time=None,
        temperature=None,
        apparent_temperature=None,
        humidity=None,
        wind_speed=None,
        weather_code=None,
        weather_description=None,
        weather_emoji=None,
        uv_index=None,
        precipitation=None,
        pressure=None,
        sunrise=None,
        sunset=None,
        retrieved_at=datetime.now(timezone.utc),
    )
    embed = _build_current_embed(location, current, None, "vi")
    assert embed.fields == []

    days = tuple(
        WeatherDay(
            date=date(2026, 12, 19),
            temperature_min=None,
            temperature_max=None,
            precipitation_sum=None,
            uv_index_max=None,
            weather_code=None,
            weather_description=None,
            weather_emoji=None,
            sunrise=None,
            sunset=None,
        )
        for _ in range(9)
    )
    forecast = WeatherForecast("id", "Asia/Ho_Chi_Minh", TemperatureUnit.CELSIUS, days, datetime.now(timezone.utc))
    forecast_embed = _build_forecast_embed(location, forecast, "en")
    assert len(forecast_embed.fields) == 7


def test_weather_embed_builders_bound_oversized_location_and_provider_text():
    location = WeatherLocation(
        "id",
        "L" * 10000,
        "A" * 10000,
        "C" * 10000,
        0,
        0,
        "UTC",
    )
    current = WeatherCurrent(
        location_id="id",
        timezone="UTC",
        unit=TemperatureUnit.CELSIUS,
        time=None,
        temperature=20,
        apparent_temperature=None,
        humidity=None,
        wind_speed=None,
        weather_code=None,
        weather_description="Untrusted weather description " * 1000,
        weather_emoji="@everyone " + "🌧️" * 5000,
        uv_index=None,
        precipitation=None,
        pressure=None,
        sunrise=None,
        sunset=None,
        retrieved_at=datetime.now(timezone.utc),
    )
    current_embed = _build_current_embed(location, current, None, "en")

    days = tuple(
        WeatherDay(
            date=date(2026, 12, 19 + index),
            temperature_min=10,
            temperature_max=20,
            precipitation_sum=5,
            uv_index_max=4,
            weather_code=None,
            weather_description="Forecast text " * 1000,
            weather_emoji="@here 🌧️" * 500,
            sunrise=None,
            sunset=None,
            precipitation_probability_max=80,
        )
        for index in range(7)
    )
    forecast = WeatherForecast("id", "UTC", TemperatureUnit.CELSIUS, days, datetime.now(timezone.utc))
    forecast_embed = _build_forecast_embed(location, forecast, "en")

    for embed in (current_embed, forecast_embed):
        total = len(embed.title or "") + len(embed.description or "") + sum(
            len(field.name) + len(field.value) for field in embed.fields
        )
        assert total <= MAX_EMBED_TEXT_CHARS
        assert len(embed.title or "") <= 256
        assert len(embed.description or "") <= 1024
        assert all(len(field.name) <= 256 and len(field.value) <= 1024 for field in embed.fields)
    assert "@everyone" not in (current_embed.description or "")

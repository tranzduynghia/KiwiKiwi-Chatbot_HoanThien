"""Discord slash commands for standalone weather and guild weather defaults."""
from __future__ import annotations

import logging
import math
import unicodedata
from datetime import datetime
from typing import Any, Awaitable, Callable, Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands

from app.features.weather.errors import WeatherError
from app.features.weather.repository import WEATHER_LANGUAGES
from app.features.weather.schemas import (
    AirQuality,
    GeocodingCandidate,
    TemperatureUnit,
    WeatherCurrent,
    WeatherDay,
    WeatherForecast,
    WeatherLocation,
)
from app.features.weather.service import WeatherService

log = logging.getLogger("gemini-bot.weather.commands")
NO_MENTIONS = discord.AllowedMentions.none()
MAX_EMBED_FIELDS = 25
MAX_FORECAST_DAYS = 7
# Conservative internal aggregate text budget; not a claim about a verified platform limit.
MAX_EMBED_TEXT_CHARS = 5000
LOCATION_VIEW_TIMEOUT_SECONDS = 120.0
_ENGLISH_WEATHER_CODES = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snow fall",
    73: "Moderate snow fall",
    75: "Heavy snow fall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}

Locale = Literal["vi", "en"]
SelectedCandidateHandler = Callable[
    [discord.Interaction, GeocodingCandidate], Awaitable[str]
]


def _text(value: Any, *, limit: int = 180) -> str:
    """Escape provider-controlled display text and remove mention behavior."""
    cleaned = " ".join(str(value or "").split())
    cleaned = cleaned.replace("@", "@\u200b")
    cleaned = discord.utils.escape_markdown(cleaned, as_needed=True)
    return cleaned[:limit]


def _location_label(name: str, admin: str | None, country: str | None) -> str:
    parts = [_text(part, limit=80) for part in (name, admin, country) if part]
    return ", ".join(part for part in parts if part)[:240]


def _locale(interaction: discord.Interaction, guild_language: Any, global_language: Any) -> Locale:
    language = guild_language if guild_language is not None else global_language
    if language == "vi":
        return "vi"
    if language == "en":
        return "en"
    discord_locale = str(
        getattr(interaction, "locale", None)
        or getattr(interaction, "user_locale", None)
        or "en"
    ).casefold()
    return "vi" if discord_locale.startswith("vi") else "en"


def _unit(unit: Any) -> TemperatureUnit:
    try:
        return TemperatureUnit(unit)
    except (TypeError, ValueError):
        return TemperatureUnit.CELSIUS


def _number(value: float | None, suffix: str = "", *, digits: int = 1) -> str | None:
    if value is None or not math.isfinite(float(value)):
        return None
    return f"{value:.{digits}f}{suffix}"


def _cap_embed_text(embed: discord.Embed) -> discord.Embed:
    """Bound every text component and keep the embed's aggregate text conservative."""
    title = _text(embed.title or "", limit=256)
    description = _text(embed.description or "", limit=1024)
    remaining = max(0, MAX_EMBED_TEXT_CHARS - len(title) - len(description))
    fields: list[tuple[str, str, bool]] = []
    for field in embed.fields:
        if remaining < 2:
            break
        name = _text(field.name, limit=min(256, remaining - 1)) or "—"
        if len(name) >= remaining:
            name = name[: remaining - 1]
        remaining -= len(name)
        if remaining < 1:
            break
        value = _text(field.value, limit=min(1024, remaining)) or "—"
        value = value[:remaining]
        fields.append((name, value, field.inline))
        remaining -= len(value)

    embed.title = title or None
    embed.description = description or None
    for index in range(len(embed.fields) - 1, -1, -1):
        embed.remove_field(index)
    for name, value, inline in fields:
        embed.add_field(name=name, value=value, inline=inline)
    return embed


def _local_time(value: datetime | None, timezone_name: str | None = None) -> str | None:
    if value is None or value.tzinfo is None:
        return None
    # WeatherService returns destination-local, timezone-aware datetimes. Do not
    # convert through the host timezone or emit a guessed local clock value.
    if timezone_name:
        try:
            value = value.astimezone(ZoneInfo(timezone_name))
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            return None
    return value.strftime("%d/%m/%Y %H:%M %Z")


def _aqi_label(value: float | None, locale: Locale) -> str | None:
    if value is None:
        return None
    if value <= 50:
        category = "Tốt" if locale == "vi" else "Good"
    elif value <= 100:
        category = "Trung bình" if locale == "vi" else "Moderate"
    elif value <= 150:
        category = "Không tốt cho nhóm nhạy cảm" if locale == "vi" else "Unhealthy for sensitive groups"
    elif value <= 200:
        category = "Không tốt" if locale == "vi" else "Unhealthy"
    elif value <= 300:
        category = "Rất không tốt" if locale == "vi" else "Very unhealthy"
    else:
        category = "Nguy hại" if locale == "vi" else "Hazardous"
    return f"{value:.0f} · {category}"


def _condition(code: int | None, description: str | None, locale: Locale) -> str | None:
    if locale == "en" and code in _ENGLISH_WEATHER_CODES:
        return _ENGLISH_WEATHER_CODES[code]
    return description


def _build_current_embed(
    location: WeatherLocation,
    current: WeatherCurrent,
    air: AirQuality | None,
    locale: Locale,
) -> discord.Embed:
    unit_label = "°C" if current.unit == TemperatureUnit.CELSIUS else "°F"
    location_name = _location_label(location.name, location.admin, location.country)
    title = "Thời tiết hiện tại" if locale == "vi" else "Current weather"
    embed = discord.Embed(
        title=f"{title} · {location_name}"[:256],
        color=0x4F83CC,
    )
    condition_description = _condition(current.weather_code, current.weather_description, locale)
    if condition_description:
        condition = _text(condition_description, limit=300)
        embed.description = f"{current.weather_emoji or ''} {condition}".strip()[:1024]

    labels = {
        "vi": {
            "time": "Thời gian tại địa phương",
            "temperature": "Nhiệt độ",
            "feels": "Cảm giác như",
            "humidity": "Độ ẩm",
            "wind": "Gió",
            "uv": "Chỉ số UV",
            "aqi": "US AQI",
            "sunrise": "Bình minh",
            "sunset": "Hoàng hôn",
            "precip": "Lượng mưa",
            "pressure": "Áp suất",
            "pm25": "PM2.5",
            "pm10": "PM10",
            "ozone": "Ozone",
        },
        "en": {
            "time": "Destination local time",
            "temperature": "Temperature",
            "feels": "Feels like",
            "humidity": "Humidity",
            "wind": "Wind",
            "uv": "UV index",
            "aqi": "US AQI",
            "sunrise": "Sunrise",
            "sunset": "Sunset",
            "precip": "Precipitation",
            "pressure": "Pressure",
            "pm25": "PM2.5",
            "pm10": "PM10",
            "ozone": "Ozone",
        },
    }[locale]
    values: list[tuple[str, str | None]] = [
        (labels["time"], _local_time(current.time, current.timezone)),
        (labels["temperature"], _number(current.temperature, unit_label)),
        (labels["feels"], _number(current.apparent_temperature, unit_label)),
        (labels["humidity"], _number(current.humidity, "%", digits=0)),
        (labels["wind"], _number(current.wind_speed, " km/h")),
        (labels["uv"], _number(current.uv_index)),
        (labels["aqi"], _aqi_label(air.us_aqi, locale) if air else None),
        (labels["sunrise"], _local_time(current.sunrise, current.timezone)),
        (labels["sunset"], _local_time(current.sunset, current.timezone)),
        (labels["precip"], _number(current.precipitation, " mm")),
        (labels["pressure"], _number(current.pressure, " hPa")),
        (labels["pm25"], _number(air.pm2_5, " µg/m³") if air else None),
        (labels["pm10"], _number(air.pm10, " µg/m³") if air else None),
        (labels["ozone"], _number(air.ozone, " µg/m³") if air else None),
    ]
    for name, value in values:
        if value is not None and len(embed.fields) < MAX_EMBED_FIELDS:
            embed.add_field(name=name[:256], value=_text(value, limit=1024), inline=True)
    return _cap_embed_text(embed)


def _build_forecast_embed(
    location: WeatherLocation,
    forecast: WeatherForecast,
    locale: Locale,
) -> discord.Embed:
    title = "Dự báo thời tiết" if locale == "vi" else "Weather forecast"
    unit_label = "°C" if forecast.unit == TemperatureUnit.CELSIUS else "°F"
    location_name = _location_label(location.name, location.admin, location.country)
    embed = discord.Embed(title=f"{title} · {location_name}"[:256], color=0x3B9C8F)
    labels = {
        "vi": ("Nhiệt độ thấp / cao", "Khả năng mưa cao nhất", "UV cao nhất"),
        "en": ("Low / high", "Maximum precipitation probability", "Max UV"),
    }[locale]
    days = tuple(forecast.days[:MAX_FORECAST_DAYS])
    for day in days:
        day_title = day.date.strftime("%d/%m/%Y" if locale == "vi" else "%a %d %b")
        lines: list[str] = []
        condition_description = _condition(day.weather_code, day.weather_description, locale)
        if condition_description:
            lines.append(f"{day.weather_emoji or ''} {_text(condition_description, limit=120)}".strip())
        low = _number(day.temperature_min, unit_label)
        high = _number(day.temperature_max, unit_label)
        if low is not None or high is not None:
            lines.append(f"{labels[0]}: {low or '—'} / {high or '—'}")
        probability = _number(day.precipitation_probability_max, "%", digits=0)
        if probability is not None:
            lines.append(f"{labels[1]}: {probability}")
        uv = _number(day.uv_index_max)
        if uv is not None:
            lines.append(f"{labels[2]}: {uv}")
        # The DTO also supplies precipitation amount, which is distinct from
        # probability; show it separately and never label it as a chance.
        precip = _number(day.precipitation_sum, " mm")
        if precip is not None:
            lines.append(("Lượng mưa" if locale == "vi" else "Precipitation amount") + f": {precip}")
        value = "\n".join(lines) if lines else ("Không có dữ liệu chi tiết." if locale == "vi" else "No detailed data available.")
        if len(embed.fields) < MAX_EMBED_FIELDS:
            embed.add_field(name=day_title[:256], value=value[:1024], inline=False)
    if not days:
        embed.description = "Chưa có dữ liệu dự báo." if locale == "vi" else "Forecast data is unavailable."
    return _cap_embed_text(embed)


def _candidate_description(candidate: GeocodingCandidate) -> str:
    return _location_label(candidate.admin, candidate.country, None)[:100] or " "


class LocationSelectionView(discord.ui.View):
    """Ephemeral, owner-bound selector holding only geocoder-returned candidates."""

    def __init__(
        self,
        *,
        candidates: tuple[GeocodingCandidate, ...],
        expected_user_id: int,
        handler: SelectedCandidateHandler,
        locale: Locale,
        lifecycle_controller: Any = None,
        maintenance_gate: Any = None,
        tos_gate: Any = None,
    ) -> None:
        super().__init__(timeout=LOCATION_VIEW_TIMEOUT_SECONDS)
        self._candidates = tuple(candidates[:25])
        self._expected_user_id = int(expected_user_id)
        self._handler = handler
        self._locale = locale
        self._maintenance_gate = maintenance_gate
        self._tos_gate = tos_gate
        options = [
            discord.SelectOption(
                label=_text(candidate.name, limit=100) or "Location",
                description=_candidate_description(candidate),
                value=str(index),
            )
            for index, candidate in enumerate(self._candidates)
        ]
        select = discord.ui.Select(
            placeholder="Chọn đúng địa điểm" if locale == "vi" else "Choose the exact location",
            min_values=1,
            max_values=1,
            options=options,
        )
        select.callback = self._select_candidate
        self.add_item(select)
        if lifecycle_controller is not None:
            lifecycle_controller.track_view(self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if int(getattr(getattr(interaction, "user", None), "id", 0)) != self._expected_user_id:
            await interaction.response.send_message(
                "Bảng chọn này thuộc về người dùng khác." if self._locale == "vi" else "This selector belongs to another user.",
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return False
        return True

    async def _pass_gates(self, interaction: discord.Interaction) -> bool:
        try:
            if getattr(interaction, "extras", {}).get("gates_passed"):
                return True
        except Exception:
            pass
        if self._maintenance_gate is not None:
            if not await self._maintenance_gate.check_interaction(interaction):
                return False
        if self._tos_gate is not None:
            if not await self._tos_gate.check_interaction(interaction):
                return False
        try:
            interaction.extras["gates_passed"] = True
        except Exception:
            pass
        return True

    async def _select_candidate(self, interaction: discord.Interaction) -> None:
        if not await self.interaction_check(interaction):
            return
        selected = getattr(self.children[0], "values", ())
        if not selected:
            selected = (getattr(interaction, "data", {}) or {}).get("values", ())
        try:
            candidate = self._candidates[int(selected[0])]
        except (IndexError, TypeError, ValueError):
            await interaction.response.send_message(
                "Không nhận diện được lựa chọn. Hãy chạy lệnh lại." if self._locale == "vi" else "That selection was invalid. Please run the command again.",
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            self.stop()
            return
        try:
            await interaction.response.defer(thinking=True, ephemeral=True)
        except Exception:
            log.debug("Không defer được tương tác chọn địa điểm.", exc_info=True)
            return
        if not await self._pass_gates(interaction):
            self.stop()
            return
        try:
            message = await self._handler(interaction, candidate)
            if message:
                await _safe_followup(interaction, message)
        except Exception:
            log.exception("Lỗi khi xử lý lựa chọn thời tiết đã xác minh.")
            await _safe_followup(
                interaction,
                "Không thể hoàn tất yêu cầu thời tiết lúc này." if self._locale == "vi" else "Weather could not be completed right now.",
            )
        finally:
            self.stop()
            message = getattr(interaction, "message", None)
            edit = getattr(message, "edit", None)
            if callable(edit):
                try:
                    await edit(
                        content="Đã xử lý lựa chọn." if self._locale == "vi" else "Selection processed.",
                        view=None,
                        allowed_mentions=NO_MENTIONS,
                    )
                except Exception:
                    pass

    async def on_timeout(self) -> None:
        self.stop()


def _is_vietnam_name(value: str | None) -> bool:
    return (value or "").strip().casefold() in {"vn", "vietnam", "viet nam"}


def _normalize_city_name(value: Any) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(plain.replace("_", " ").replace("-", " ").split())


def _is_canonical_city(candidate: GeocodingCandidate, city: str) -> bool:
    if candidate.country_code and candidate.country_code.upper() != "VN":
        return False
    if candidate.country and not _is_vietnam_name(candidate.country):
        return False
    if not candidate.country_code and not candidate.country:
        return False
    names = {
        _normalize_city_name(candidate.name),
        _normalize_city_name(candidate.admin),
    }
    if city == "hanoi":
        return bool(names & {"hanoi", "ha noi", "thanh pho ha noi"})
    return bool(names & {
        "ho chi minh city", "ho chi minh", "saigon", "sai gon", "thanh pho ho chi minh",
    })


def _stored_location_identity_matches(candidate: GeocodingCandidate, stored: dict[str, Any]) -> bool:
    if _normalize_city_name(candidate.name) != _normalize_city_name(stored.get("name")):
        return False
    for key, actual in (("admin", candidate.admin), ("country", candidate.country)):
        expected = stored.get(key)
        if expected and actual and _normalize_city_name(actual) != _normalize_city_name(expected):
            return False
    return True


def _stored_location_matches(candidate: GeocodingCandidate, stored: dict[str, Any]) -> bool:
    if not _stored_location_identity_matches(candidate, stored):
        return False
    try:
        return (
            math.isclose(candidate.latitude, float(stored["latitude"]), abs_tol=1e-6)
            and math.isclose(candidate.longitude, float(stored["longitude"]), abs_tol=1e-6)
            and _normalize_city_name(candidate.name) == _normalize_city_name(stored.get("name"))
        )
    except (KeyError, TypeError, ValueError):
        return False


async def _resolve_fallback_location(
    service: WeatherService,
    global_weather: dict[str, Any],
) -> WeatherLocation:
    city = global_weather.get("fallback_city")
    if city not in {"ho_chi_minh", "hanoi"}:
        raise WeatherError("Configured weather fallback is invalid.")
    stored = global_weather.get("fallback_location")
    query = "Hanoi" if city == "hanoi" else "Ho Chi Minh City"
    if isinstance(stored, dict) and stored.get("name"):
        query = str(stored["name"])
    results = await service.search_location(query)
    candidates = [candidate for candidate in results.candidates if _is_canonical_city(candidate, city)]
    if len(candidates) > 1 and isinstance(stored, dict) and stored.get("name"):
        exact_identity = [
            candidate
            for candidate in candidates
            if _stored_location_identity_matches(candidate, stored)
        ]
        if exact_identity:
            candidates = exact_identity
    if isinstance(stored, dict) and stored.get("latitude") is not None and stored.get("longitude") is not None:
        exact = [candidate for candidate in candidates if _stored_location_matches(candidate, stored)]
        candidates = exact
    if len(candidates) != 1:
        # A canonical city fallback is not user-entered input; never guess between
        # unrelated or duplicate candidates. Ask the caller for an explicit city.
        raise WeatherError("Configured canonical weather fallback could not be uniquely verified.")
    return await service.register_location(candidates[0])


async def _resolve_stored_location(service: WeatherService, stored: dict[str, Any]) -> WeatherLocation:
    query_parts = [str(stored.get(key) or "") for key in ("name", "admin", "country")]
    query = ", ".join(part for part in query_parts if part)[:100]
    if not query:
        raise WeatherError("Configured guild location is invalid.")
    results = await service.search_location(query)
    candidates = [candidate for candidate in results.candidates if _stored_location_matches(candidate, stored)]
    if len(candidates) != 1:
        raise WeatherError("Configured guild weather location could not be verified.")
    return await service.register_location(candidates[0])


async def _safe_followup(interaction: discord.Interaction, message: str) -> None:
    try:
        await interaction.followup.send(
            message[:2000],
            ephemeral=True,
            allowed_mentions=NO_MENTIONS,
        )
    except Exception:
        log.debug("Không gửi được followup thời tiết.", exc_info=True)


async def _followup_embeds(interaction: discord.Interaction, embeds: list[discord.Embed]) -> None:
    for embed in embeds:
        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
            allowed_mentions=NO_MENTIONS,
        )


async def _pass_command_gates(
    interaction: discord.Interaction,
    maintenance_gate: Any,
    tos_gate: Any,
) -> bool:
    try:
        if getattr(interaction, "extras", {}).get("gates_passed"):
            return True
    except Exception:
        pass
    if maintenance_gate is not None and not await maintenance_gate.check_interaction(interaction):
        return False
    if tos_gate is not None and not await tos_gate.check_interaction(interaction):
        return False
    try:
        interaction.extras["gates_passed"] = True
    except Exception:
        pass
    return True


async def _defer(interaction: discord.Interaction) -> bool:
    try:
        await interaction.response.defer(thinking=True, ephemeral=True)
        return True
    except Exception:
        log.debug("Không defer được interaction thời tiết.", exc_info=True)
        return False


def _guild_id(interaction: discord.Interaction) -> str | None:
    guild = getattr(interaction, "guild", None)
    guild_id = getattr(guild, "id", None) if guild is not None else None
    return str(guild_id) if guild_id is not None else None


def _is_guild_admin(interaction: discord.Interaction) -> bool:
    if _guild_id(interaction) is None:
        return False
    permissions = getattr(getattr(interaction, "user", None), "guild_permissions", None)
    return bool(getattr(permissions, "administrator", False))


async def _deny_admin(interaction: discord.Interaction, locale: Locale) -> None:
    message = "Chỉ quản trị viên máy chủ mới được thay đổi cấu hình thời tiết." if locale == "vi" else "Only server administrators can change weather settings."
    try:
        if interaction.response.is_done():
            await _safe_followup(interaction, message)
        else:
            await interaction.response.send_message(message, ephemeral=True, allowed_mentions=NO_MENTIONS)
    except Exception:
        log.debug("Không gửi được thông báo quyền weather config.", exc_info=True)


def _language_for_interaction(interaction: discord.Interaction, settings: dict[str, Any], global_weather: dict[str, Any]) -> Locale:
    return _locale(interaction, settings.get("language"), global_weather.get("language"))


def _effective_unit(settings: dict[str, Any], global_weather: dict[str, Any], explicit: Any) -> TemperatureUnit:
    value = explicit or settings.get("unit") or global_weather.get("unit") or TemperatureUnit.CELSIUS.value
    return _unit(value)


async def _send_weather(
    interaction: discord.Interaction,
    *,
    service: WeatherService,
    location: WeatherLocation,
    view_mode: Literal["current", "forecast", "both"],
    unit: TemperatureUnit,
    forecast_days: int,
    locale: Locale,
) -> None:
    embeds: list[discord.Embed] = []
    errors: list[str] = []
    wants_current = view_mode in {"current", "both"}
    wants_forecast = view_mode in {"forecast", "both"}

    if wants_current:
        try:
            current = await service.current(location, unit=unit)
        except Exception as exc:
            log.warning("Weather current request failed (%s).", type(exc).__name__)
            current = None
            errors.append("current")
        air = None
        if current is not None:
            try:
                air = await service.air_quality(location)
            except Exception as exc:
                log.info("Weather air-quality request unavailable (%s).", type(exc).__name__)
            embeds.append(_build_current_embed(location, current, air, locale))

    if wants_forecast:
        try:
            forecast = await service.forecast(
                location,
                days=max(1, min(MAX_FORECAST_DAYS, int(forecast_days))),
                unit=unit,
            )
            embeds.append(_build_forecast_embed(location, forecast, locale))
        except Exception as exc:
            log.warning("Weather forecast request failed (%s).", type(exc).__name__)
            errors.append("forecast")

    if embeds:
        await _followup_embeds(interaction, embeds)
    if errors:
        if locale == "vi":
            names = " và ".join("hiện tại" if item == "current" else "dự báo" for item in errors)
            message = f"Chưa lấy được dữ liệu {names}. Vui lòng thử lại sau."
        else:
            names = " and ".join("current conditions" if item == "current" else "the forecast" for item in errors)
            message = f"Could not retrieve {names}. Please try again later."
        await _safe_followup(interaction, message)
    elif not embeds:
        await _safe_followup(
            interaction,
            "Chưa có dữ liệu thời tiết cho địa điểm này." if locale == "vi" else "No weather data is available for this location.",
        )


def register_weather_commands(
    tree: app_commands.CommandTree,
    *,
    weather_service: WeatherService,
    weather_config_repo: Any,
    lifecycle_controller: Any = None,
    maintenance_gate: Any = None,
    tos_gate: Any = None,
) -> None:
    """Register `/weather` and the guild-scoped `/weatherconfig` command group."""

    async def _weather_for_candidate(
        interaction: discord.Interaction,
        candidate: GeocodingCandidate,
        *,
        mode: Literal["current", "forecast", "both"],
        unit: TemperatureUnit,
        days: int,
        locale: Locale,
    ) -> str:
        location = await weather_service.register_location(candidate)
        await _send_weather(
            interaction,
            service=weather_service,
            location=location,
            view_mode=mode,
            unit=unit,
            forecast_days=days,
            locale=locale,
        )
        return ""

    @tree.command(name="weather", description="Xem thời tiết hiện tại và dự báo theo địa điểm")
    @app_commands.describe(
        location="Địa điểm cần xem; bỏ trống để dùng vị trí mặc định của máy chủ",
        view="Chọn điều kiện hiện tại, dự báo hoặc cả hai",
        unit="Đơn vị nhiệt độ; bỏ trống để dùng cấu hình máy chủ",
    )
    async def weather_command(
        interaction: discord.Interaction,
        location: Optional[app_commands.Range[str, 1, 100]] = None,
        view: Literal["current", "forecast", "both"] = "both",
        unit: Optional[Literal["celsius", "fahrenheit"]] = None,
    ) -> None:
        if not await _defer(interaction):
            return
        if not await _pass_command_gates(interaction, maintenance_gate, tos_gate):
            return
        guild_id = _guild_id(interaction)
        try:
            guild_settings = await weather_config_repo.get_guild(guild_id) if guild_id else {}
            global_weather = await weather_config_repo.get_global()
            locale = _language_for_interaction(interaction, guild_settings, global_weather)
            effective_unit = _effective_unit(guild_settings, global_weather, unit)
            forecast_days = guild_settings.get("forecast_days") or global_weather.get("forecast_days") or MAX_FORECAST_DAYS
            stored_location = guild_settings.get("location") if location is None else None
            global_default_location = (
                global_weather.get("default_location")
                if location is None and not isinstance(stored_location, dict)
                else None
            )

            if location is not None:
                result = await weather_service.search_location(str(location))
                candidates = result.candidates
                if not candidates:
                    await _safe_followup(
                        interaction,
                        "Không tìm thấy địa điểm đó. Hãy thử tên thành phố hoặc mã bưu chính khác." if locale == "vi" else "No matching location was found. Try another city name or postal code.",
                    )
                    return
                if len(candidates) == 1:
                    verified = await weather_service.register_location(candidates[0])
                    await _send_weather(
                        interaction,
                        service=weather_service,
                        location=verified,
                        view_mode=view,
                        unit=effective_unit,
                        forecast_days=forecast_days,
                        locale=locale,
                    )
                    return
                handler = lambda selected_interaction, candidate: _weather_for_candidate(
                    selected_interaction,
                    candidate,
                    mode=view,
                    unit=effective_unit,
                    days=forecast_days,
                    locale=locale,
                )
                selection = LocationSelectionView(
                    candidates=candidates,
                    expected_user_id=int(interaction.user.id),
                    handler=handler,
                    locale=locale,
                    lifecycle_controller=lifecycle_controller,
                    maintenance_gate=maintenance_gate,
                    tos_gate=tos_gate,
                )
                await interaction.followup.send(
                    "Có nhiều địa điểm trùng tên. Chọn kết quả chính xác:" if locale == "vi" else "Several locations matched. Choose the exact result:",
                    view=selection,
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return

            if isinstance(stored_location, dict):
                try:
                    verified = await _resolve_stored_location(weather_service, stored_location)
                except Exception as exc:
                    log.info("Guild weather location could not be re-verified (%s).", type(exc).__name__)
                    await _safe_followup(
                        interaction,
                        "Vị trí mặc định của máy chủ không còn xác minh được. Hãy cập nhật bằng `/weatherconfig set_location`." if locale == "vi" else "The server's default location could not be verified. Update it with `/weatherconfig set_location`.",
                    )
                    return
            elif isinstance(global_default_location, dict):
                try:
                    verified = await _resolve_stored_location(weather_service, global_default_location)
                except Exception as exc:
                    log.info("Global default weather location could not be re-verified (%s).", type(exc).__name__)
                    await _safe_followup(
                        interaction,
                        "Vị trí thời tiết mặc định toàn cục không còn xác minh được. Hãy chọn lại trong Dashboard." if locale == "vi" else "The global default weather location could not be verified. Select it again in the Dashboard.",
                    )
                    return
            else:
                try:
                    verified = await _resolve_fallback_location(weather_service, global_weather)
                except Exception as exc:
                    log.info("Global weather fallback could not be verified (%s).", type(exc).__name__)
                    await _safe_followup(
                        interaction,
                        "Không xác minh được thành phố dự phòng thời tiết. Hãy thử truyền địa điểm cụ thể." if locale == "vi" else "The configured fallback city could not be verified. Try specifying a location.",
                    )
                    return
            await _send_weather(
                interaction,
                service=weather_service,
                location=verified,
                view_mode=view,
                unit=effective_unit,
                forecast_days=forecast_days,
                locale=locale,
            )
        except Exception as exc:
            log.warning("Weather command failed (%s).", type(exc).__name__)
            locale = _locale(interaction, None, "vi")
            await _safe_followup(
                interaction,
                "Không thể lấy dữ liệu thời tiết lúc này. Vui lòng thử lại sau." if locale == "vi" else "Weather is temporarily unavailable. Please try again later.",
            )

    group = app_commands.Group(
        name="weatherconfig",
        description="Cấu hình vị trí và ngôn ngữ thời tiết cho máy chủ",
    )

    @group.command(name="set_location", description="Đặt địa điểm mặc định cho thời tiết của máy chủ")
    @app_commands.guild_only()
    @app_commands.describe(location="Tên thành phố hoặc mã bưu chính")
    async def set_location(interaction: discord.Interaction, location: app_commands.Range[str, 1, 100]) -> None:
        locale: Locale = "vi"
        if _guild_id(interaction) is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong máy chủ Discord.", ephemeral=True, allowed_mentions=NO_MENTIONS
            )
            return
        if not _is_guild_admin(interaction):
            await _deny_admin(interaction, locale)
            return
        if not await _defer(interaction) or not await _pass_command_gates(interaction, maintenance_gate, tos_gate):
            return
        try:
            guild_id = _guild_id(interaction)
            assert guild_id is not None
            guild_settings = await weather_config_repo.get_guild(guild_id)
            global_weather = await weather_config_repo.get_global()
            locale = _language_for_interaction(interaction, guild_settings, global_weather)
            result = await weather_service.search_location(str(location))
            candidates = result.candidates
            if not candidates:
                await _safe_followup(
                    interaction,
                    "Không tìm thấy địa điểm đó. Hãy thử tên khác." if locale == "vi" else "No matching location was found. Try another name.",
                )
                return

            async def _persist_candidate(
                selected_interaction: discord.Interaction,
                candidate: GeocodingCandidate,
            ) -> str:
                if _guild_id(selected_interaction) is None:
                    return "Lệnh này chỉ dùng được trong máy chủ Discord." if locale == "vi" else "This command is only available in a server."
                if not _is_guild_admin(selected_interaction):
                    return "Chỉ quản trị viên máy chủ mới được thay đổi cấu hình thời tiết." if locale == "vi" else "Only server administrators can change weather settings."
                verified = await weather_service.register_location(candidate)
                if _guild_id(selected_interaction) != guild_id or not _is_guild_admin(selected_interaction):
                    return "Quyền quản trị máy chủ đã thay đổi; không lưu cấu hình." if locale == "vi" else "Server authorization changed; settings were not saved."
                await weather_config_repo.update_guild(guild_id, {"location": verified.location_id})
                return (
                    f"Đã đặt địa điểm mặc định: **{_location_label(verified.name, verified.admin, verified.country)}**."
                    if locale == "vi"
                    else f"Default weather location set to **{_location_label(verified.name, verified.admin, verified.country)}**."
                )

            if len(candidates) == 1:
                verified = await weather_service.register_location(candidates[0])
                # Re-check authorization immediately before the repository write.
                if not _is_guild_admin(interaction):
                    await _deny_admin(interaction, locale)
                    return
                await weather_config_repo.update_guild(guild_id, {"location": verified.location_id})
                await _safe_followup(
                    interaction,
                    f"Đã đặt địa điểm mặc định: **{_location_label(verified.name, verified.admin, verified.country)}**."
                    if locale == "vi"
                    else f"Default weather location set to **{_location_label(verified.name, verified.admin, verified.country)}**.",
                )
                return

            selection = LocationSelectionView(
                candidates=candidates,
                expected_user_id=int(interaction.user.id),
                handler=_persist_candidate,
                locale=locale,
                lifecycle_controller=lifecycle_controller,
                maintenance_gate=maintenance_gate,
                tos_gate=tos_gate,
            )
            await interaction.followup.send(
                "Có nhiều địa điểm trùng tên. Chọn địa điểm cần lưu:" if locale == "vi" else "Several locations matched. Choose the location to save:",
                view=selection,
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
        except Exception as exc:
            log.warning("weatherconfig set_location failed (%s).", type(exc).__name__)
            await _safe_followup(
                interaction,
                "Không thể xác minh hoặc lưu địa điểm lúc này." if locale == "vi" else "Could not verify or save that location right now.",
            )

    @group.command(name="set_language", description="Chọn ngôn ngữ phản hồi thời tiết")
    @app_commands.guild_only()
    async def set_language(
        interaction: discord.Interaction,
        language: Literal["vi", "en", "follow_user"],
    ) -> None:
        if _guild_id(interaction) is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong máy chủ Discord.", ephemeral=True, allowed_mentions=NO_MENTIONS
            )
            return
        locale: Locale = "vi"
        if not _is_guild_admin(interaction):
            await _deny_admin(interaction, locale)
            return
        if not await _defer(interaction) or not await _pass_command_gates(interaction, maintenance_gate, tos_gate):
            return
        try:
            guild_settings = await weather_config_repo.get_guild(_guild_id(interaction))
            global_weather = await weather_config_repo.get_global()
            locale = _language_for_interaction(interaction, guild_settings, global_weather)
            if language not in WEATHER_LANGUAGES:
                raise ValueError("invalid language")
            if not _is_guild_admin(interaction):
                await _deny_admin(interaction, locale)
                return
            await weather_config_repo.update_guild(_guild_id(interaction), {"language": language})
            names = {
                "vi": "Tiếng Việt",
                "en": "English",
                "follow_user": "theo ngôn ngữ người dùng" if locale == "vi" else "follow each user's language",
            }
            await _safe_followup(
                interaction,
                f"Đã đặt ngôn ngữ thời tiết: **{names[language]}**." if locale == "vi" else f"Weather language set to **{names[language]}**.",
            )
        except Exception as exc:
            log.warning("weatherconfig set_language failed (%s).", type(exc).__name__)
            await _safe_followup(
                interaction,
                "Không thể lưu ngôn ngữ thời tiết lúc này." if locale == "vi" else "Could not save the weather language right now.",
            )

    @group.command(name="view", description="Xem cấu hình thời tiết hiện hành của máy chủ")
    @app_commands.guild_only()
    async def view_config(interaction: discord.Interaction) -> None:
        if _guild_id(interaction) is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong máy chủ Discord.", ephemeral=True, allowed_mentions=NO_MENTIONS
            )
            return
        if not await _defer(interaction) or not await _pass_command_gates(interaction, maintenance_gate, tos_gate):
            return
        locale: Locale = "vi"
        try:
            guild_settings = await weather_config_repo.get_guild(_guild_id(interaction))
            global_weather = await weather_config_repo.get_global()
            locale = _language_for_interaction(interaction, guild_settings, global_weather)
            language = guild_settings.get("language") or global_weather.get("language") or "follow_user"
            unit = guild_settings.get("unit") or global_weather.get("unit") or "celsius"
            days = guild_settings.get("forecast_days") or global_weather.get("forecast_days") or 7
            stored = guild_settings.get("location")
            if isinstance(stored, dict):
                location_label = _location_label(stored.get("name"), stored.get("admin"), stored.get("country"))
            elif isinstance(global_weather.get("default_location"), dict):
                default_location = global_weather["default_location"]
                location_label = _location_label(
                    default_location.get("name"),
                    default_location.get("admin"),
                    default_location.get("country"),
                )
            else:
                fallback = global_weather.get("fallback_location") or {}
                location_label = _location_label(fallback.get("name"), fallback.get("admin"), fallback.get("country"))
            title = "Cấu hình thời tiết máy chủ" if locale == "vi" else "Server weather settings"
            embed = discord.Embed(title=title, color=0x4F83CC)
            if locale == "vi":
                fields = (
                    ("Địa điểm mặc định", location_label or "Thành phố dự phòng toàn cục"),
                    ("Ngôn ngữ", {"vi": "Tiếng Việt", "en": "English", "follow_user": "Theo người dùng"}.get(language, "Theo người dùng")),
                    ("Đơn vị", "Độ C" if unit == "celsius" else "Độ F"),
                    ("Số ngày dự báo", str(min(MAX_FORECAST_DAYS, int(days)))),
                )
            else:
                fields = (
                    ("Default location", location_label or "Global fallback city"),
                    ("Language", {"vi": "Vietnamese", "en": "English", "follow_user": "Follow user"}.get(language, "Follow user")),
                    ("Temperature unit", "Celsius" if unit == "celsius" else "Fahrenheit"),
                    ("Forecast days", str(min(MAX_FORECAST_DAYS, int(days)))),
                )
            for name, value in fields:
                embed.add_field(name=name[:256], value=_text(value, limit=1024) or "—", inline=False)
            await _followup_embeds(interaction, [embed])
        except Exception as exc:
            log.warning("weatherconfig view failed (%s).", type(exc).__name__)
            await _safe_followup(
                interaction,
                "Không thể đọc cấu hình thời tiết lúc này." if locale == "vi" else "Could not read weather settings right now.",
            )

    @group.command(name="reset", description="Xóa các ghi đè thời tiết của máy chủ")
    @app_commands.guild_only()
    async def reset_config(interaction: discord.Interaction) -> None:
        if _guild_id(interaction) is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong máy chủ Discord.", ephemeral=True, allowed_mentions=NO_MENTIONS
            )
            return
        if not _is_guild_admin(interaction):
            await _deny_admin(interaction, "vi")
            return
        if not await _defer(interaction) or not await _pass_command_gates(interaction, maintenance_gate, tos_gate):
            return
        locale: Locale = "vi"
        try:
            guild_settings = await weather_config_repo.get_guild(_guild_id(interaction))
            global_weather = await weather_config_repo.get_global()
            locale = _language_for_interaction(interaction, guild_settings, global_weather)
            if not _is_guild_admin(interaction):
                await _deny_admin(interaction, locale)
                return
            await weather_config_repo.reset_guild(_guild_id(interaction))
            await _safe_followup(
                interaction,
                "Đã xóa cấu hình ghi đè; máy chủ sẽ dùng mặc định toàn cục." if locale == "vi" else "Guild overrides were reset; global defaults now apply.",
            )
        except Exception as exc:
            log.warning("weatherconfig reset failed (%s).", type(exc).__name__)
            await _safe_followup(
                interaction,
                "Không thể reset cấu hình thời tiết lúc này." if locale == "vi" else "Could not reset weather settings right now.",
            )

    tree.add_command(group)

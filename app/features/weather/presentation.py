"""Shared, bounded Discord presentation for standalone and `/ask` weather results."""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord

from app.features.location_format import format_location_parts
from app.features.weather.advisory import AdvisoryMessage, advisory_emoji
from app.features.weather.schemas import AirQuality, WeatherCurrent, WeatherDay, WeatherForecast, WeatherLocation
from app.features.weather.semantics import describe_wmo

Locale = Literal["vi", "en"]
MAX_EMBED_FIELDS = 25
MAX_FORECAST_DAYS = 7
# Keep an internal margin below Discord's 6000-character aggregate embed limit.
MAX_EMBED_TEXT_CHARS = 5000


@dataclass(frozen=True, slots=True)
class WeatherPresentationData:
    """Verified DTO bundle carried from `/ask` to the shared weather renderer."""

    location: WeatherLocation
    current: WeatherCurrent | None = None
    forecast: WeatherForecast | None = None
    air_quality: AirQuality | None = None
    forecast_day: int | None = None


def _text(value: Any, *, limit: int = 180) -> str:
    """Escape provider-controlled display text and remove mention behavior."""
    cleaned = " ".join(str(value or "").split())
    cleaned = cleaned.replace("@", "@\u200b")
    cleaned = discord.utils.escape_markdown(cleaned, as_needed=True)
    return cleaned[:limit]


def _normalize_city_name(value: Any) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    return " ".join("".join(char for char in decomposed if not unicodedata.combining(char)).split())


def _location_label(name: str, admin: str | None, country: str | None) -> str:
    return ", ".join(_text(part, limit=72) for part in format_location_parts(name, admin, country))


def _unit(unit: Any):
    from app.features.weather.schemas import TemperatureUnit

    try:
        return TemperatureUnit(unit)
    except (TypeError, ValueError):
        return TemperatureUnit.CELSIUS


def _number(value: float | None, suffix: str = "", *, digits: int = 1) -> str | None:
    if value is None or not math.isfinite(float(value)):
        return None
    return f"{value:.{digits}f}{suffix}"


def _api_unit(value: Any, field: str) -> str:
    units = getattr(value, "units", ())
    try:
        return dict(units).get(field, "")
    except (TypeError, ValueError):
        return ""


def _with_unit(value: float | None, unit: str, *, digits: int = 1) -> str | None:
    separator = "" if unit in {"%", "°C", "°F"} else " "
    return _number(value, f"{separator}{unit}" if unit else "", digits=digits)


def _cap_embed_text(
    embed: discord.Embed,
    *,
    budget: int = MAX_EMBED_TEXT_CHARS,
) -> discord.Embed:
    """Bound every text component and keep the embed's aggregate text conservative."""
    budget = max(0, min(MAX_EMBED_TEXT_CHARS, int(budget)))
    title = (embed.title or "")[:min(256, budget)]
    remaining = max(0, budget - len(title))
    description = (embed.description or "")[:min(1024, remaining)]
    remaining -= len(description)
    fields: list[tuple[str, str, bool]] = []
    for field in embed.fields[:MAX_EMBED_FIELDS]:
        if remaining < 2:
            break
        name = field.name[:min(256, remaining - 1)] or "—"
        remaining -= len(name)
        if remaining < 1:
            break
        value = field.value[:min(1024, remaining)] or "—"
        fields.append((name, value, field.inline))
        remaining -= len(value)

    embed.title = title or None
    embed.description = description or None
    for index in range(len(embed.fields) - 1, -1, -1):
        embed.remove_field(index)
    for name, value, inline in fields:
        embed.add_field(name=name, value=value, inline=inline)
    return embed


def _local_time(value: datetime | None, timezone_name: str | None = None, *, clock_only: bool = False) -> str | None:
    if value is None or value.tzinfo is None:
        return None
    if timezone_name:
        try:
            value = value.astimezone(ZoneInfo(timezone_name))
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            return None
    return value.strftime("%H:%M" if clock_only else "%d/%m/%Y · %H:%M %Z")


def _aqi_label(value: float | None, locale: Locale) -> str | None:
    if value is None or not math.isfinite(float(value)):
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
    if code is not None:
        return describe_wmo(code, locale)[0]
    return _text(description, limit=160) if description else None


def _condition_emoji(code: int | None) -> str:
    # WMO mappings are backend-owned; never render an arbitrary provider/model emoji.
    return describe_wmo(code, "en")[1] or "🌤️"


def _add_metrics(embed: discord.Embed, title: str, metrics: list[tuple[str, str | None]]) -> None:
    lines = [f"{label}: {value}" for label, value in metrics if value is not None]
    if lines and len(embed.fields) < MAX_EMBED_FIELDS:
        embed.add_field(name=title, value="\n".join(lines), inline=False)


def _add_advisory_field(
    embed: discord.Embed,
    advisories: tuple[AdvisoryMessage, ...] | None,
    locale: Locale,
    *,
    include_empty: bool = False,
) -> None:
    if advisories is None or (not advisories and not include_empty):
        return
    title = "Nhận định" if locale == "vi" else "Advisories"
    lines = [
        f"{_text(item.emoji or advisory_emoji(item.code, item.condition_tags), limit=16)} {_text(item.text, limit=460)}"
        for item in advisories[:2]
        if isinstance(item.text, str) and item.text.strip()
    ]
    if not lines:
        lines.append("Chưa có nhận định cụ thể." if locale == "vi" else "No specific advisory is available.")
    if len(embed.fields) < MAX_EMBED_FIELDS:
        embed.add_field(name=title, value="\n".join(lines)[:1024], inline=False)


def _build_current_embed(
    location: WeatherLocation,
    current: WeatherCurrent,
    air: AirQuality | None,
    locale: Locale,
    advisories: tuple[AdvisoryMessage, ...] | None = None,
    *,
    include_empty_advisory: bool = False,
) -> discord.Embed:
    temperature_unit = _api_unit(current, "temperature_2m")
    location_name = _location_label(location.name, location.admin, location.country)
    title = "Thời tiết hiện tại" if locale == "vi" else "Current weather"
    embed = discord.Embed(title=f"{title} · {location_name}"[:256], color=0x4F83CC)
    vi = locale == "vi"
    description = _condition(current.weather_code, current.weather_description, locale)
    summary = []
    if description:
        summary.append(f"{_condition_emoji(current.weather_code)} {'Trạng thái' if vi else 'Conditions'}: {description}")
    if time := _local_time(current.time, current.timezone):
        summary.append(f"{'Giờ địa phương' if vi else 'Local time'}: {time}")
    embed.description = "\n".join(summary) or None

    temperature = _with_unit(current.temperature, temperature_unit)
    feels = _with_unit(current.apparent_temperature, _api_unit(current, "apparent_temperature"))
    thermal = " · ".join(filter(None, (temperature, f"{'cảm giác' if vi else 'feels like'} {feels}" if feels else None)))
    _add_metrics(embed, "Điều kiện hiện tại" if vi else "Current conditions", [
        ("🌡️ Nhiệt độ" if vi else "🌡️ Temperature", thermal or None),
        ("💧 Độ ẩm" if vi else "💧 Humidity", _with_unit(current.humidity, _api_unit(current, "relative_humidity_2m"), digits=0)),
        ("💨 Gió" if vi else "💨 Wind", _with_unit(current.wind_speed, _api_unit(current, "wind_speed_10m"))),
        ("☀️ UV", _with_unit(current.uv_index, _api_unit(current, "uv_index"))),
        ("🌧️ Lượng mưa" if vi else "🌧️ Precipitation", _with_unit(current.precipitation, _api_unit(current, "precipitation"))),
    ])
    if air is not None:
        _add_metrics(embed, "🌿 Chất lượng không khí" if vi else "🌿 Air quality", [
            ("US AQI", _aqi_label(air.us_aqi, locale)),
            ("PM2.5", _with_unit(air.pm2_5, _api_unit(air, "pm2_5"))),
            ("PM10", _with_unit(air.pm10, _api_unit(air, "pm10"))),
            ("O₃", _with_unit(air.ozone, _api_unit(air, "ozone"))),
        ])
    _add_metrics(embed, "Mặt trời · giờ địa phương" if vi else "Sun · local time", [
        ("🌅 Bình minh" if vi else "🌅 Sunrise", _local_time(current.sunrise, current.timezone, clock_only=True)),
        ("🌇 Hoàng hôn" if vi else "🌇 Sunset", _local_time(current.sunset, current.timezone, clock_only=True)),
    ])
    # Keep the historical weather and air-quality sections in their old order.
    _add_advisory_field(embed, advisories, locale, include_empty=include_empty_advisory)
    return _cap_embed_text(embed)


def _build_forecast_embed(
    location: WeatherLocation,
    forecast: WeatherForecast,
    locale: Locale,
    advisories: tuple[AdvisoryMessage, ...] | None = None,
    *,
    forecast_day: int | None = None,
    include_empty_advisory: bool = False,
) -> discord.Embed:
    title = "Dự báo thời tiết" if locale == "vi" else "Weather forecast"
    temperature_unit = _api_unit(forecast, "temperature_2m_min")
    location_name = _location_label(location.name, location.admin, location.country)
    embed = discord.Embed(title=f"{title} · {location_name}"[:256], color=0x3B9C8F)
    labels = {
        "vi": ("Thấp / cao", "Khả năng mưa", "Lượng mưa"),
        "en": ("Low / high", "Rain chance", "Rain amount"),
    }[locale]
    days = tuple(forecast.days[:MAX_FORECAST_DAYS])
    if forecast_day is not None:
        days = days[forecast_day:forecast_day + 1] if 0 <= forecast_day < len(days) else ()
    for day in days:
        date_label = day.date.strftime("%d/%m" if locale == "vi" else "%a %d %b")
        emoji = _condition_emoji(day.weather_code)
        condition = _text(_condition(day.weather_code, day.weather_description, locale), limit=120)
        day_title = f"{emoji} {date_label}" + (f" · {condition}" if condition else "")
        lines: list[str] = []
        low = _with_unit(day.temperature_min, temperature_unit)
        high = _with_unit(day.temperature_max, _api_unit(forecast, "temperature_2m_max"))
        if low is not None or high is not None:
            lines.append(f"🌡️ {labels[0]}: {low or '—'} / {high or '—'}")
        probability = _with_unit(day.precipitation_probability_max, _api_unit(forecast, "precipitation_probability_max"), digits=0)
        precip = _with_unit(day.precipitation_sum, _api_unit(forecast, "precipitation_sum"))
        rain = " · ".join(f"{label}: {value}" for label, value in zip(labels[1:], (probability, precip)) if value is not None)
        if rain:
            lines.append(f"🌧️ {rain}")
        value = "\n".join(lines) if lines else ("Không có dữ liệu chi tiết." if locale == "vi" else "No detailed data available.")
        if len(embed.fields) < MAX_EMBED_FIELDS:
            embed.add_field(name=day_title[:256], value=value[:1024], inline=False)
    if not days:
        embed.description = "Chưa có dữ liệu dự báo." if locale == "vi" else "Forecast data is unavailable."
    _add_advisory_field(embed, advisories, locale, include_empty=include_empty_advisory)
    return _cap_embed_text(embed)


def _build_air_quality_embed(
    location: WeatherLocation,
    air: AirQuality,
    locale: Locale,
    advisories: tuple[AdvisoryMessage, ...] | None,
    *,
    include_empty_advisory: bool = False,
) -> discord.Embed:
    title = "Chất lượng không khí" if locale == "vi" else "Air quality"
    location_name = _location_label(location.name, location.admin, location.country)
    embed = discord.Embed(title=f"{title} · {location_name}"[:256], color=0x65A30D)
    if time := _local_time(air.time, air.timezone):
        embed.description = f"{'Giờ địa phương' if locale == 'vi' else 'Local time'}: {time}"
    _add_metrics(embed, "🌿 Chất lượng không khí" if locale == "vi" else "🌿 Air quality", [
        ("US AQI", _aqi_label(air.us_aqi, locale)),
        ("PM2.5", _with_unit(air.pm2_5, _api_unit(air, "pm2_5"))),
        ("PM10", _with_unit(air.pm10, _api_unit(air, "pm10"))),
        ("O₃", _with_unit(air.ozone, _api_unit(air, "ozone"))),
    ])
    _add_advisory_field(embed, advisories, locale, include_empty=include_empty_advisory)
    return _cap_embed_text(embed)


class WeatherEmbedRenderer:
    """Render verified weather DTOs for every Discord weather entry point."""

    @staticmethod
    def render(
        *,
        location: WeatherLocation,
        locale: Locale,
        current: WeatherCurrent | None = None,
        forecast: WeatherForecast | None = None,
        air_quality: AirQuality | None = None,
        advisories: tuple[AdvisoryMessage, ...] | None = None,
        forecast_day: int | None = None,
        include_empty_advisory: bool = False,
    ) -> tuple[discord.Embed, ...]:
        embeds: list[discord.Embed] = []
        if current is not None:
            embeds.append(_build_current_embed(
                location, current, air_quality, locale, advisories,
                include_empty_advisory=include_empty_advisory,
            ))
        elif air_quality is not None:
            embeds.append(_build_air_quality_embed(
                location, air_quality, locale, advisories,
                include_empty_advisory=include_empty_advisory,
            ))
        if forecast is not None:
            embeds.append(_build_forecast_embed(
                location, forecast, locale, advisories,
                forecast_day=forecast_day,
                include_empty_advisory=include_empty_advisory,
            ))
        if len(embeds) > 1:
            # Discord applies its 6,000-character limit across all embeds in one
            # message. Split our smaller 5,000-character budget so neither the
            # current-conditions nor forecast card can starve the other.
            per_embed_budget = MAX_EMBED_TEXT_CHARS // len(embeds)
            embeds = [_cap_embed_text(embed, budget=per_embed_budget) for embed in embeds]
        return tuple(embeds)

"""Deterministic bilingual weather advisories with an injectable advisor seam.

All numeric cutoffs below are application heuristics for concise UI guidance. They are
not Open-Meteo thresholds, official public-safety guidance, or a substitute for local
weather warnings. Keep the values configurable through ``AdvisoryThresholds``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Sequence

from app.features.weather.schemas import TemperatureUnit, WeatherCurrent, WeatherForecast
from app.features.weather.schemas import WeatherLocation


class AdvisoryCode(str, Enum):
    RAIN_EXPECTED = "RAIN_EXPECTED"
    ONGOING = "ONGOING"
    HEAVY_RAIN = "HEAVY_RAIN"
    THUNDERSTORM = "THUNDERSTORM"
    HAIL = "HAIL"
    EXTREME_HEAT = "EXTREME_HEAT"
    HIGH_TEMPERATURE = "HIGH_TEMPERATURE"
    HIGH_UV = "HIGH_UV"
    COLD_WEATHER = "COLD_WEATHER"
    TEMPERATURE_DROP = "TEMPERATURE_DROP"
    STRONG_WIND = "STRONG_WIND"
    STRONG_WIND_GUSTS = "STRONG_WIND_GUSTS"
    FOG = "FOG"
    SNOW = "SNOW"
    FREEZING_CONDITIONS = "FREEZING_CONDITIONS"
    HIGH_HUMIDITY = "HIGH_HUMIDITY"
    PLEASANT_WEATHER = "PLEASANT_WEATHER"
    CLEAR_NIGHT = "CLEAR_NIGHT"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MODERATE = "moderate"
    LOW = "low"
    INFO = "info"


@dataclass(frozen=True, slots=True)
class AdvisoryThresholds:
    """Configurable local heuristics; not official weather-warning thresholds."""

    rain_probability_percent: float = 40.0
    meaningful_precipitation_mm: float = 0.2
    heavy_hourly_precipitation_mm: float = 10.0
    extreme_heat_celsius: float = 40.0
    high_temperature_celsius: float = 35.0
    high_uv_index: float = 8.0
    cold_temperature_celsius: float = 10.0
    temperature_drop_celsius: float = 8.0
    strong_wind_kmh: float = 50.0
    strong_gust_kmh: float = 70.0
    fog_visibility_m: float = 1000.0
    high_humidity_percent: float = 85.0
    pleasant_min_celsius: float = 18.0
    pleasant_max_celsius: float = 28.0
    pleasant_max_humidity_percent: float = 70.0
    pleasant_max_wind_kmh: float = 25.0


DEFAULT_THRESHOLDS = AdvisoryThresholds()
MAX_ADVISORY_MESSAGES = 2

# Rationale is deliberately visible to operators: values are broad UX heuristics for
# selecting concise copy, not medical, aviation, flood, or severe-weather criteria.
THRESHOLD_RATIONALE = {
    "rain_probability_percent": "40% makes a forecast rain note noticeable before a majority-likelihood event.",
    "meaningful_precipitation_mm": "0.2 mm is a small positive floor intended to ignore zero/trace rounding noise.",
    "heavy_hourly_precipitation_mm": "10 mm over the provider's preceding-hour accumulation is a coarse UI flag only, not an official warning.",
    "extreme_heat_celsius": "40°C is an intentionally high display threshold for extreme heat wording.",
    "high_temperature_celsius": "35°C is a round hot-weather display threshold.",
    "high_uv_index": "UV index 8 is a high-range display threshold, not personalized health advice.",
    "cold_temperature_celsius": "10°C is a cool-weather context threshold, not a cold-warning standard.",
    "temperature_drop_celsius": "An 8°C day-minimum drop is large enough to surface as a change cue.",
    "strong_wind_kmh": "50 km/h is an application-level wind note threshold.",
    "strong_gust_kmh": "70 km/h is an application-level gust note threshold.",
    "fog_visibility_m": "Visibility below 1 km is a concise fog context threshold.",
    "high_humidity_percent": "85% marks a muggy-feeling context note.",
    "pleasant_min_celsius": "18°C is the lower edge of a broad, subjective mild-weather range.",
    "pleasant_max_celsius": "28°C is the upper edge of a broad, subjective mild-weather range.",
    "pleasant_max_humidity_percent": "70% avoids labeling high-humidity conditions as pleasant.",
    "pleasant_max_wind_kmh": "25 km/h avoids labeling breezy conditions as calm/pleasant.",
}


@dataclass(frozen=True, slots=True)
class AdvisoryMessage:
    code: AdvisoryCode
    severity: Severity
    priority: int
    text: str
    language: str = "en"
    emoji: str = ""
    source: str = "emergency"
    rule_id: str | None = None
    condition_tags: tuple[str, ...] = ()
    evidence: tuple[dict[str, Any], ...] = ()


# Public provider-independent contract; retain the historic name for existing call sites.
AdvisoryResult = AdvisoryMessage


_ADVISORY_EMOJIS: dict[AdvisoryCode, str] = {
    AdvisoryCode.RAIN_EXPECTED: "🌧️",
    AdvisoryCode.ONGOING: "🌧️",
    AdvisoryCode.HEAVY_RAIN: "🌧️",
    AdvisoryCode.THUNDERSTORM: "⛈️",
    AdvisoryCode.HAIL: "🌨️",
    AdvisoryCode.EXTREME_HEAT: "🌡️",
    AdvisoryCode.HIGH_TEMPERATURE: "🌡️",
    AdvisoryCode.HIGH_UV: "☀️",
    AdvisoryCode.COLD_WEATHER: "❄️",
    AdvisoryCode.TEMPERATURE_DROP: "🌡️",
    AdvisoryCode.STRONG_WIND: "💨",
    AdvisoryCode.STRONG_WIND_GUSTS: "💨",
    AdvisoryCode.FOG: "🌫️",
    AdvisoryCode.SNOW: "❄️",
    AdvisoryCode.FREEZING_CONDITIONS: "🧊",
    AdvisoryCode.HIGH_HUMIDITY: "💧",
    AdvisoryCode.PLEASANT_WEATHER: "🌤️",
    AdvisoryCode.CLEAR_NIGHT: "🌙",
    AdvisoryCode.INSUFFICIENT_DATA: "ℹ️",
}

_ADVISORY_TAGS: dict[AdvisoryCode, tuple[str, ...]] = {
    AdvisoryCode.RAIN_EXPECTED: ("rain",),
    AdvisoryCode.ONGOING: ("precipitation",),
    AdvisoryCode.HEAVY_RAIN: ("rain",),
    AdvisoryCode.THUNDERSTORM: ("thunderstorm",),
    AdvisoryCode.HAIL: ("hail",),
    AdvisoryCode.EXTREME_HEAT: ("heat", "temperature"),
    AdvisoryCode.HIGH_TEMPERATURE: ("heat", "temperature"),
    AdvisoryCode.HIGH_UV: ("uv",),
    AdvisoryCode.COLD_WEATHER: ("cold", "temperature"),
    AdvisoryCode.TEMPERATURE_DROP: ("cold", "temperature"),
    AdvisoryCode.STRONG_WIND: ("wind",),
    AdvisoryCode.STRONG_WIND_GUSTS: ("wind",),
    AdvisoryCode.FOG: ("fog",),
    AdvisoryCode.SNOW: ("snow",),
    AdvisoryCode.FREEZING_CONDITIONS: ("freezing",),
    AdvisoryCode.HIGH_HUMIDITY: ("humidity",),
    AdvisoryCode.PLEASANT_WEATHER: ("mild",),
    AdvisoryCode.CLEAR_NIGHT: ("clear",),
    AdvisoryCode.INSUFFICIENT_DATA: (),
}


def advisory_emoji(code: AdvisoryCode | None = None, tags: Sequence[str] = ()) -> str:
    """Return backend-owned emoji; model and database emoji values are never trusted."""
    if code is not None:
        return _ADVISORY_EMOJIS.get(code, "ℹ️")
    tag_emojis = {
        "rain": "🌧️", "precipitation": "🌧️", "thunder": "⛈️", "thunderstorm": "⛈️",
        "hail": "🌨️", "snow": "❄️", "fog": "🌫️", "freezing": "🧊", "heat": "🌡️",
        "temperature": "🌡️", "uv": "☀️", "wind": "💨", "humidity": "💧", "cold": "❄️",
        "cloud": "☁️", "mild": "🌤️", "clear": "☀️",
    }
    return next((tag_emojis[tag.casefold()] for tag in tags if tag.casefold() in tag_emojis), "ℹ️")


_MESSAGES: dict[AdvisoryCode, tuple[str, str, Severity, int]] = {
    AdvisoryCode.RAIN_EXPECTED: ("Có khả năng mưa trong dự báo.", "Rain is possible in the forecast.", Severity.MODERATE, 65),
    AdvisoryCode.ONGOING: ("Dữ liệu ghi nhận mưa trong giờ vừa qua.", "Precipitation was reported during the preceding hour.", Severity.MODERATE, 82),
    AdvisoryCode.HEAVY_RAIN: ("Có dấu hiệu mưa lớn; hãy theo dõi cảnh báo địa phương.", "Heavy-rain conditions are indicated; follow local alerts.", Severity.HIGH, 96),
    AdvisoryCode.THUNDERSTORM: ("Có dông trong dữ liệu thời tiết; hãy theo dõi cảnh báo địa phương.", "Thunderstorm conditions are indicated; follow local alerts.", Severity.HIGH, 98),
    AdvisoryCode.HAIL: ("Có khả năng mưa đá trong dữ liệu thời tiết.", "Hail is indicated in the weather data.", Severity.HIGH, 99),
    AdvisoryCode.EXTREME_HEAT: ("Nhiệt độ rất cao theo ngưỡng hiển thị của ứng dụng.", "Temperature is very high under this app's display threshold.", Severity.HIGH, 97),
    AdvisoryCode.HIGH_TEMPERATURE: ("Trời nóng; cân nhắc nghỉ mát và uống đủ nước.", "Hot conditions; consider shade and staying hydrated.", Severity.MODERATE, 76),
    AdvisoryCode.HIGH_UV: ("Chỉ số UV cao theo dữ liệu hiện tại.", "The reported UV index is high.", Severity.MODERATE, 72),
    AdvisoryCode.COLD_WEATHER: ("Thời tiết mát/lạnh theo ngưỡng hiển thị của ứng dụng.", "Cool or cold conditions under this app's display threshold.", Severity.MODERATE, 62),
    AdvisoryCode.TEMPERATURE_DROP: ("Nhiệt độ thấp nhất dự báo giảm đáng kể so với hiện tại.", "The forecast low is notably below the current temperature.", Severity.MODERATE, 68),
    AdvisoryCode.STRONG_WIND: ("Gió mạnh theo ngưỡng hiển thị của ứng dụng.", "Wind is strong under this app's display threshold.", Severity.MODERATE, 78),
    AdvisoryCode.STRONG_WIND_GUSTS: ("Có thể xuất hiện gió giật mạnh theo dữ liệu dự báo.", "Strong wind gusts are indicated in the weather data.", Severity.HIGH, 88),
    AdvisoryCode.FOG: ("Có sương mù hoặc tầm nhìn thấp trong dữ liệu thời tiết.", "Fog or low visibility is indicated in the weather data.", Severity.MODERATE, 70),
    AdvisoryCode.SNOW: ("Có tuyết trong dữ liệu thời tiết.", "Snow is indicated in the weather data.", Severity.MODERATE, 74),
    AdvisoryCode.FREEZING_CONDITIONS: ("Có mưa/tuyết đóng băng hoặc điều kiện gần 0°C.", "Freezing precipitation or near-freezing conditions are indicated.", Severity.HIGH, 90),
    AdvisoryCode.HIGH_HUMIDITY: ("Độ ẩm cao; cảm giác oi bức có thể tăng.", "Humidity is high and conditions may feel muggy.", Severity.LOW, 45),
    AdvisoryCode.PLEASANT_WEATHER: ("Điều kiện hiện tại nằm trong dải ôn hòa của ứng dụng.", "Conditions are within this app's mild-weather range.", Severity.INFO, 20),
    AdvisoryCode.CLEAR_NIGHT: ("Trời quang vào ban đêm theo dữ liệu hiện tại.", "Clear conditions are reported for the current night period.", Severity.INFO, 25),
    AdvisoryCode.INSUFFICIENT_DATA: ("Chưa có đủ dữ liệu để đưa ra nhận định thời tiết.", "There is not enough weather data for an advisory.", Severity.INFO, 1),
}

_RAIN_CODES = frozenset({51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99})
_HEAVY_RAIN_CODES = frozenset({65, 67, 82})
_THUNDER_CODES = frozenset({95, 96, 99})
_HAIL_CODES = frozenset({96, 99})
_SNOW_CODES = frozenset({71, 73, 75, 77, 85, 86})
_FREEZING_CODES = frozenset({56, 57, 66, 67})
_FOG_CODES = frozenset({45, 48})


def _to_celsius(
    value: float | None,
    unit: TemperatureUnit,
    response_unit: str | None = None,
) -> float | None:
    if value is None:
        return None
    normalized = (response_unit or "").casefold().replace(" ", "")
    if normalized in {"°f", "fahrenheit"}:
        return (value - 32) * 5 / 9
    if normalized in {"°c", "celsius"}:
        return value
    return (value - 32) * 5 / 9 if unit == TemperatureUnit.FAHRENHEIT else value


def _to_kmh(value: float | None, unit: str | None) -> float | None:
    if value is None:
        return None
    normalized = (unit or "").casefold().replace(" ", "")
    if normalized in {"mph", "mi/h"}:
        return value * 1.609344
    if normalized in {"m/s", "ms⁻¹"}:
        return value * 3.6
    return value if normalized in {"km/h", "kmh"} else None


def _to_mm(value: float | None, unit: str | None) -> float | None:
    if value is None:
        return None
    normalized = (unit or "").casefold().replace(" ", "")
    if normalized in {"inch", "in", "inches"}:
        return value * 25.4
    return value if normalized == "mm" else None


def _messages(codes: set[AdvisoryCode], locale: str) -> tuple[AdvisoryMessage, ...]:
    language = "vi" if locale.split("-", 1)[0].casefold() == "vi" else "en"
    language_index = 0 if language == "vi" else 1
    selected = [
        AdvisoryMessage(
            code,
            _MESSAGES[code][2],
            _MESSAGES[code][3],
            _MESSAGES[code][language_index],
            language=language,
            emoji=advisory_emoji(code),
            source="emergency",
            rule_id=code.value,
            condition_tags=_ADVISORY_TAGS[code],
        )
        for code in codes
    ]
    selected.sort(key=lambda item: (-item.priority, item.code.value))
    return tuple(selected[:MAX_ADVISORY_MESSAGES])


def localized_advisory(code: AdvisoryCode, locale: str) -> AdvisoryMessage | None:
    """Resolve a validated application advisory code to authored bilingual copy."""
    messages = _messages({code}, locale.split("-", 1)[0].casefold())
    return messages[0] if messages else None


def rule_based_advisories(
    current: WeatherCurrent | None,
    forecast: WeatherForecast | None = None,
    *,
    locale: str = "en",
    thresholds: AdvisoryThresholds = DEFAULT_THRESHOLDS,
) -> tuple[AdvisoryMessage, ...]:
    """Evaluate the centralized, bilingual conditions using available non-null data."""
    codes: set[AdvisoryCode] = set()
    days = tuple(forecast.days[:2]) if forecast else ()
    current_code = current.weather_code if current else None
    forecast_codes = {day.weather_code for day in days if day.weather_code is not None}
    all_codes = forecast_codes | ({current_code} if current_code is not None else set())
    current_temp = _to_celsius(
        current.temperature,
        current.unit,
        dict(current.units).get("temperature_2m") if current else None,
    ) if current else None
    forecast_unit = forecast.unit if forecast else (current.unit if current else TemperatureUnit.CELSIUS)
    forecast_high = max(
        (value for day in days if (value := _to_celsius(
            day.temperature_max, forecast_unit,
            dict(forecast.units).get("temperature_2m_max") if forecast else None,
        )) is not None),
        default=None,
    )
    forecast_low = min(
        (value for day in days if (value := _to_celsius(
            day.temperature_min, forecast_unit,
            dict(forecast.units).get("temperature_2m_min") if forecast else None,
        )) is not None),
        default=None,
    )
    high_temp = max((value for value in (current_temp, forecast_high) if value is not None), default=None)
    low_temp = min((value for value in (current_temp, forecast_low) if value is not None), default=None)

    current_precip_mm = _to_mm(
        current.precipitation if current else None,
        dict(current.units).get("precipitation") if current else None,
    )
    forecast_precip_mm = max(
        (value for day in days if (value := _to_mm(
            day.precipitation_sum,
            dict(forecast.units).get("precipitation_sum") if forecast else None,
        )) is not None),
        default=None,
    )
    forecast_rain_probability = max(
        (day.precipitation_probability_max for day in days if day.precipitation_probability_max is not None),
        default=None,
    )
    current_wind_kmh = _to_kmh(
        current.wind_speed if current else None,
        dict(current.units).get("wind_speed_10m") if current else None,
    )
    current_gust_kmh = _to_kmh(
        current.wind_gusts if current else None,
        dict(current.units).get("wind_gusts_10m") if current else None,
    )
    forecast_wind_kmh = max(
        (value for day in days if (value := _to_kmh(
            day.wind_speed_max,
            dict(forecast.units).get("wind_speed_10m_max") if forecast else None,
        )) is not None),
        default=None,
    )
    forecast_gust_kmh = max(
        (value for day in days if (value := _to_kmh(
            day.wind_gusts_max,
            dict(forecast.units).get("wind_gusts_10m_max") if forecast else None,
        )) is not None),
        default=None,
    )
    high_wind = max((value for value in (current_wind_kmh, forecast_wind_kmh) if value is not None), default=None)
    high_gust = max((value for value in (current_gust_kmh, forecast_gust_kmh) if value is not None), default=None)
    current_uv = current.uv_index if current else None
    forecast_uv = max((day.uv_index_max for day in days if day.uv_index_max is not None), default=None)
    humidity = current.humidity if current else None

    if current_precip_mm is not None and current_precip_mm >= thresholds.meaningful_precipitation_mm:
        codes.add(AdvisoryCode.ONGOING)
    elif current_code in _RAIN_CODES:
        codes.add(AdvisoryCode.ONGOING)
    if (current_code in _HEAVY_RAIN_CODES or bool(forecast_codes & _HEAVY_RAIN_CODES)
            or (current_precip_mm is not None and current_precip_mm >= thresholds.heavy_hourly_precipitation_mm)):
        codes.add(AdvisoryCode.HEAVY_RAIN)
    if all_codes & _THUNDER_CODES:
        codes.add(AdvisoryCode.THUNDERSTORM)
    if all_codes & _HAIL_CODES:
        codes.add(AdvisoryCode.HAIL)
    if forecast_rain_probability is not None and forecast_rain_probability >= thresholds.rain_probability_percent:
        codes.add(AdvisoryCode.RAIN_EXPECTED)

    if high_temp is not None and high_temp >= thresholds.extreme_heat_celsius:
        codes.add(AdvisoryCode.EXTREME_HEAT)
    elif high_temp is not None and high_temp >= thresholds.high_temperature_celsius:
        codes.add(AdvisoryCode.HIGH_TEMPERATURE)
    uv = max((value for value in (current_uv, forecast_uv) if value is not None), default=None)
    if uv is not None and uv >= thresholds.high_uv_index:
        codes.add(AdvisoryCode.HIGH_UV)
    if low_temp is not None and low_temp <= thresholds.cold_temperature_celsius:
        codes.add(AdvisoryCode.COLD_WEATHER)
    if current_temp is not None and forecast_low is not None and current_temp - forecast_low >= thresholds.temperature_drop_celsius:
        codes.add(AdvisoryCode.TEMPERATURE_DROP)
    if high_wind is not None and high_wind >= thresholds.strong_wind_kmh:
        codes.add(AdvisoryCode.STRONG_WIND)
    if high_gust is not None and high_gust >= thresholds.strong_gust_kmh:
        codes.add(AdvisoryCode.STRONG_WIND_GUSTS)
    if all_codes & _FOG_CODES:
        codes.add(AdvisoryCode.FOG)
    if all_codes & _SNOW_CODES:
        codes.add(AdvisoryCode.SNOW)
    if all_codes & _FREEZING_CODES or (
        low_temp is not None and low_temp <= 0 and bool(all_codes & _RAIN_CODES)
    ):
        codes.add(AdvisoryCode.FREEZING_CONDITIONS)
    if humidity is not None and humidity >= thresholds.high_humidity_percent:
        codes.add(AdvisoryCode.HIGH_HUMIDITY)

    if current is not None and current.is_day is False and current_code in {0, 1}:
        codes.add(AdvisoryCode.CLEAR_NIGHT)
    current_wind_known = current_wind_kmh is not None
    if (not codes and high_temp is not None and thresholds.pleasant_min_celsius <= high_temp <= thresholds.pleasant_max_celsius
            and (humidity is None or humidity <= thresholds.pleasant_max_humidity_percent)
            and (not current_wind_known or current_wind_kmh <= thresholds.pleasant_max_wind_kmh)):
        codes.add(AdvisoryCode.PLEASANT_WEATHER)

    has_data = bool(
        (current and any(value is not None for value in (
            current.temperature, current.weather_code, current.humidity, current.wind_speed,
            current.wind_gusts, current.precipitation, current.uv_index,
        )))
        or any(any(value is not None for value in (
            day.temperature_min, day.temperature_max, day.precipitation_sum,
            day.precipitation_probability_max, day.uv_index_max, day.weather_code,
            day.wind_speed_max, day.wind_gusts_max,
        )) for day in days)
    )
    if not has_data:
        codes.add(AdvisoryCode.INSUFFICIENT_DATA)
    return _messages(codes, locale)


AdvisorResult = Sequence[AdvisoryMessage] | Awaitable[Sequence[AdvisoryMessage]]
WeatherAdvisor = Callable[[WeatherCurrent | None, WeatherForecast | None, str], AdvisorResult]


async def get_weather_advisories(
    current: WeatherCurrent | None,
    forecast: WeatherForecast | None,
    *,
    locale: str,
    advisor: WeatherAdvisor | None = None,
    location: WeatherLocation | None = None,
) -> tuple[AdvisoryMessage, ...]:
    """Call an optional future advisor; always fall back to deterministic rules."""
    fallback = rule_based_advisories(current, forecast, locale=locale)
    if advisor is None:
        return fallback
    try:
        advise = getattr(advisor, "advise", None)
        result = advise(current, forecast, locale, location=location) if callable(advise) else advisor(current, forecast, locale)
        if hasattr(result, "__await__"):
            result = await result  # type: ignore[assignment,misc]
        messages = tuple(item for item in result if isinstance(item, AdvisoryMessage))
        return messages[:MAX_ADVISORY_MESSAGES] or fallback
    except asyncio.CancelledError:
        raise
    except Exception:
        resolve_fallback = getattr(advisor, "resolve_fallback", None)
        if callable(resolve_fallback):
            try:
                messages = await resolve_fallback(current, forecast, locale=locale)
                return tuple(item for item in messages if isinstance(item, AdvisoryMessage))[:MAX_ADVISORY_MESSAGES]
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        return fallback

"""Canonical Open-Meteo field vocabulary and defensive payload interpretation.

Field names and response-unit group names match the official Open-Meteo Forecast API
documentation: https://open-meteo.com/en/docs.  This module keeps provider vocabulary
separate from presentation and does not infer units when the response omits them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping


class ValueStatus(str, Enum):
    VALUE = "value"
    NULL = "null"
    MISSING = "missing"
    INVALID = "invalid"
    MODEL_UNSUPPORTED = "model_unsupported"


class TemporalMeaning(str, Enum):
    INSTANT = "instantaneous"
    INTERVAL = "interval"
    PRECEDING_HOUR_SUM = "preceding_hour_sum"
    PRECEDING_HOUR_PROBABILITY = "preceding_hour_probability"
    DAILY_MINIMUM = "daily_minimum"
    DAILY_MAXIMUM = "daily_maximum"
    DAILY_DOMINANT = "daily_dominant"
    DAILY_SUM = "daily_sum"
    DAILY_DURATION = "daily_duration"
    DAILY_SUN_EVENT = "daily_sun_event"
    DAILY_PROBABILITY_MAXIMUM = "daily_probability_maximum"
    DAILY_INDEX_MAXIMUM = "daily_index_maximum"
    TIMESTAMP = "timestamp"
    CALENDAR_DATE = "calendar_date"


@dataclass(frozen=True, slots=True)
class FieldSpec:
    group: str
    semantic_name: str
    api_field: str
    temporal: TemporalMeaning
    value_kind: str = "number"


@dataclass(frozen=True, slots=True)
class SemanticValue:
    status: ValueStatus
    value: Any = None
    unit: str | None = None
    temporal: TemporalMeaning | None = None
    timestamp: str | None = None


@dataclass(frozen=True, slots=True)
class CanonicalWeatherPayload:
    """Small immutable view over only requested/recognized provider variables."""

    groups: Mapping[str, tuple[Mapping[str, SemanticValue], ...]]
    group_present: Mapping[str, bool]

    def get(self, group: str, semantic_name: str, index: int = 0) -> SemanticValue:
        spec = WEATHER_FIELD_DICTIONARY.get((group, semantic_name))
        if spec is None:
            return SemanticValue(ValueStatus.MODEL_UNSUPPORTED)
        rows = self.groups.get(group, ())
        if 0 <= index < len(rows):
            value = rows[index].get(semantic_name)
            if value is not None and value.status == ValueStatus.MODEL_UNSUPPORTED:
                return value
        if not self.group_present.get(group, False) or index < 0 or index >= len(rows):
            return SemanticValue(ValueStatus.MISSING, temporal=spec.temporal)
        return rows[index].get(semantic_name, SemanticValue(ValueStatus.MISSING, temporal=spec.temporal))

    def row_count(self, group: str) -> int:
        return len(self.groups.get(group, ()))


_SPECS = (
    # Precipitation fields are sums over the hour ending at the returned valid time.
    # Other current-condition values are instantaneous except the provider interval length.
    FieldSpec("current", "time", "time", TemporalMeaning.TIMESTAMP, "timestamp"),
    FieldSpec("current", "interval", "interval", TemporalMeaning.INTERVAL, "integer"),
    FieldSpec("current", "temperature", "temperature_2m", TemporalMeaning.INSTANT),
    FieldSpec("current", "apparent_temperature", "apparent_temperature", TemporalMeaning.INSTANT),
    FieldSpec("current", "humidity", "relative_humidity_2m", TemporalMeaning.INSTANT),
    FieldSpec("current", "dew_point", "dew_point_2m", TemporalMeaning.INSTANT),
    FieldSpec("current", "is_day", "is_day", TemporalMeaning.INSTANT, "integer"),
    FieldSpec("current", "precipitation", "precipitation", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("current", "rain", "rain", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("current", "showers", "showers", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("current", "snowfall", "snowfall", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("current", "weather_code", "weather_code", TemporalMeaning.INSTANT, "integer"),
    FieldSpec("current", "cloud_cover", "cloud_cover", TemporalMeaning.INSTANT),
    FieldSpec("current", "pressure_msl", "pressure_msl", TemporalMeaning.INSTANT),
    FieldSpec("current", "surface_pressure", "surface_pressure", TemporalMeaning.INSTANT),
    FieldSpec("current", "wind_speed", "wind_speed_10m", TemporalMeaning.INSTANT),
    FieldSpec("current", "wind_direction", "wind_direction_10m", TemporalMeaning.INSTANT),
    FieldSpec("current", "wind_gusts", "wind_gusts_10m", TemporalMeaning.INSTANT),
    FieldSpec("current", "uv_index", "uv_index", TemporalMeaning.INSTANT),
    FieldSpec("current", "uv_index_clear_sky", "uv_index_clear_sky", TemporalMeaning.INSTANT),
    # Hourly variables share provider names with current values but describe hour slots.
    FieldSpec("hourly", "time", "time", TemporalMeaning.TIMESTAMP, "timestamp"),
    FieldSpec("hourly", "temperature", "temperature_2m", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "apparent_temperature", "apparent_temperature", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "humidity", "relative_humidity_2m", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "dew_point", "dew_point_2m", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "is_day", "is_day", TemporalMeaning.INSTANT, "integer"),
    FieldSpec("hourly", "precipitation_probability", "precipitation_probability", TemporalMeaning.PRECEDING_HOUR_PROBABILITY),
    FieldSpec("hourly", "precipitation", "precipitation", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("hourly", "rain", "rain", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("hourly", "showers", "showers", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("hourly", "snowfall", "snowfall", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("hourly", "weather_code", "weather_code", TemporalMeaning.INSTANT, "integer"),
    FieldSpec("hourly", "cloud_cover", "cloud_cover", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "pressure_msl", "pressure_msl", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "surface_pressure", "surface_pressure", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "wind_speed", "wind_speed_10m", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "wind_direction", "wind_direction_10m", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "wind_gusts", "wind_gusts_10m", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "uv_index_clear_sky", "uv_index_clear_sky", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "us_aqi", "us_aqi", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "european_aqi", "european_aqi", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "pm2_5", "pm2_5", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "pm10", "pm10", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "ozone", "ozone", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "nitrogen_dioxide", "nitrogen_dioxide", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "sulphur_dioxide", "sulphur_dioxide", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "carbon_monoxide", "carbon_monoxide", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "aerosol_optical_depth", "aerosol_optical_depth", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "dust", "dust", TemporalMeaning.INSTANT),
    FieldSpec("hourly", "uv_index", "uv_index", TemporalMeaning.INSTANT),
    # Daily aggregates must not be confused with instantaneous/hourly values.
    FieldSpec("daily", "date", "time", TemporalMeaning.CALENDAR_DATE, "date"),
    FieldSpec("daily", "weather_code", "weather_code", TemporalMeaning.DAILY_DOMINANT, "integer"),
    FieldSpec("daily", "temperature_min", "temperature_2m_min", TemporalMeaning.DAILY_MINIMUM),
    FieldSpec("daily", "temperature_max", "temperature_2m_max", TemporalMeaning.DAILY_MAXIMUM),
    FieldSpec("daily", "apparent_temperature_min", "apparent_temperature_min", TemporalMeaning.DAILY_MINIMUM),
    FieldSpec("daily", "apparent_temperature_max", "apparent_temperature_max", TemporalMeaning.DAILY_MAXIMUM),
    FieldSpec("daily", "sunrise", "sunrise", TemporalMeaning.DAILY_SUN_EVENT, "timestamp"),
    FieldSpec("daily", "sunset", "sunset", TemporalMeaning.DAILY_SUN_EVENT, "timestamp"),
    FieldSpec("daily", "daylight_duration", "daylight_duration", TemporalMeaning.DAILY_DURATION),
    FieldSpec("daily", "sunshine_duration", "sunshine_duration", TemporalMeaning.DAILY_DURATION),
    FieldSpec("daily", "precipitation_sum", "precipitation_sum", TemporalMeaning.DAILY_SUM),
    FieldSpec("daily", "rain_sum", "rain_sum", TemporalMeaning.DAILY_SUM),
    FieldSpec("daily", "showers_sum", "showers_sum", TemporalMeaning.DAILY_SUM),
    FieldSpec("daily", "snowfall_sum", "snowfall_sum", TemporalMeaning.DAILY_SUM),
    FieldSpec("daily", "precipitation_hours", "precipitation_hours", TemporalMeaning.DAILY_DURATION),
    FieldSpec("daily", "precipitation_probability_max", "precipitation_probability_max", TemporalMeaning.DAILY_PROBABILITY_MAXIMUM),
    FieldSpec("daily", "uv_index_max", "uv_index_max", TemporalMeaning.DAILY_INDEX_MAXIMUM),
    FieldSpec("daily", "uv_index_clear_sky_max", "uv_index_clear_sky_max", TemporalMeaning.DAILY_INDEX_MAXIMUM),
    FieldSpec("daily", "wind_speed_max", "wind_speed_10m_max", TemporalMeaning.DAILY_MAXIMUM),
    FieldSpec("daily", "wind_gusts_max", "wind_gusts_10m_max", TemporalMeaning.DAILY_MAXIMUM),
    FieldSpec("daily", "wind_direction_dominant", "wind_direction_10m_dominant", TemporalMeaning.DAILY_DOMINANT),
    FieldSpec("daily", "shortwave_radiation_sum", "shortwave_radiation_sum", TemporalMeaning.DAILY_SUM),
    FieldSpec("daily", "et0_fao_evapotranspiration", "et0_fao_evapotranspiration", TemporalMeaning.DAILY_SUM),
    # 15-minute model variables. Precipitation totals still describe the preceding hour;
    # each value is aligned to the 15-minute timestamp at the end of that interval.
    FieldSpec("minutely_15", "time", "time", TemporalMeaning.TIMESTAMP, "timestamp"),
    FieldSpec("minutely_15", "temperature", "temperature_2m", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "apparent_temperature", "apparent_temperature", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "humidity", "relative_humidity_2m", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "dew_point", "dew_point_2m", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "precipitation", "precipitation", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("minutely_15", "rain", "rain", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("minutely_15", "snowfall", "snowfall", TemporalMeaning.PRECEDING_HOUR_SUM),
    FieldSpec("minutely_15", "snow_depth", "snow_depth", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "freezing_level_height", "freezing_level_height", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "weather_code", "weather_code", TemporalMeaning.INSTANT, "integer"),
    FieldSpec("minutely_15", "cloud_cover", "cloud_cover", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "visibility", "visibility", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "wind_speed", "wind_speed_10m", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "wind_direction", "wind_direction_10m", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "wind_gusts", "wind_gusts_10m", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "cape", "cape", TemporalMeaning.INSTANT),
    FieldSpec("minutely_15", "lightning_potential", "lightning_potential", TemporalMeaning.INSTANT),
)

WEATHER_FIELD_DICTIONARY: Mapping[tuple[str, str], FieldSpec] = MappingProxyType(
    {(spec.group, spec.semantic_name): spec for spec in _SPECS}
)
GROUP_API_FIELDS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    group: tuple(dict.fromkeys(spec.api_field for spec in _SPECS if spec.group == group))
    for group in ("current", "hourly", "daily", "minutely_15")
})

DEFAULT_MAX_ROWS: Mapping[str, int] = MappingProxyType({
    "current": 1,
    "hourly": 25,
    "daily": 7,
    "minutely_15": 96,
})


def _valid_value(value: Any, kind: str) -> bool:
    if kind in {"timestamp", "date"}:
        return isinstance(value, str) and bool(value.strip())
    if kind == "integer":
        return type(value) is int
    return type(value) in (int, float) and math.isfinite(float(value))


def _read_unit(units: Any, field: str) -> str | None:
    if not isinstance(units, Mapping):
        return None
    value = units.get(field)
    if isinstance(value, str):
        clean = " ".join(value.split())
        return clean[:32] or None
    return None


def canonicalize_weather_payload(
    payload: Mapping[str, Any],
    *,
    model_unsupported: frozenset[tuple[str, str]] = frozenset(),
    max_rows: Mapping[str, int] | None = None,
) -> CanonicalWeatherPayload:
    """Map aligned provider arrays to rows, applying each group's cap before allocation."""
    row_limits = dict(DEFAULT_MAX_ROWS)
    if max_rows is not None:
        for group, limit in max_rows.items():
            if group not in GROUP_API_FIELDS:
                raise ValueError(f"Unknown weather group row limit: {group}")
            if type(limit) is not int or limit < 0:
                raise ValueError("Weather group row limits must be non-negative integers.")
            row_limits[group] = limit
    result: dict[str, tuple[Mapping[str, SemanticValue], ...]] = {}
    group_present: dict[str, bool] = {}
    for group, api_fields in GROUP_API_FIELDS.items():
        raw_group = payload.get(group)
        group_present[group] = isinstance(raw_group, Mapping)
        if not isinstance(raw_group, Mapping):
            result[group] = ()
            continue

        timestamp_array = raw_group.get("time")
        if group == "current":
            row_count = 1
        elif isinstance(timestamp_array, list):
            row_count = len(timestamp_array)
        else:
            # Preserve the longest provider array and mark absent time as missing/invalid.
            row_count = max(
                (len(raw_group[field]) for field in api_fields if isinstance(raw_group.get(field), list)),
                default=0,
            )
        row_count = min(row_count, row_limits[group])
        units = payload.get(f"{group}_units")
        rows: list[Mapping[str, SemanticValue]] = []
        specs = tuple(spec for spec in _SPECS if spec.group == group)
        for index in range(row_count):
            row: dict[str, SemanticValue] = {}
            time_value: Any = None
            if group == "current":
                time_value = raw_group.get("time")
            elif isinstance(timestamp_array, list) and index < len(timestamp_array):
                time_value = timestamp_array[index]
            timestamp = time_value if isinstance(time_value, str) else None
            for spec in specs:
                if spec.api_field not in raw_group:
                    row[spec.semantic_name] = SemanticValue(
                        ValueStatus.MISSING, temporal=spec.temporal, timestamp=timestamp,
                    )
                    continue
                raw_value = raw_group.get(spec.api_field)
                if group != "current":
                    if not isinstance(raw_value, list):
                        status = ValueStatus.NULL if raw_value is None else ValueStatus.INVALID
                        row[spec.semantic_name] = SemanticValue(
                            status, temporal=spec.temporal, timestamp=timestamp,
                        )
                        continue
                    if index >= len(raw_value):
                        row[spec.semantic_name] = SemanticValue(
                            ValueStatus.MISSING, temporal=spec.temporal, timestamp=timestamp,
                        )
                        continue
                    raw_value = raw_value[index]
                if raw_value is None:
                    status, value = ValueStatus.NULL, None
                elif _valid_value(raw_value, spec.value_kind):
                    status, value = ValueStatus.VALUE, raw_value
                else:
                    status, value = ValueStatus.INVALID, None
                row[spec.semantic_name] = SemanticValue(
                    status=status,
                    value=value,
                    unit=_read_unit(units, spec.api_field),
                    temporal=spec.temporal,
                    timestamp=timestamp,
                )
            rows.append(MappingProxyType(row))
        result[group] = tuple(rows)
    if model_unsupported:
        mutable = dict(result)
        for group, semantic_name in model_unsupported:
            if (group, semantic_name) not in WEATHER_FIELD_DICTIONARY:
                continue
            rows = list(mutable.get(group, ()))
            if not rows and row_limits[group] > 0:
                rows = [{}]
            for index, row in enumerate(rows):
                replacement = dict(row)
                replacement[semantic_name] = SemanticValue(
                    ValueStatus.MODEL_UNSUPPORTED,
                    temporal=WEATHER_FIELD_DICTIONARY[(group, semantic_name)].temporal,
                )
                rows[index] = MappingProxyType(replacement)
            mutable[group] = tuple(rows)
        result = mutable
    return CanonicalWeatherPayload(MappingProxyType(result), MappingProxyType(group_present))


WMO_DESCRIPTIONS: Mapping[int, tuple[str, str, str]] = MappingProxyType({
    0: ("Clear sky", "Trời quang", "☀️"),
    1: ("Mainly clear", "Ít mây", "🌤️"),
    2: ("Partly cloudy", "Có mây từng đợt", "⛅"),
    3: ("Overcast", "Nhiều mây", "☁️"),
    45: ("Fog", "Sương mù", "🌫️"),
    48: ("Depositing rime fog", "Sương mù đóng băng", "🌫️"),
    51: ("Light drizzle", "Mưa phùn nhẹ", "🌦️"),
    53: ("Moderate drizzle", "Mưa phùn vừa", "🌦️"),
    55: ("Dense drizzle", "Mưa phùn dày", "🌧️"),
    56: ("Light freezing drizzle", "Mưa phùn đóng băng nhẹ", "🌧️"),
    57: ("Dense freezing drizzle", "Mưa phùn đóng băng dày", "🌧️"),
    61: ("Slight rain", "Mưa nhẹ", "🌦️"),
    63: ("Moderate rain", "Mưa vừa", "🌧️"),
    65: ("Heavy rain", "Mưa lớn", "🌧️"),
    66: ("Light freezing rain", "Mưa đóng băng nhẹ", "🌧️"),
    67: ("Heavy freezing rain", "Mưa đóng băng lớn", "🌧️"),
    71: ("Slight snow fall", "Tuyết rơi nhẹ", "🌨️"),
    73: ("Moderate snow fall", "Tuyết rơi vừa", "🌨️"),
    75: ("Heavy snow fall", "Tuyết rơi dày", "❄️"),
    77: ("Snow grains", "Hạt tuyết", "🌨️"),
    80: ("Slight rain showers", "Mưa rào nhẹ", "🌦️"),
    81: ("Moderate rain showers", "Mưa rào vừa", "🌧️"),
    82: ("Violent rain showers", "Mưa rào lớn", "⛈️"),
    85: ("Slight snow showers", "Mưa tuyết nhẹ", "🌨️"),
    86: ("Heavy snow showers", "Mưa tuyết lớn", "❄️"),
    95: ("Thunderstorm", "Dông", "⛈️"),
    96: ("Thunderstorm with slight hail", "Dông có mưa đá nhẹ", "⛈️"),
    99: ("Thunderstorm with heavy hail", "Dông có mưa đá lớn", "⛈️"),
})


def describe_wmo(code: int | None, locale: str = "en") -> tuple[str | None, str | None]:
    if code is None:
        return None, None
    description = WMO_DESCRIPTIONS.get(code)
    if description is None:
        return f"Unknown WMO code ({code})", "❔"
    return (description[1] if locale == "vi" else description[0]), description[2]

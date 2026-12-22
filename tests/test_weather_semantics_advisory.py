from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.features.weather.advisory import (
    AdvisoryCode,
    AdvisoryMessage,
    AdvisoryThresholds,
    Severity,
    get_weather_advisories,
    rule_based_advisories,
)
from app.features.weather.schemas import TemperatureUnit, WeatherCurrent, WeatherDay, WeatherForecast
from app.features.weather.semantics import (
    TemporalMeaning,
    ValueStatus,
    WMO_DESCRIPTIONS,
    WEATHER_FIELD_DICTIONARY,
    canonicalize_weather_payload,
    describe_wmo,
)


NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
EXPECTED_WMO_CODES = {
    0, 1, 2, 3, 45, 48, 51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77,
    80, 81, 82, 85, 86, 95, 96, 99,
}


def current(**overrides) -> WeatherCurrent:
    values = {
        "location_id": "verified",
        "timezone": "UTC",
        "unit": TemperatureUnit.CELSIUS,
        "time": NOW,
        "temperature": 22.0,
        "apparent_temperature": 22.0,
        "humidity": 55.0,
        "wind_speed": 12.0,
        "weather_code": 0,
        "weather_description": "Clear sky",
        "weather_emoji": "☀️",
        "uv_index": 3.0,
        "precipitation": 0.0,
        "pressure": 1010.0,
        "sunrise": None,
        "sunset": None,
        "retrieved_at": NOW,
        "units": (
            ("temperature_2m", "°C"), ("apparent_temperature", "°C"),
            ("relative_humidity_2m", "%"), ("wind_speed_10m", "km/h"),
            ("wind_gusts_10m", "km/h"), ("precipitation", "mm"), ("uv_index", ""),
        ),
        "units_verified": True,
        "wind_gusts": 18.0,
        "is_day": True,
    }
    values.update(overrides)
    return WeatherCurrent(**values)


def day(**overrides) -> WeatherDay:
    values = {
        "date": date(2026, 12, 21),
        "temperature_min": 18.0,
        "temperature_max": 24.0,
        "precipitation_sum": 0.0,
        "uv_index_max": 3.0,
        "weather_code": 0,
        "weather_description": "Clear sky",
        "weather_emoji": "☀️",
        "sunrise": None,
        "sunset": None,
        "precipitation_probability_max": 5.0,
        "wind_speed_max": 18.0,
        "wind_gusts_max": 25.0,
    }
    values.update(overrides)
    return WeatherDay(**values)


def forecast(*days: WeatherDay, units=()) -> WeatherForecast:
    return WeatherForecast(
        "verified", "UTC", TemperatureUnit.CELSIUS, tuple(days), NOW,
        units=tuple(units), units_verified=bool(units),
    )


def test_complete_supported_wmo_table_and_unknown_code_are_preserved():
    assert set(WMO_DESCRIPTIONS) == EXPECTED_WMO_CODES
    assert describe_wmo(0, "en") == ("Clear sky", "☀️")
    assert describe_wmo(0, "vi") == ("Trời quang", "☀️")
    assert describe_wmo(888, "en") == ("Unknown WMO code (888)", "❔")
    assert describe_wmo(None, "en") == (None, None)


def test_semantic_dictionary_exposes_current_hourly_daily_and_minutely_temporal_meaning():
    assert {group for group, _ in WEATHER_FIELD_DICTIONARY} >= {"current", "hourly", "daily", "minutely_15"}
    assert WEATHER_FIELD_DICTIONARY[("current", "temperature")].api_field == "temperature_2m"
    assert WEATHER_FIELD_DICTIONARY[("daily", "precipitation_sum")].temporal == TemporalMeaning.DAILY_SUM
    for group, field in (("current", "precipitation"), ("current", "rain"), ("current", "showers"),
                         ("current", "snowfall"), ("hourly", "precipitation"), ("hourly", "rain"),
                         ("hourly", "showers"), ("hourly", "snowfall"), ("minutely_15", "precipitation"),
                         ("minutely_15", "rain"), ("minutely_15", "snowfall")):
        assert WEATHER_FIELD_DICTIONARY[(group, field)].temporal is TemporalMeaning.PRECEDING_HOUR_SUM
    assert WEATHER_FIELD_DICTIONARY[("hourly", "precipitation_probability")].temporal is TemporalMeaning.PRECEDING_HOUR_PROBABILITY


def test_precipitation_semantics_keep_the_interval_end_timestamp():
    canonical = canonicalize_weather_payload({
        "current": {
            "time": "2026-12-21T11:00", "precipitation": 2.4,
        },
        "hourly": {
            "time": ["2026-12-21T10:00", "2026-12-21T11:00"],
            "precipitation": [0.0, 2.4],
        },
        "minutely_15": {
            "time": ["2026-12-21T10:45", "2026-12-21T11:00"],
            "precipitation": [1.1, 2.4],
        },
    })
    assert canonical.get("current", "precipitation").temporal is TemporalMeaning.PRECEDING_HOUR_SUM
    assert canonical.get("current", "precipitation").timestamp == "2026-12-21T11:00"
    assert canonical.get("hourly", "precipitation", 1).timestamp == "2026-12-21T11:00"
    assert canonical.get("minutely_15", "precipitation", 1).timestamp == "2026-12-21T11:00"


def test_canonical_payload_distinguishes_null_missing_invalid_and_model_unsupported():
    payload = {
        "timezone": "UTC",
        "hourly": {
            "time": ["2026-12-21T10:00", "2026-12-21T10:15", "2026-12-21T10:30"],
            "temperature_2m": [18.5, None, "not-a-number"],
            "relative_humidity_2m": [50],
        },
        "hourly_units": {"temperature_2m": "°C", "relative_humidity_2m": "%"},
    }
    canonical = canonicalize_weather_payload(
        payload,
        model_unsupported=frozenset({("hourly", "uv_index_clear_sky")}),
    )
    assert canonical.get("hourly", "temperature", 0).status is ValueStatus.VALUE
    assert canonical.get("hourly", "temperature", 0).unit == "°C"
    assert canonical.get("hourly", "temperature", 0).timestamp == "2026-12-21T10:00"
    assert canonical.get("hourly", "temperature", 1).status is ValueStatus.NULL
    assert canonical.get("hourly", "temperature", 2).status is ValueStatus.INVALID
    assert canonical.get("hourly", "humidity", 2).status is ValueStatus.MISSING
    assert canonical.get("hourly", "uv_index_clear_sky", 1).status is ValueStatus.MODEL_UNSUPPORTED
    assert canonical.get("hourly", "a-field-not-in-dictionary").status is ValueStatus.MODEL_UNSUPPORTED
    assert canonical.get("current", "temperature").status is ValueStatus.MISSING


def test_canonical_scalar_payload_keeps_null_invalid_and_real_unit_distinct():
    canonical = canonicalize_weather_payload({
        "current": {
            "time": "2026-12-21T10:00", "temperature_2m": None,
            "relative_humidity_2m": True, "wind_speed_10m": 0,
        },
        "current_units": {
            "temperature_2m": "°F", "relative_humidity_2m": "%", "wind_speed_10m": "mph",
        },
    })
    assert canonical.get("current", "temperature").status is ValueStatus.NULL
    assert canonical.get("current", "temperature").unit == "°F"
    assert canonical.get("current", "humidity").status is ValueStatus.INVALID
    assert canonical.get("current", "wind_speed").value == 0
    assert canonical.get("current", "wind_speed").unit == "mph"


def test_daily_array_values_keep_their_timestamp_slot_instead_of_compacting_missing_values():
    canonical = canonicalize_weather_payload({
        "daily": {
            "time": ["2026-12-21", "2026-12-22", "2026-12-23"],
            "temperature_2m_min": [10, None],
            "temperature_2m_max": [20, 21, 22],
        },
        "daily_units": {"temperature_2m_min": "°C", "temperature_2m_max": "°C"},
    })
    assert canonical.row_count("daily") == 3
    assert canonical.get("daily", "temperature_min", 0).value == 10
    assert canonical.get("daily", "temperature_min", 1).status is ValueStatus.NULL
    assert canonical.get("daily", "temperature_min", 2).status is ValueStatus.MISSING
    assert canonical.get("daily", "temperature_max", 2).timestamp == "2026-12-23"


def test_canonicalization_applies_explicit_group_caps_before_materializing_rows():
    daily_times = [f"2026-12-{day:02d}" for day in range(1, 101)]
    hourly_times = [f"2026-12-01T{hour:02d}:00" for hour in range(100)]
    payload = {
        "current": {"time": "2026-12-01T12:00", "temperature_2m": 21},
        "daily": {
            "time": daily_times,
            "temperature_2m_min": list(range(100)),
            "temperature_2m_max": [value + 10 for value in range(100)],
        },
        "hourly": {
            "time": hourly_times,
            "temperature_2m": [18 if index != 2 else None for index in range(100)],
            "weather_code": list(range(100)),
        },
        "minutely_15": {"time": ["2026-12-01T12:00"] * 100},
    }

    canonical = canonicalize_weather_payload(
        payload,
        max_rows={"current": 1, "daily": 3, "hourly": 4, "minutely_15": 0},
    )

    assert canonical.row_count("current") == 1
    assert canonical.row_count("daily") == 3
    assert canonical.row_count("hourly") == 4
    assert canonical.row_count("minutely_15") == 0
    assert canonical.get("daily", "temperature_min", 2).value == 2
    assert canonical.get("daily", "temperature_max", 2).value == 12
    assert canonical.get("hourly", "temperature", 2).status is ValueStatus.NULL
    assert canonical.get("hourly", "weather_code", 3).value == 3


def test_canonicalization_default_and_air_quality_hourly_caps_are_separate():
    payload = {
        "hourly": {"time": [f"2026-12-01T{index:02d}:00" for index in range(100)]},
        "daily": {"time": [f"2026-12-{day:02d}" for day in range(1, 20)]},
    }
    default = canonicalize_weather_payload(payload)
    air_quality = canonicalize_weather_payload(
        payload,
        max_rows={"current": 0, "daily": 0, "hourly": 50, "minutely_15": 0},
    )

    assert default.row_count("hourly") == 25
    assert default.row_count("daily") == 7
    assert air_quality.row_count("hourly") == 50
    assert air_quality.row_count("daily") == 0


def test_advisories_cover_all_condition_codes_with_bilingual_priority_and_two_message_cap():
    thresholds = AdvisoryThresholds(
        rain_probability_percent=30,
        heavy_hourly_precipitation_mm=8,
        extreme_heat_celsius=39,
        high_temperature_celsius=34,
        high_uv_index=7,
        cold_temperature_celsius=12,
        temperature_drop_celsius=7,
        strong_wind_kmh=40,
        strong_gust_kmh=55,
        high_humidity_percent=80,
    )
    hot_storm = current(
        temperature=41,
        humidity=90,
        wind_speed=55,
        wind_gusts=80,
        uv_index=9,
        precipitation=12,
        weather_code=99,
    )
    wet_forecast = forecast(
        day(temperature_min=8, temperature_max=42, precipitation_sum=14,
            precipitation_probability_max=85, weather_code=82, wind_speed_max=75, wind_gusts_max=90),
        units=(
            ("temperature_2m_min", "°C"), ("temperature_2m_max", "°C"),
            ("precipitation_sum", "mm"), ("wind_speed_10m_max", "km/h"),
            ("wind_gusts_10m_max", "km/h"),
        ),
    )
    vi = rule_based_advisories(hot_storm, wet_forecast, locale="vi", thresholds=thresholds)
    en = rule_based_advisories(hot_storm, wet_forecast, locale="en", thresholds=thresholds)
    assert len(vi) == len(en) == 2
    assert [message.code for message in vi] == [AdvisoryCode.HAIL, AdvisoryCode.THUNDERSTORM]
    assert all(message.text and message.severity is Severity.HIGH for message in vi)
    assert [message.code for message in en] == [AdvisoryCode.HAIL, AdvisoryCode.THUNDERSTORM]
    assert "Hail" in en[0].text and "Thunderstorm" in en[1].text


@pytest.mark.parametrize("code,expected", [
    (AdvisoryCode.RAIN_EXPECTED, "RAIN_EXPECTED"),
    (AdvisoryCode.ONGOING, "ONGOING"),
    (AdvisoryCode.HEAVY_RAIN, "HEAVY_RAIN"),
    (AdvisoryCode.THUNDERSTORM, "THUNDERSTORM"),
    (AdvisoryCode.HAIL, "HAIL"),
    (AdvisoryCode.EXTREME_HEAT, "EXTREME_HEAT"),
    (AdvisoryCode.HIGH_TEMPERATURE, "HIGH_TEMPERATURE"),
    (AdvisoryCode.HIGH_UV, "HIGH_UV"),
    (AdvisoryCode.COLD_WEATHER, "COLD_WEATHER"),
    (AdvisoryCode.TEMPERATURE_DROP, "TEMPERATURE_DROP"),
    (AdvisoryCode.STRONG_WIND, "STRONG_WIND"),
    (AdvisoryCode.STRONG_WIND_GUSTS, "STRONG_WIND_GUSTS"),
    (AdvisoryCode.FOG, "FOG"),
    (AdvisoryCode.SNOW, "SNOW"),
    (AdvisoryCode.FREEZING_CONDITIONS, "FREEZING_CONDITIONS"),
    (AdvisoryCode.HIGH_HUMIDITY, "HIGH_HUMIDITY"),
    (AdvisoryCode.PLEASANT_WEATHER, "PLEASANT_WEATHER"),
    (AdvisoryCode.CLEAR_NIGHT, "CLEAR_NIGHT"),
    (AdvisoryCode.INSUFFICIENT_DATA, "INSUFFICIENT_DATA"),
])
def test_advisory_rule_names_are_the_requested_canonical_codes(code, expected):
    assert code.value == expected


@pytest.mark.parametrize("code", [95, 96, 99])
def test_thunderstorm_and_hail_conditions_are_detected_from_wmo(code):
    results = rule_based_advisories(current(weather_code=code), locale="en")
    found = {item.code for item in results}
    assert AdvisoryCode.THUNDERSTORM in found
    if code in {96, 99}:
        assert AdvisoryCode.HAIL in found


def test_rule_fallback_covers_rain_heat_cold_wind_fog_snow_freezing_humidity_and_night():
    cases = (
        (current(temperature=41, is_day=False, weather_code=0), AdvisoryCode.EXTREME_HEAT),
        (current(temperature=36), AdvisoryCode.HIGH_TEMPERATURE),
        (current(uv_index=9), AdvisoryCode.HIGH_UV),
        (current(temperature=4), AdvisoryCode.COLD_WEATHER),
        (current(temperature=22), AdvisoryCode.TEMPERATURE_DROP, forecast(day(temperature_min=10))),
        (current(wind_speed=70), AdvisoryCode.STRONG_WIND),
        (current(wind_gusts=85), AdvisoryCode.STRONG_WIND_GUSTS),
        (current(weather_code=45), AdvisoryCode.FOG),
        (current(weather_code=75), AdvisoryCode.SNOW),
        (current(weather_code=66), AdvisoryCode.FREEZING_CONDITIONS),
        (current(humidity=90), AdvisoryCode.HIGH_HUMIDITY),
        (current(is_day=False, weather_code=0), AdvisoryCode.CLEAR_NIGHT),
        (current(), AdvisoryCode.PLEASANT_WEATHER),
    )
    for case in cases:
        current_value, expected = case[0], case[1]
        forecast_value = case[2] if len(case) > 2 else None
        assert expected in {item.code for item in rule_based_advisories(current_value, forecast_value)}

    forecast_rain = forecast(day(precipitation_probability_max=70))
    assert AdvisoryCode.RAIN_EXPECTED in {
        item.code for item in rule_based_advisories(current(temperature=32), forecast_rain)
    }
    empty = current(
        temperature=None, apparent_temperature=None, humidity=None, wind_speed=None,
        weather_code=None, uv_index=None, precipitation=None, wind_gusts=None,
    )
    assert rule_based_advisories(empty) == (
        rule_based_advisories(empty)[0],
    )
    assert rule_based_advisories(empty)[0].code is AdvisoryCode.INSUFFICIENT_DATA


@pytest.mark.parametrize(
    ("weather_overrides", "expected_code", "expected_severity"),
    (
        ({"weather_code": 95}, AdvisoryCode.THUNDERSTORM, Severity.HIGH),
        ({"temperature": 36}, AdvisoryCode.HIGH_TEMPERATURE, Severity.MODERATE),
        ({"humidity": 90}, AdvisoryCode.HIGH_HUMIDITY, Severity.LOW),
    ),
)
def test_rule_fallback_emits_all_three_advisory_severity_tiers(
    weather_overrides, expected_code, expected_severity
):
    advisories = rule_based_advisories(current(**weather_overrides), locale="en")

    matching = next(message for message in advisories if message.code is expected_code)
    assert matching.severity is expected_severity
    assert matching.text


def test_rule_conditions_do_not_compare_values_without_known_units():
    unsupported_units = current(units=(), wind_speed=200, wind_gusts=300, precipitation=30)
    codes = {item.code for item in rule_based_advisories(unsupported_units)}
    assert AdvisoryCode.STRONG_WIND not in codes
    assert AdvisoryCode.STRONG_WIND_GUSTS not in codes
    assert AdvisoryCode.HEAVY_RAIN not in codes


@pytest.mark.asyncio
async def test_optional_advisor_is_bounded_and_rule_fallback_survives_advisor_failure():
    fallback = rule_based_advisories(current(weather_code=95), locale="en")

    async def failing(*_args):
        raise RuntimeError("provider should not break deterministic fallback")

    assert await get_weather_advisories(current(weather_code=95), None, locale="en", advisor=failing) == fallback

    async def empty(*_args):
        return ()

    assert await get_weather_advisories(current(weather_code=95), None, locale="en", advisor=empty) == fallback

    async def proposed(*_args):
        return tuple(
            AdvisoryMessage(AdvisoryCode.HIGH_UV, Severity.MODERATE, index, f"message {index}")
            for index in range(5)
        )

    assert len(await get_weather_advisories(current(), None, locale="en", advisor=proposed)) == 2

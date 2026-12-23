from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import httpx
from google.genai import types as genai_types

from app.core.gemini_routing import GeminiRoutingService, RoutingDecision
from app.features.weather.advisory import (
    AdvisoryCode,
    AdvisoryMessage,
    Severity,
    rule_based_advisories,
)
from app.features.weather.commands import _send_weather
from app.features.weather.gemini_advisor import (
    ADVISORY_REQUEST_TIMEOUT_SECONDS,
    ADVISORY_SYSTEM_INSTRUCTION,
    ADVISORY_CACHE_TTL_SECONDS,
    GeminiWeatherAdvisor,
    _ADVISORY_SCHEMA,
    advisory_validation_failure_code,
    _semantic_payload,
    _field_metadata,
    validate_ai_advisory,
)
from app.features.weather.schemas import (
    TemperatureUnit,
    WeatherCurrent,
    WeatherDay,
    WeatherForecast,
    WeatherHour,
    WeatherLocation,
)


NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
LOCATION = WeatherLocation(
    "opaque-1", "Ho Chi Minh City", "Ho Chi Minh", "Vietnam", 10.8, 106.7, "Asia/Ho_Chi_Minh",
)


def current(**overrides):
    values = {
        "location_id": LOCATION.location_id,
        "timezone": LOCATION.timezone,
        "unit": TemperatureUnit.CELSIUS,
        "time": NOW,
        "temperature": 36.0,
        "apparent_temperature": 38.0,
        "humidity": 71,
        "wind_speed": 12.0,
        "weather_code": 2,
        "weather_description": "Partly cloudy",
        "weather_emoji": "🌤️",
        "uv_index": 8.2,
        "precipitation": 0.0,
        "pressure": 1010.0,
        "sunrise": None,
        "sunset": None,
        "retrieved_at": NOW,
        "source": "Open-Meteo",
        "units": (
            ("temperature_2m", "°C"), ("apparent_temperature", "°C"),
            ("relative_humidity_2m", "%"), ("wind_speed_10m", "km/h"),
            ("wind_gusts_10m", "km/h"), ("weather_code", "wmo code"),
            ("uv_index", ""), ("precipitation", "mm"),
        ),
        "units_verified": True,
        "wind_gusts": 20.0,
        "is_day": True,
    }
    values.update(overrides)
    return WeatherCurrent(**values)


def model_response(text: str):
    return SimpleNamespace(
        text=text,
        function_calls=[],
        prompt_feedback=None,
        candidates=[SimpleNamespace(
            finish_reason=SimpleNamespace(name="STOP"),
            content=SimpleNamespace(parts=[SimpleNamespace(text=text, function_call=None)]),
        )],
    )


def sdk_mixed_response(text: str):
    return genai_types.GenerateContentResponse(candidates=[genai_types.Candidate(
        finish_reason=genai_types.FinishReason.STOP,
        content=genai_types.Content(role="model", parts=[
            genai_types.Part(text=text),
            genai_types.Part(
                function_call=genai_types.FunctionCall(name="unexpected_tool", args={}, id="weather-call"),
                thought_signature=b"opaque-weather-signature",
            ),
        ]),
    )])


def make_router(response):
    gateway_models = SimpleNamespace(generate_content=AsyncMock(return_value=response))
    direct_models = SimpleNamespace(generate_content=AsyncMock(return_value=model_response("direct")))
    router = GeminiRoutingService(
        SimpleNamespace(aio=SimpleNamespace(models=gateway_models)),
        SimpleNamespace(aio=SimpleNamespace(models=direct_models)),
        gateway_url="https://gateway.invalid/v1/project/name",
    )
    return router, gateway_models, direct_models


def answer_for(
    advisory=None,
    *,
    fields=None,
    refs=("current.temperature", "current.uv_index"),
    language="vi",
    severity="moderate",
    tags=("heat", "uv"),
    evidence_overrides=None,
):
    if advisory is None:
        advisory = (
            "Nắng nóng và chỉ số UV cao hôm nay; hãy ưu tiên bóng râm."
            if language == "vi" else
            "Hot conditions and a high UV index are present today; prefer shade."
        )
    if fields is None:
        _payload, fields = _semantic_payload(current(), None, locale=language, location=LOCATION)
    evidence = []
    for ref in refs:
        value, unit, timestamp = fields[ref]
        value_kind, meaning = _field_metadata(ref, value)
        evidence.append({
            "field": ref,
            "value": str(value),
            "value_kind": value_kind,
            "meaning": meaning,
            "unit": unit or "",
            "timestamp": timestamp,
        })
    if evidence_overrides:
        evidence[0].update(evidence_overrides)
    return json.dumps({
        "language": language,
        "advisory": advisory,
        "severity": severity,
        "condition_tags": list(tags),
        "evidence": evidence,
    })


def test_semantic_payload_uses_verified_location_raw_values_units_and_timestamps_not_primary_classification():
    payload, evidence = _semantic_payload(current(), None, locale="vi", location=LOCATION)

    assert payload["verified_location"] == {
        "name": "Ho Chi Minh City",
        "admin": "Ho Chi Minh",
        "country": "Vietnam",
        "timezone": "Asia/Ho_Chi_Minh",
        "retrieved_at": NOW.isoformat(),
    }
    assert payload["language"] == "vi"
    assert "current.temperature" in evidence
    assert evidence["current.temperature"] == (36.0, "°C", NOW.isoformat())
    assert any(row["field"] == "current.weather_description" and row["value"] == "Partly cloudy" for row in payload["fields"])
    assert "primary_condition" not in payload


def test_structured_advisory_uses_gemini_written_prose_and_exact_citations():
    _payload, fields = _semantic_payload(current(), None, locale="vi", location=LOCATION)
    result = validate_ai_advisory(
        answer_for("Trời nóng và chỉ số UV cao; nên ưu tiên bóng râm."), locale="vi", fields=fields,
    )
    assert len(result) == 1
    assert result[0].code is AdvisoryCode.HIGH_TEMPERATURE
    assert result[0].text == "Trời nóng và chỉ số UV cao; nên ưu tiên bóng râm."
    assert "nóng; cân nhắc" not in result[0].text

    for invalid in (
        answer_for("High temperature and UV are present.", language="vi"),
        answer_for(evidence_overrides={"value": "35.0"}),
        answer_for(evidence_overrides={"unit": "°F"}),
        answer_for(evidence_overrides={"timestamp": "2026-12-20T12:00:00+00:00"}),
        answer_for(evidence_overrides={"field": "current.unverified"}),
        answer_for(severity="urgent"),
        "not json",
    ):
        with pytest.raises((ValueError, json.JSONDecodeError)):
            validate_ai_advisory(invalid, locale="vi", fields=fields)


def test_wrong_field_or_forecast_time_cannot_borrow_support_from_another_row():
    forecast = WeatherForecast(
        LOCATION.location_id,
        LOCATION.timezone,
        TemperatureUnit.CELSIUS,
        (WeatherDay(
            date=NOW.date(), temperature_min=22, temperature_max=30,
            precipitation_sum=0, uv_index_max=4, weather_code=2,
            weather_description="Partly cloudy", weather_emoji="🌤️",
            sunrise=None, sunset=None, precipitation_probability_max=10,
        ),),
        NOW,
        units=(("temperature_2m_max", "°C"), ("uv_index_max", "")),
    )
    _payload, fields = _semantic_payload(current(), forecast, locale="vi", location=LOCATION)
    unrelated = answer_for(
        "Chỉ số UV cao hôm nay.", fields=fields,
        refs=("forecast.day[0].temperature_max",), tags=("uv",),
    )
    wrong_index = answer_for(
        "Nhiệt độ tối đa trong dự báo là 30°C.", fields=fields,
        refs=("forecast.day[0].temperature_max",), tags=("heat",),
        evidence_overrides={"timestamp": "2026-12-22"},
    )
    for raw in (unrelated, wrong_index):
        with pytest.raises(ValueError):
            validate_ai_advisory(raw, locale="vi", fields=fields)


@pytest.mark.parametrize("claim", [
    "Nhiệt độ sẽ lên 99°C hôm nay.",
    "Mưa sẽ đến vào ngày 2026-12-22.",
    "AQI hiện là 20.",
    "AQI is 20 today.",
    "Có cảnh báo chính thức và người dân cần sơ tán.",
    "An official weather warning was issued; take shelter.",
])
def test_unsupported_numeric_time_aqi_and_official_warning_claims_are_rejected(claim):
    _payload, fields = _semantic_payload(current(), None, locale="vi", location=LOCATION)
    with pytest.raises(ValueError):
        validate_ai_advisory(answer_for(claim), locale="vi", fields=fields)


def test_numeric_claims_accept_only_source_equivalent_rounding_and_unit_conversions():
    _payload, fields = _semantic_payload(current(), None, locale="en", location=LOCATION)

    rounded_and_converted = validate_ai_advisory(
        answer_for("It is hot at 97°F, with UV around 8.", language="en"), locale="en", fields=fields,
    )
    assert rounded_and_converted[0].text == "It is hot at 97°F, with UV around 8."

    wind_fields = {"current.wind_speed": fields["current.wind_speed"]}
    converted_speed = validate_ai_advisory(
        answer_for(
            "Wind is 7.5 mph.", fields=wind_fields, refs=("current.wind_speed",),
            language="en", tags=("wind",), severity="low",
        ),
        locale="en", fields=wind_fields,
    )
    assert converted_speed[0].text == "Wind is 7.5 mph."

    with pytest.raises(ValueError) as unsupported_numeric:
        validate_ai_advisory(
            answer_for("It is hot at 99°C, with UV around 8.", language="en"), locale="en", fields=fields,
        )
    assert advisory_validation_failure_code(unsupported_numeric.value) == "unsupported_measurement_claim"

    for claim in (
        "It is hot at 36°F, with UV around 8.",
        "It is hot at 36 mm, with UV around 8.",
    ):
        with pytest.raises(ValueError):
            validate_ai_advisory(answer_for(claim, language="en"), locale="en", fields=fields)


@pytest.mark.asyncio
async def test_weather_advisor_accepts_grounded_conversion_without_consulting_mongo_rules():
    advisory_text = "It is hot at 97°F, and sun protection is sensible."
    router, gateway, direct = make_router(model_response(answer_for(advisory_text, language="en")))
    rules = SimpleNamespace(resolve=AsyncMock(return_value=None))
    advisor = GeminiWeatherAdvisor(router, lambda: "model-a", rule_repository=rules)

    result = await advisor.advise(current(), None, "en", location=LOCATION)

    assert result[0].source == "gemini"
    assert result[0].text == advisory_text
    assert gateway.generate_content.await_count == 1
    direct.generate_content.assert_not_awaited()
    rules.resolve.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
async def test_weather_advisor_reads_mixed_sdk_parts_without_emitting_text_warning(caplog):
    advisory_text = "It is hot at 97°F, and sun protection is sensible."
    sdk_result = sdk_mixed_response(answer_for(advisory_text, language="en"))
    router, gateway, direct = make_router(sdk_result)
    advisor = GeminiWeatherAdvisor(router, lambda: "model-a")
    warning = (
        "Warning: there are non-text parts in the response: ['function_call'], returning concatenated text result. "
        "Check the full candidates.content.parts accessor to get the full model response."
    )

    with caplog.at_level("WARNING"):
        result = await advisor.advise(current(), None, "en", location=LOCATION)

    assert result[0].source == "gemini"
    assert result[0].text == advisory_text
    assert warning not in caplog.text
    assert "opaque-weather-signature" not in caplog.text
    direct.generate_content.assert_not_awaited()
    await router.close()


def test_recommendations_and_combined_conditions_need_matching_verified_data():
    _payload, full_fields = _semantic_payload(current(), None, locale="en", location=LOCATION)
    uv_fields = {"current.uv_index": full_fields["current.uv_index"]}
    uv_advisory = validate_ai_advisory(
        answer_for(
            "UV is high today; sunscreen and shade are sensible.", fields=uv_fields,
            refs=("current.uv_index",), language="en", tags=("uv",), severity="moderate",
        ),
        locale="en", fields=uv_fields,
    )
    assert uv_advisory[0].condition_tags == ("uv",)
    localized_uv = validate_ai_advisory(
        answer_for(
            "Hãy dùng kem chống nắng và tìm bóng râm.", fields=uv_fields,
            refs=("current.uv_index",), language="vi", tags=("uv",), severity="moderate",
        ),
        locale="vi", fields=uv_fields,
    )
    assert localized_uv[0].text == "Hãy dùng kem chống nắng và tìm bóng râm."

    hourly = _hour(0, NOW + timedelta(hours=1), precipitation_probability=20.0)
    current_with_probability = current(
        hourly=(hourly,),
        hourly_units=(("precipitation_probability", "%"),),
        hourly_units_verified=True,
    )
    _payload, rain_fields = _semantic_payload(current_with_probability, None, locale="en", location=LOCATION)
    rain_ref = "current.hour[0].precipitation_probability"
    probabilistic_advisory = validate_ai_advisory(
        answer_for(
            "Rain is possible, so an umbrella may be handy.", fields=rain_fields, refs=(rain_ref,),
            language="en", tags=("rain",), severity="low",
        ),
        locale="en", fields=rain_fields,
    )
    assert probabilistic_advisory[0].condition_tags == ("rain",)

    hot_humid_fields = {
        "current.temperature": full_fields["current.temperature"],
        "current.humidity": full_fields["current.humidity"],
    }
    combined_advisory = validate_ai_advisory(
        answer_for(
            "Hot and humid conditions may feel uncomfortable; pace yourself and drink water.",
            fields=hot_humid_fields, refs=("current.temperature", "current.humidity"),
            language="en", tags=("heat", "humidity"), severity="moderate",
        ),
        locale="en", fields=hot_humid_fields,
    )
    assert set(combined_advisory[0].condition_tags) == {"heat", "humidity"}

    gust_fields = {"current.wind_gusts": _semantic_payload(
        current(wind_gusts=75.0), None, locale="en", location=LOCATION,
    )[1]["current.wind_gusts"]}
    wind_advisory = validate_ai_advisory(
        answer_for(
            "Gusts are strong, so secure loose outdoor items.", fields=gust_fields,
            refs=("current.wind_gusts",), language="en", tags=("wind",), severity="moderate",
        ),
        locale="en", fields=gust_fields,
    )
    assert wind_advisory[0].condition_tags == ("wind",)

    unsupported_cases = (
        (answer_for(
            "Rain is possible; an umbrella may be handy.", fields=full_fields,
            refs=("current.temperature", "current.uv_index"), language="en", tags=("rain",), severity="low",
        ), full_fields),
        (answer_for(
            "Rain is certain; bring an umbrella.", fields=rain_fields, refs=(rain_ref,),
            language="en", tags=("rain",), severity="low",
        ), rain_fields),
        (answer_for(
            "Humidity is high today.", fields={"current.humidity": hot_humid_fields["current.humidity"]},
            refs=("current.humidity",), language="en", tags=("humidity",), severity="low",
        ), {"current.humidity": hot_humid_fields["current.humidity"]}),
        (answer_for(
            "Gusts are strong, so secure loose outdoor items.",
            fields={"current.wind_gusts": full_fields["current.wind_gusts"]},
            refs=("current.wind_gusts",), language="en", tags=("wind",), severity="moderate",
        ), {"current.wind_gusts": full_fields["current.wind_gusts"]}),
        (answer_for(
            "Hot and humid conditions may feel uncomfortable; pace yourself and drink water.",
            fields={"current.temperature": hot_humid_fields["current.temperature"]},
            refs=("current.temperature",), language="en", tags=("heat", "humidity"), severity="moderate",
        ), {"current.temperature": hot_humid_fields["current.temperature"]}),
    )
    for raw, cited_fields in unsupported_cases:
        with pytest.raises(ValueError):
            validate_ai_advisory(raw, locale="en", fields=cited_fields)


def test_failure_diagnostics_distinguish_claim_and_time_rejections_without_payload_values():
    claim_error = ValueError("advisory rain claim is not supported by its cited field and time")
    time_error = ValueError("advisory contains an unprovided date")

    assert advisory_validation_failure_code(claim_error) == "unsupported_claim"
    assert advisory_validation_failure_code(time_error) == "unsupported_time_reference"
    assert advisory_validation_failure_code(ValueError("condition tag is unsupported")) == "unsupported_condition_tag"


@pytest.mark.parametrize("raw", [
    "",
    answer_for(""),
    answer_for("x" * 1001),
    answer_for("Nắng nóng\u0007 hôm nay."),
])
def test_empty_oversized_and_control_character_advisories_are_invalid(raw):
    _payload, fields = _semantic_payload(current(), None, locale="vi", location=LOCATION)
    with pytest.raises((ValueError, json.JSONDecodeError)):
        validate_ai_advisory(raw, locale="vi", fields=fields)


def test_known_high_risk_wmo_and_unknown_code_handling_are_conservative():
    known = current(weather_code=95, weather_description="Thunderstorm")
    _payload, fields = _semantic_payload(known, None, locale="en", location=LOCATION)
    result = validate_ai_advisory(
        answer_for("Thunderstorm conditions are present.", fields=fields,
                   refs=("current.weather_code",), language="en", tags=("thunderstorm",), severity="high"),
        locale="en", fields=fields,
    )
    assert result[0].text == "Thunderstorm conditions are present."
    assert result[0].severity.value == "high"

    unknown = current(weather_code=137, weather_description="Unknown WMO code (137)")
    _payload, unknown_fields = _semantic_payload(unknown, None, locale="en", location=LOCATION)
    raw = answer_for("Thunderstorm conditions are present.", fields=unknown_fields,
                     refs=("current.weather_code",), language="en", tags=("thunderstorm",), severity="high")
    with pytest.raises(ValueError):
        validate_ai_advisory(raw, locale="en", fields=unknown_fields)


def test_prompt_requests_natural_analysis_and_explicitly_limits_claims_to_real_hourly_rows():
    payload, _fields = _semantic_payload(current(), None, locale="vi", location=LOCATION)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    assert "write the complete advisory" in ADVISORY_SYSTEM_INSTRUCTION.casefold()
    assert "do not select" in ADVISORY_SYSTEM_INSTRUCTION.casefold()
    assert "codes from" not in ADVISORY_SYSTEM_INSTRUCTION.casefold()
    assert "template" in ADVISORY_SYSTEM_INSTRUCTION.casefold()
    assert "1h, 3h, 6h" in ADVISORY_SYSTEM_INSTRUCTION
    assert "hourly" not in encoded  # no forecast rows were provided to this DTO
    assert "primary_condition" not in encoded


def test_ai_advisory_validator_rejects_unavailable_short_term_window_claims():
    _payload, fields = _semantic_payload(current(), None, locale="en", location=LOCATION)

    with pytest.raises(ValueError, match="unavailable hourly window"):
        validate_ai_advisory(
            answer_for("The next hour seems relevant.", language="en"),
            locale="en",
            fields=fields,
            hourly_windows={},
        )


def _hour(index: int, at: datetime, **overrides) -> WeatherHour:
    values = {
        "index": index,
        "time": at,
        "temperature": 20.0 + index,
        "apparent_temperature": 21.0 + index,
        "humidity": 50.0,
        "precipitation_probability": 10.0,
        "precipitation": 0.0,
        "weather_code": 0,
        "wind_speed": 8.0,
        "wind_gusts": 12.0,
        "uv_index": 3.0,
    }
    values.update(overrides)
    return WeatherHour(**values)


def test_forecast_context_selects_real_1h_3h_6h_and_remaining_local_day_rows_only():
    reference = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    times = (reference, *(reference + timedelta(hours=hour) for hour in (1, 2, 3, 4, 5, 6, 11, 12)),
             reference + timedelta(days=1))
    forecast = WeatherForecast(
        LOCATION.location_id,
        "UTC",
        TemperatureUnit.CELSIUS,
        (),
        NOW,
        hourly=tuple(_hour(index, at) for index, at in enumerate(times)),
        hourly_units=(
            ("temperature_2m", "°C"), ("apparent_temperature", "°C"),
            ("relative_humidity_2m", "%"), ("precipitation_probability", "%"),
            ("precipitation", "mm"), ("weather_code", "wmo code"),
            ("wind_speed_10m", "km/h"), ("wind_gusts_10m", "km/h"), ("uv_index", "index"),
        ),
        hourly_units_verified=True,
        reference_time=reference,
    )

    payload, evidence = _semantic_payload(None, forecast, locale="en", location=LOCATION)
    windows = payload["hourly_windows"]

    assert windows["next_1h"] == [1]
    assert windows["next_3h"] == [1, 2, 3]
    assert windows["next_6h"] == [1, 2, 3, 4, 5, 6]
    assert windows["remaining_local_day"] == [1, 2, 3, 4, 5, 6, 7]
    row_indices = [row["index"] for row in payload["hourly"]["rows"]]
    assert row_indices == [1, 2, 3, 4, 5, 6, 7]
    assert "forecast.hour[0].temperature" not in evidence
    assert evidence["forecast.hour[1].temperature"] == (21.0, "°C", "2026-12-21T13:00:00+00:00")
    assert "forecast.hour[9].temperature" not in evidence  # tomorrow is not remaining local day
    assert payload["hourly"]["weather_code_meanings"]["1"] == "Clear sky"
    assert payload["hourly"]["units"]["temperature"] == "°C"


def test_hourly_payload_uses_only_currently_available_rows_and_distinguishes_missing_null():
    reference = NOW
    rows = (
        _hour(0, reference + timedelta(hours=2), temperature=None, null_fields=("temperature",)),
        _hour(1, reference + timedelta(hours=3), precipitation=None, missing_fields=("precipitation",)),
    )
    current_data = current(time=reference, hourly=rows, hourly_units=(("temperature_2m", "°C"),))
    payload, fields = _semantic_payload(current_data, None, locale="en", location=LOCATION)

    assert payload["hourly_windows"] == {"next_3h": [0, 1], "next_6h": [0, 1], "remaining_local_day": [0, 1]}
    assert payload["hourly"]["rows"][0]["status"][0] == "n"
    assert payload["hourly"]["rows"][1]["status"][4] == "m"
    assert "current.hour[0].temperature" not in fields
    assert "current.hour[1].precipitation" not in fields

    no_reference = current(time=None, hourly=rows, hourly_units=(("temperature_2m", "°C"),))
    no_payload, no_fields = _semantic_payload(no_reference, None, locale="en", location=LOCATION)
    assert "hourly" not in no_payload
    assert not any(".hour[" in field for field in no_fields)


def test_forecast_context_contains_only_available_daily_dates_and_not_unprovided_hourly_slots():
    days = tuple(WeatherDay(
        date=NOW.date().fromordinal(NOW.date().toordinal() + offset),
        temperature_min=20 + offset,
        temperature_max=29 + offset,
        precipitation_sum=0,
        uv_index_max=5,
        weather_code=2,
        weather_description="Partly cloudy",
        weather_emoji="🌤️",
        sunrise=None,
        sunset=None,
        precipitation_probability_max=10,
    ) for offset in range(3))
    forecast = WeatherForecast(
        LOCATION.location_id, LOCATION.timezone, TemperatureUnit.CELSIUS, days, NOW,
        units=(("temperature_2m_min", "°C"), ("temperature_2m_max", "°C")),
    )
    payload, fields = _semantic_payload(None, forecast, locale="en", location=LOCATION)

    assert payload["forecast_days"] == 3
    assert [fields[f"forecast.day[{index}].temperature_max"][2] for index in range(3)] == [
        days[index].date.isoformat() for index in range(3)
    ]
    assert all("hour" not in row["field"] for row in payload["fields"])
    assert not any(key.startswith("forecast.hour") for key in fields)


@pytest.mark.asyncio
async def test_weather_advisor_checks_availability_on_each_call_and_cache_is_bounded(monkeypatch):
    router, gateway, direct = make_router(model_response(answer_for("Hôm nay nóng rõ rệt; chỉ số UV cũng cao.")))
    probe = AsyncMock(return_value=True)
    router._probe = probe
    original_check = router.availability_check
    checks = []

    async def count_check(model, *, cached=False):
        checks.append((model, cached))
        return await original_check(model, cached=cached)

    monkeypatch.setattr(router, "availability_check", count_check)
    advisor = GeminiWeatherAdvisor(router, lambda: "model-a")

    first = await advisor.advise(current(), None, "vi", location=LOCATION)
    second = await advisor.advise(current(), None, "vi", location=LOCATION)

    assert first == second
    assert first[0].text == "Hôm nay nóng rõ rệt; chỉ số UV cũng cao."
    assert len(checks) == 2 and checks[0][1] is False and checks[1][1] is True
    assert gateway.generate_content.await_count == 1
    direct.generate_content.assert_not_awaited()
    assert router.state.last_advisory_outcome == "cached_success"
    assert (await router.availability_check("model-a")).last_advisory_outcome == "cached_success"
    probe.assert_not_awaited()
    assert ADVISORY_CACHE_TTL_SECONDS == 600
    await router.close()


@pytest.mark.asyncio
async def test_weather_advisory_cache_isolated_by_location_language_data_and_model():
    router, gateway, _ = make_router(model_response(answer_for()))
    model = ["model-a"]
    advisor = GeminiWeatherAdvisor(router, lambda: model[0])

    await advisor.advise(current(), None, "vi", location=LOCATION)
    await advisor.advise(current(), None, "en", location=LOCATION)
    await advisor.advise(current(temperature=37.0), None, "vi", location=LOCATION)
    other_location = WeatherLocation("opaque-2", "Hanoi", "Hanoi", "Vietnam", 21.0, 105.8, "Asia/Ho_Chi_Minh")
    await advisor.advise(current(), None, "vi", location=other_location)
    model[0] = "model-b"
    await advisor.advise(current(), None, "vi", location=LOCATION)

    assert gateway.generate_content.await_count == 5
    await router.close()


@pytest.mark.asyncio
async def test_failed_or_invalid_ai_uses_local_bilingual_fallback_with_one_request_only(caplog):
    caplog.set_level(logging.INFO)
    invalid = model_response(answer_for(evidence_overrides={"value": "35.0"}))
    router, gateway, direct = make_router(invalid)
    advisor = GeminiWeatherAdvisor(router, lambda: "model-a")

    vi = await advisor.advise(current(), None, "vi", location=LOCATION)
    en = await advisor.advise(current(), None, "en", location=LOCATION)

    assert vi == rule_based_advisories(current(), locale="vi")
    assert en == rule_based_advisories(current(), locale="en")
    assert gateway.generate_content.await_count == 2
    assert "stage=validation failure_code=evidence_mismatch" in caplog.text
    assert "stage=generation failure_code" not in caplog.text
    direct.generate_content.assert_not_awaited()
    assert router.state.last_advisory_outcome == "validation_fallback"
    assert router.state.gateway_transport.state == "closed"
    await router.close()


@pytest.mark.asyncio
async def test_advisory_source_order_is_gemini_then_mongodb_then_emergency():
    class Rules:
        def __init__(self, result):
            self.result = result
            self.calls = 0

        async def resolve(self, *_args, **_kwargs):
            self.calls += 1
            return self.result

    configured = AdvisoryMessage(
        AdvisoryCode.HIGH_TEMPERATURE, Severity.MODERATE, 76, "Admin-reviewed hot-weather note.",
        language="en", emoji="🌡️", source="mongodb", rule_id="HIGH_TEMPERATURE",
        condition_tags=("heat",),
    )

    good_router, _, _ = make_router(model_response(answer_for(language="en")))
    rules = Rules((configured,))
    good_advisor = GeminiWeatherAdvisor(good_router, lambda: "model-a", rule_repository=rules)
    ai = await good_advisor.advise(current(), None, "en", location=LOCATION)
    assert ai[0].source == "gemini"
    assert rules.calls == 0
    await good_router.close()

    invalid = model_response(answer_for(language="en", evidence_overrides={"value": "999"}))
    mongo_router, _, _ = make_router(invalid)
    mongo_advisor = GeminiWeatherAdvisor(mongo_router, lambda: "model-a", rule_repository=rules)
    mongo = await mongo_advisor.advise(current(temperature=37.0), None, "en", location=LOCATION)
    assert mongo == (configured,)
    assert mongo[0].source == "mongodb"
    assert rules.calls == 1
    await mongo_router.close()

    missing_rules = Rules(None)
    emergency_router, _, _ = make_router(invalid)
    emergency_advisor = GeminiWeatherAdvisor(
        emergency_router, lambda: "model-a", rule_repository=missing_rules,
    )
    emergency = await emergency_advisor.advise(current(temperature=38.0), None, "en", location=LOCATION)
    assert emergency
    assert emergency[0].source == "emergency"
    assert missing_rules.calls == 1
    await emergency_router.close()


def test_evidence_mismatch_has_a_safe_specific_diagnostic_code():
    mismatch = ValueError("evidence field, value kind, meaning, unit, or timestamp differs from source")
    assert advisory_validation_failure_code(mismatch) == "evidence_mismatch"
    assert advisory_validation_failure_code(ValueError("condition tag is unsupported")) == "unsupported_condition_tag"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    answer_for("AQI is 20 today.", language="en", tags=("temperature",)),
    answer_for("An official weather warning was issued.", language="en", tags=("temperature",)),
    answer_for("x" * 1001),
    answer_for(""),
    answer_for("High temperatures are expected.", language="en", tags=("heat",)),
])
async def test_invalid_language_or_unverified_material_claims_fall_back_without_regeneration(raw):
    router, gateway, direct = make_router(model_response(raw))
    advisor = GeminiWeatherAdvisor(router, lambda: "model-a")

    result = await advisor.advise(current(), None, "vi", location=LOCATION)

    assert result == rule_based_advisories(current(), locale="vi")
    assert gateway.generate_content.await_count == 1
    direct.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
async def test_weather_advisory_uses_at_most_one_gateway_and_one_direct_request():
    router, gateway, direct = make_router(model_response("unused"))
    gateway.generate_content.side_effect = httpx.ConnectError("gateway connection refused")
    direct.generate_content.return_value = model_response(answer_for())
    advisor = GeminiWeatherAdvisor(router, lambda: "same-model")

    result = await advisor.advise(current(), None, "vi", location=LOCATION)

    assert result[0].text == "Nắng nóng và chỉ số UV cao hôm nay; hãy ưu tiên bóng râm."
    gateway.generate_content.assert_awaited_once()
    direct.generate_content.assert_awaited_once()
    assert direct.generate_content.await_args.kwargs["model"] == gateway.generate_content.await_args.kwargs["model"]
    assert direct.generate_content.await_args.kwargs["contents"] == gateway.generate_content.await_args.kwargs["contents"]
    await router.close()


@pytest.mark.asyncio
async def test_one_wall_clock_budget_covers_gateway_and_direct_failover(monkeypatch):
    monkeypatch.setattr("app.features.weather.gemini_advisor.ADVISORY_REQUEST_TIMEOUT_SECONDS", 0.1)
    router, gateway, direct = make_router(model_response(answer_for()))
    direct_started = asyncio.Event()

    async def gateway_timeout(**_kwargs):
        await asyncio.sleep(0.02)
        raise httpx.ConnectError("gateway connection refused")

    async def direct_timeout(**_kwargs):
        direct_started.set()
        await asyncio.sleep(0.2)
        return model_response(answer_for())

    gateway.generate_content.side_effect = gateway_timeout
    direct.generate_content.side_effect = direct_timeout
    advisor = GeminiWeatherAdvisor(router, lambda: "model-a")

    started = asyncio.get_running_loop().time()
    result = await advisor.advise(current(), None, "vi", location=LOCATION)
    elapsed = asyncio.get_running_loop().time() - started

    assert result == rule_based_advisories(current(), locale="vi")
    assert gateway.generate_content.await_count == 1
    assert direct.generate_content.await_count == 1
    assert direct_started.is_set()
    assert elapsed < 0.15
    assert ADVISORY_REQUEST_TIMEOUT_SECONDS == 10.0
    await router.close()


def test_response_schema_is_natural_prose_with_semantic_evidence_fields():
    required = set(_ADVISORY_SCHEMA["required"])
    assert required == {"advisory", "language", "severity", "condition_tags", "evidence"}
    assert "code" not in _ADVISORY_SCHEMA["properties"]
    evidence_props = _ADVISORY_SCHEMA["properties"]["evidence"]["items"]["properties"]
    assert {"field", "value", "value_kind", "meaning", "unit", "timestamp"} == set(evidence_props)
    config = genai_types.GenerateContentConfig(
        system_instruction=ADVISORY_SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_json_schema=_ADVISORY_SCHEMA,
        max_output_tokens=1024,
        automatic_function_calling={"disable": True},
    )
    assert config.response_mime_type == "application/json"
    assert config.automatic_function_calling.disable is True
    assert config.max_output_tokens == 1024


@pytest.mark.asyncio
async def test_cached_ai_is_checked_even_when_gateway_quota_cooldown_is_active():
    router, gateway, _ = make_router(model_response(answer_for()))
    advisor = GeminiWeatherAdvisor(router, lambda: "model-a")
    await advisor.advise(current(), None, "vi", location=LOCATION)
    router.state.quota_cooldown_until = 10**12
    result = await advisor.advise(current(), None, "vi", location=LOCATION)

    assert result[0].code is AdvisoryCode.HIGH_TEMPERATURE
    assert gateway.generate_content.await_count == 1
    assert (await router.availability_check("model-a", cached=True)).decision is RoutingDecision.USE_CACHED_AI_ADVISORY
    await router.close()


@pytest.mark.asyncio
async def test_weather_both_view_calls_advisor_once_after_both_valid_data_sets():
    calls = []

    class Service:
        async def current(self, _location, *, unit):
            return current()

        async def forecast(self, _location, *, days, unit):
            return WeatherForecast(
                LOCATION.location_id,
                LOCATION.timezone,
                TemperatureUnit.CELSIUS,
                (WeatherDay(
                    date=NOW.date(), temperature_min=22, temperature_max=30,
                    precipitation_sum=0, uv_index_max=4, weather_code=2,
                    weather_description="Partly cloudy", weather_emoji="🌤️",
                    sunrise=None, sunset=None, precipitation_probability_max=10,
                ),),
                NOW,
                units=(("temperature_2m_min", "°C"), ("temperature_2m_max", "°C")),
            )

        async def air_quality(self, _location):
            return None

    class Followup:
        async def send(self, **_kwargs):
            return None

    interaction = SimpleNamespace(
        extras={},
        followup=Followup(),
        edit_original_response=AsyncMock(),
    )

    async def advisor(current_data, forecast_data, locale):
        calls.append((current_data, forecast_data, locale))
        return rule_based_advisories(current_data, forecast_data, locale=locale)

    await _send_weather(
        interaction,
        service=Service(),
        location=LOCATION,
        view_mode="both",
        unit=TemperatureUnit.CELSIUS,
        forecast_days=1,
        locale="vi",
        weather_advisor=advisor,
    )

    assert len(calls) == 1
    assert calls[0][0] is not None and calls[0][1] is not None


@pytest.mark.asyncio
async def test_unsupported_claim_diagnostic_is_specific_and_excludes_advisory_content(caplog):
    caplog.set_level(logging.INFO)
    unsafe_text = "Rain is expected today."
    router, _gateway, _direct = make_router(model_response(answer_for(unsafe_text, language="en")))
    advisor = GeminiWeatherAdvisor(router, lambda: "model-a")

    result = await advisor.advise(current(), None, "en", location=LOCATION)

    assert result == rule_based_advisories(current(), locale="en")
    assert "stage=validation failure_code=unsupported_claim" in caplog.text
    assert unsafe_text not in caplog.text
    assert "36.0" not in caplog.text and "8.2" not in caplog.text
    await router.close()

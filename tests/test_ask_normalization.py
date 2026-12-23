from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import discord
import httpx
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import ValidationError

from app.core.errors import UserError
from app.features.chat.ask_localization import VI
from app.features.chat.ask_location_view import choose_ask_location
from app.features.chat.ask_normalization import (
    NormalizedAsk,
    detect_turn_language,
    fallback_normalized_ask,
    requires_verified_context,
    resolve_ask_language,
)
from app.features.chat.commands import register_chat_commands
from app.features.chat.gemini_service import TIME_TOOL, GeminiChatService, NormalizationFailure
from app.features.chat.parser import parse_response
from app.features.models.cooldown import ModelCooldownTracker
from app.features.weather.gemini_advisor import _field_metadata, _semantic_payload
from app.features.weather.presentation import WeatherEmbedRenderer
from app.features.weather.schemas import (
    GeocodingCandidate,
    LocationSearchResult,
    TemperatureUnit,
    WeatherCurrent,
    WeatherHour,
    WeatherLocation,
)
from app.features.weather.commands import LocationSelectionView
from app.features.weather.service import WeatherService
from app.features.world_time.geography import Geography
from app.features.world_time.service import TimeService
from tests.test_dnd_and_hot_reload_ask import _build


def candidate(name, admin, country, code, zone, population, feature="PPL"):
    return GeocodingCandidate(name, admin, country, 12.0, 34.0, zone, code, feature, population)


HCMC = candidate("Ho Chi Minh City", "Ho Chi Minh", "Vietnam", "VN", "Asia/Ho_Chi_Minh", 9_000_000, "PPLA")
BANGKOK = candidate("Bangkok", "Bangkok", "Thailand", "TH", "Asia/Bangkok", 10_000_000, "PPLC")
TOKYO = candidate("Tokyo", "Tokyo", "Japan", "JP", "Asia/Tokyo", 14_000_000, "PPLC")
NY = candidate("New York City", "New York", "United States", "US", "America/New_York", 8_800_000)
NY_SMALL = candidate("New York", "Missouri", "United States", "US", "America/Chicago", 750, "PPLA2")
LONDON = candidate("London", "England", "United Kingdom", "GB", "Europe/London", 9_000_000, "PPLC")
LONDON_CA = candidate("London", "Ontario", "Canada", "CA", "America/Toronto", 420_000)
SPRINGFIELDS = (
    candidate("Springfield", "Missouri", "United States", "US", "America/Chicago", 170_000, "PPLA2"),
    candidate("Springfield", "Massachusetts", "United States", "US", "America/New_York", 155_000, "PPLA2"),
)


def deadline():
    return time.monotonic() + 30


@pytest.mark.parametrize(("prompt", "question", "preference", "discord", "default", "expected"), [
    ("Please answer in English: giờ ở Tokyo?", "vi", "fr", "ja-JP", "vi", "en"),
    ("What time is it in Tokyo?", "en", "vi", "ja-JP", "vi", "en"),
    ("Còn mấy giờ ở Tokyo?", None, "fr", "ja-JP", "vi", "vi"),
    ("Question", None, None, "ja-JP", "vi", "ja-jp"),
    ("Question", None, None, None, "en", "en"),
    ("Mấy giờ ở Tokyo? Trả lời bằng tiếng Việt", "en", "fr", "ja-JP", "en", "vi"),
])
def test_ask_response_language_priority(prompt, question, preference, discord, default, expected):
    assert resolve_ask_language(
        prompt,
        question_language=question,
        preference=preference,
        discord_locale=discord,
        app_default=default,
    ) == expected


def normalized(intent, original=None, name=None, country=None, lang="en", **extra):
    if intent in {"weather", "both"}:
        extra.setdefault("weather_action", "current")
    if intent in {"time", "both"}:
        extra.setdefault("time_action", "current_time")
    return NormalizedAsk(intent=intent, location_original=original, location_normalized=name,
                         country_code=country, needs_clarification=extra.pop("needs_clarification", False),
                         original_language=lang, multiple_locations=extra.pop("multiple_locations", False),
                         legal_links=extra.pop("legal_links", False), **extra)


def test_normalization_schema_is_conditional_by_intent_and_stays_strict():
    schema = NormalizedAsk.model_json_schema()
    required = set(schema["required"])
    assert {"intent", "original_language"} <= required
    assert not required & {
        "location_original", "location_normalized", "country_code", "needs_clarification",
        "weather_action", "time_action", "forecast_day", "multiple_locations", "legal_links",
    }

    general = NormalizedAsk.model_validate_json(
        '{"intent":"other","original_language":"vi"}'
    )
    assert general.intent == "other" and general.location_original is None

    with pytest.raises(ValidationError) as captured:
        NormalizedAsk.model_validate_json(
            '{"intent":"weather","original_language":"en","weather_action":null}'
        )
    assert captured.value.errors(include_input=False)[0]["loc"] == ("weather_action",)


@pytest.mark.asyncio
async def test_pydantic_failure_logs_only_field_and_sanitized_types(caplog):
    service, generate, weather, _ = build_service()
    generate.return_value = message_response(json.dumps({
        "intent": "weather",
        "original_language": "vi",
        "weather_action": "current",
        "location_original": ["private-user-location-value"],
    }))

    with pytest.raises(NormalizationFailure) as captured:
        await service.normalize_ask("Thời tiết ở thành phố bí mật", deadline=deadline(), request_id=901)

    assert captured.value.status == "NORMALIZATION_INVALID_RESPONSE"
    assert captured.value.http_status is None
    assert captured.value.source == "local_pydantic_validation"
    assert "NORMALIZATION_VALIDATION_FAILED" in caplog.text
    assert "stage=pydantic" in caplog.text
    assert "field=location_original" in caplog.text
    assert "expected_type=str | None actual_type=list" in caplog.text
    assert "private-user-location-value" not in caplog.text
    assert generate.await_count == 3
    weather.search_location.assert_not_awaited()


def message_response(text):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=[types.Part(text=text)]), finish_reason=types.FinishReason.STOP,
    )])


def mixed_message_response(text):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=[
            types.Part(text=text),
            types.Part(function_call=types.FunctionCall(name="unexpected", args={}, id="mixed-1")),
        ]),
        finish_reason=types.FinishReason.STOP,
    )])


def tool_response(*calls):
    return types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=[
        types.Part(function_call=types.FunctionCall(name=name, args=args, id=str(i)))
        for i, (name, args) in enumerate(calls)
    ]))])


def build_service(candidates=()):
    cfg = SimpleNamespace(current={"time_integration": {"enabled": True, "default_timezone": "UTC"}}, ask_cfg=lambda: {})
    generate = AsyncMock()

    async def register(c):
        return WeatherLocation("verified", c.name, c.admin, c.country, c.latitude, c.longitude, c.timezone)

    weather = SimpleNamespace(
        search_location=AsyncMock(return_value=LocationSearchResult("", candidates)),
        register_location=AsyncMock(side_effect=register),
        current=AsyncMock(return_value={"temperature": 23}),
        resolve_location_id=AsyncMock(side_effect=AssertionError("must use the bound location")),
    )
    time_service = SimpleNamespace(get_current_time=AsyncMock(return_value={"ok": True, "groups": [{"times": [{
        "label": "Clock", "timezone": "UTC", "local_date": "2026-07-01", "local_time": "09:15:00",
        "utc_offset": "UTC+00:00", "day_delta": 0, "country": "US",
    }]}]}))
    service = GeminiChatService(
        SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate))),
        cfg, ModelCooldownTracker(), weather_service=weather,
        weather_config_repo=SimpleNamespace(get_global=AsyncMock(return_value={"enabled": True, "features": {"current": True}})),
        time_service=time_service,
    )
    return service, generate, weather, time_service


@pytest.mark.asyncio
async def test_localization_consumers_extract_mixed_sdk_text_without_sdk_warning(caplog):
    service, generate, _weather, _time_service = build_service((LONDON,))
    warning = (
        "Warning: there are non-text parts in the response: ['function_call'], "
        "returning concatenated text result. Check the full candidates.content.parts accessor "
        "to get the full model response."
    )

    generate.return_value = mixed_message_response('{"labels":["une erreur traduite"]}')
    plan = SimpleNamespace(
        zones=(), candidates=(), question=SimpleNamespace(original_language="fr"),
    )
    with caplog.at_level("WARNING"):
        _multiple, _choose, _expired, options = await service.localize_selector(
            plan, deadline=deadline(),
        )
        translated_error = await service.localize_ask_error("An unfamiliar error.", "fr", deadline=deadline())

    assert options == ()
    assert translated_error == "une erreur traduite"
    assert warning not in caplog.text


@pytest.mark.asyncio
async def test_normalization_extracts_mixed_sdk_json_without_sdk_warning(caplog):
    service, generate, _weather, _time_service = build_service()
    expected = normalized("weather", "Tokyo", "Tokyo", "JP", "en")
    generate.return_value = mixed_message_response(expected.model_dump_json())
    warning = (
        "Warning: there are non-text parts in the response: ['function_call'], "
        "returning concatenated text result. Check the full candidates.content.parts accessor "
        "to get the full model response."
    )

    with caplog.at_level("WARNING"):
        result = await service.normalize_ask("What's the weather in Tokyo?", deadline=deadline(), request_id=99)

    assert result == expected
    assert warning not in caplog.text


def verified_current(*, timezone_name="Asia/Ho_Chi_Minh", hourly=()):
    observed = datetime(2026, 12, 21, 19, 0, tzinfo=ZoneInfo(timezone_name))
    return WeatherCurrent(
        location_id="verified",
        timezone=timezone_name,
        unit=TemperatureUnit.CELSIUS,
        time=observed,
        temperature=36.0,
        apparent_temperature=38.0,
        humidity=71.0,
        wind_speed=12.0,
        weather_code=0,
        weather_description="Clear sky",
        weather_emoji="☀️",
        uv_index=8.2,
        precipitation=0.0,
        pressure=1010.0,
        sunrise=None,
        sunset=None,
        retrieved_at=observed,
        units=(
            ("temperature_2m", "°C"), ("apparent_temperature", "°C"),
            ("relative_humidity_2m", "%"), ("wind_speed_10m", "km/h"),
            ("wind_gusts_10m", "km/h"), ("weather_code", "wmo code"),
            ("uv_index", ""), ("precipitation", "mm"), ("pressure_msl", "hPa"),
        ),
        units_verified=True,
        wind_gusts=20.0,
        is_day=True,
        hourly=tuple(hourly),
        hourly_units=(
            ("temperature_2m", "°C"), ("apparent_temperature", "°C"),
            ("relative_humidity_2m", "%"), ("precipitation_probability", "%"),
            ("precipitation", "mm"), ("weather_code", "wmo code"),
            ("wind_speed_10m", "km/h"), ("wind_gusts_10m", "km/h"), ("uv_index", "index"),
        ) if hourly else (),
        hourly_units_verified=bool(hourly),
    )


def verified_location(candidate):
    return WeatherLocation(
        "verified", candidate.name, candidate.admin, candidate.country,
        candidate.latitude, candidate.longitude, candidate.timezone,
    )


def weather_final_response(config, current, location, language, *, invalid=None, advisory=None):
    """Build a mocked output matching the existing final call's combined JSON contract."""
    instruction = config.system_instruction
    label_data = instruction.split("Strings: ", 1)[1].split("\n\n", 1)[0]
    source_labels = json.loads(label_data)
    labels = [VI.get(label, label) if language == "vi" else label for label in source_labels]
    _payload, fields = _semantic_payload(current, None, locale=language, location=location)
    evidence = []
    refs = ["current.temperature", "current.uv_index"]
    if "current.hour[1].temperature" in fields:
        refs.append("current.hour[1].temperature")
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
    output = {
        "labels": labels,
        "advisory": advisory or (
            "Trời nóng và chỉ số UV cao hôm nay; hãy ưu tiên bóng râm."
            if language == "vi" else
            "Hot conditions and a high UV index are present today; prefer shade."
        ),
        "language": language,
        "severity": "moderate",
        "condition_tags": ["heat", "uv"],
        "evidence": evidence,
    }
    if invalid == "wrong_language":
        output["language"] = "en" if language == "vi" else "vi"
    elif invalid == "wrong_evidence":
        output["evidence"][0]["timestamp"] = "2026-12-20T12:00:00+00:00"
    elif invalid == "unsupported_claim":
        output["advisory"] = "Rain is expected today."
    return message_response(json.dumps(output, ensure_ascii=False))


class _EnabledAskSessions:
    enabled = True
    ok = True

    def __init__(self):
        self.load = AsyncMock(return_value=None)
        self.save_turn = AsyncMock(return_value=1)

    @staticmethod
    def cached_session_id(_uid):
        return "saved-session"


def register_test_ask(app_container, service, session_repo):
    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    register_chat_commands(
        tree,
        config_repo=app_container.config_repo,
        model_registry=app_container.model_registry,
        model_cooldowns=app_container.model_cooldowns,
        gemini_service=service,
        session_repo=session_repo,
        usage_stats=app_container.usage_stats,
        user_cooldowns=app_container.user_cooldowns,
        user_locks=app_container.user_locks,
        gemini_semaphore=app_container.gemini_semaphore,
    )
    return tree.get_command("ask")


@pytest.mark.parametrize("prompt,result,candidates,expected_zone", [
    ("Mấy giờ rồi?", normalized("time", lang="vi"), (), "UTC"),
    ("What time is it?", normalized("time"), (), "UTC"),
    ("Thời tiết ở HCMC", normalized("weather", "HCMC", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
    ("Thời tiết ở TPHCM", normalized("weather", "TPHCM", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
    ("Thời tiết ở Thành phố Hồ Chí Minh", normalized("weather", "Thành phố Hồ Chí Minh", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
    ("thoi tiet o hcm", normalized("weather", "hcm", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
    ("Weather in 東京", normalized("weather", "東京", "Tokyo", "JP"), (candidate("Tokyo", "Tokyo", "Japan", "JP", "Asia/Tokyo", 9_000_000),), "Asia/Tokyo"),
    ("What time is it in Tokyo?", normalized("time", "Tokyo", "Tokyo"),
     (candidate("Tokyo", "Tokyo", "Japan", "JP", "Asia/Tokyo", 9_000_000),), "Asia/Tokyo"),
    ("What time is it in Sydney?", normalized("time", "Sydney", "Sydney"),
     (candidate("Sydney", "New South Wales", "Australia", "AU", "Australia/Sydney", 5_000_000),), "Australia/Sydney"),
    ("東京の天気は？", normalized("weather", "東京", "Tokyo", "JP", "ja"), (candidate("Tokyo", "Tokyo", "Japan", "JP", "Asia/Tokyo", 9_000_000),), "Asia/Tokyo"),
    ("北京现在几点？", normalized("time", "北京", "Beijing", "CN", "zh"), (candidate("Beijing", "Beijing", "China", "CN", "Asia/Shanghai", 9_000_000),), "Asia/Shanghai"),
    ("Thời tiết ở Sài Gòn", normalized("weather", "Sài Gòn", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
    ("Time in Ho Chi Minh Ctiy", normalized("time", "Ho Chi Minh Ctiy", "Ho Chi Minh City", "VN"), (HCMC,), HCMC.timezone),
    ("Giờ hiện tại ở New York", normalized("time", "New York", "New York", lang="vi"), (NY_SMALL, NY), NY.timezone),
    ("Time in Niu-Ooc", normalized("time", "Niu-Ooc", "New York"), (NY_SMALL, NY), NY.timezone),
    ("Weather in London", normalized("weather", "London", "London"), (LONDON_CA, LONDON), LONDON.timezone),
    ("Giờ ở Luân-Đôn", normalized("time", "Luân-Đôn", "London", lang="vi"), (LONDON_CA, LONDON), LONDON.timezone),
    ("Thời tiết và mấy giờ ở Sài Gòn?", normalized("both", "Sài Gòn", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
    ("Weather and time in London", normalized("both", "London", "London"), (LONDON_CA, LONDON), LONDON.timezone),
    ("Time in London, Ontario", normalized("time", "London, Ontario", "London, Ontario", "CA"), (LONDON, LONDON_CA), LONDON_CA.timezone),
    ("Time in London, UK", normalized("time", "London, UK", "London, UK", "GB"), (LONDON, LONDON_CA), LONDON.timezone),
    ("Tell me a joke", normalized("other"), (), None),
    ("Giải thích sự khác biệt giữa RAM và ROM.", normalized("other", lang="vi"), (), None),
    ("Explain the difference between RAM and ROM.", normalized("other", lang="en"), (), None),
])
@pytest.mark.asyncio
async def test_normalize_route_and_bind_tool_calls(prompt, result, candidates, expected_zone):
    service, generate, weather, time_service = build_service(candidates)
    wants_time = result.intent in {"time", "both"}
    wants_weather = result.intent in {"weather", "both"}
    responses = [message_response(result.model_dump_json())]
    if wants_time:
        responses.append(tool_response((TIME_TOOL, {})))
    if wants_weather:
        responses.append(tool_response(("get_current_weather", {"location_id": "verified"})))
    responses.append(message_response("answer"))
    generate.side_effect = responses

    question = await service.normalize_ask(prompt, deadline=deadline(), request_id=1)
    assert question == result
    config = generate.await_args.kwargs["config"]
    assert config.tools is None and config.response_mime_type == "application/json"
    assert config.automatic_function_calling.disable is True
    assert "location_original" not in config.response_json_schema.get("required", ())
    plan = await service.plan_ask(question, deadline=deadline(), request_id=1)
    assert plan.timezone == expected_zone and not plan.candidates
    resp, _ = await service.call_model("gemini-3.1-flash-lite", [types.Content(role="user", parts=[types.Part(text=prompt)])],
                                       system="Policy", thinking_level=None, web_search=False,
                                       deadline=deadline(), ask_plan=plan)
    answer = parse_response(resp).text
    assert getattr(resp, "weather_advisory", None) is None
    assert ("23°C" in answer) == wants_weather
    assert ("09:15:00" in answer) == wants_time
    if not wants_weather and not wants_time:
        assert answer == "answer"
    assert weather.search_location.await_count == int(bool(candidates))
    assert weather.register_location.await_count == int(bool(candidates))
    weather.resolve_location_id.assert_not_awaited()
    if wants_weather:
        assert weather.current.await_args.args[0].location_id == "verified"
        assert weather.current.await_args.args[0].timezone == expected_zone
    if wants_time:
        assert time_service.get_current_time.await_args.kwargs["verified"].timezone == expected_zone
        assert time_service.get_current_time.await_args.args[0] == {}
    second_stage = [call.kwargs["config"] for call in generate.await_args_list[1:]]
    assert f"language {result.original_language}" in second_stage[0].system_instruction
    if result.intent == "other":
        assert second_stage[0].tools is None
    else:
        assert second_stage[-1].tools is None and second_stage[-1].response_json_schema
    if result.intent == "both":
        assert second_stage[1].tool_config.function_calling_config.allowed_function_names == ["get_current_weather"]
    if wants_weather or wants_time:
        assert second_stage[0].automatic_function_calling.disable is True
        assert second_stage[0].tools is not None


@pytest.mark.asyncio
async def test_ambiguity_menu_is_owner_bound_and_selects_without_regeocoding():
    service, _, weather, _ = build_service(SPRINGFIELDS)
    plan = await service.plan_ask(normalized("time", "Springfield", "Springfield"), deadline=deadline(), request_id=2)
    assert len(plan.candidates) == 2
    message = SimpleNamespace(id=10, edit=AsyncMock(), delete=AsyncMock())
    order = []
    message.delete.side_effect = lambda: order.append("delete")

    async def handler(_interaction, candidate):
        final = await service.select_ask_location(plan, candidate, deadline=deadline())
        assert final.location.admin == "Massachusetts"
        order.append("public result")
        return True

    view = LocationSelectionView(candidates=plan.candidates, expected_user_id=42, handler=handler,
                                 locale="en", public_result=True, retryable=True)
    stranger = SimpleNamespace(user=SimpleNamespace(id=99), response=SimpleNamespace(defer=AsyncMock()))
    assert not await view.interaction_check(stranger)
    assert not view.running and not view.succeeded
    owner = SimpleNamespace(user=SimpleNamespace(id=42), response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
                            data={"values": ["1"]}, message=message)
    assert await view.interaction_check(owner)
    await asyncio.gather(view.children[0].callback(owner), view.children[0].callback(owner))
    assert view.succeeded and view.is_finished()
    assert order == ["public result", "delete"]
    weather.search_location.assert_awaited_once()
    weather.register_location.assert_awaited_once()


@pytest.mark.asyncio
async def test_menu_expiration_replaces_prompt_and_removes_components():
    service, _, _, _ = build_service(SPRINGFIELDS)
    plan = await service.plan_ask(normalized("time", "Springfield", "Springfield"), deadline=deadline(), request_id=3)
    message = SimpleNamespace(edit=AsyncMock())

    async def send(content, *, view, **kwargs):
        assert "choose" in content.casefold() and kwargs["wait"] and kwargs["ephemeral"] is False
        asyncio.get_running_loop().call_soon(view._dispatch_timeout)
        return message

    interaction = SimpleNamespace(user=SimpleNamespace(id=42), followup=SimpleNamespace(send=send))
    assert await choose_ask_location(interaction, plan, timeout=10, handler=AsyncMock()) is None
    assert message.edit.await_args.kwargs["view"] is None
    assert "expired" in message.edit.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_unknown_location_does_not_use_a_fuzzy_substitute():
    service, generate, weather, _ = build_service((LONDON,))
    with pytest.raises(UserError, match="No matching location"):
        await service.plan_ask(normalized("weather", "Atlantis", "Atlantis"), deadline=deadline(), request_id=4)
    weather.register_location.assert_not_awaited()
    generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_comparison_requests_a_separate_question_before_geocoding():
    service, _, weather, _ = build_service((LONDON, NY))
    with pytest.raises(UserError, match="separate question"):
        await service.plan_ask(normalized("both", multiple_locations=True), deadline=deadline(), request_id=6)
    weather.search_location.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_clarification_overrides_the_dominance_guard():
    service, _, weather, _ = build_service((LONDON_CA, LONDON))
    question = normalized("weather", "London", "London", needs_clarification=True)
    plan = await service.plan_ask(question, deadline=deadline(), request_id=7)
    assert plan.candidates == (LONDON, LONDON_CA) and plan.location is None
    weather.register_location.assert_not_awaited()


@pytest.mark.asyncio
async def test_unstated_country_guess_cannot_skip_disambiguation():
    ca = candidate("Springfield", "Ontario", "Canada", "CA", "America/Toronto", 160_000, "PPLA2")
    service, _, weather, _ = build_service((SPRINGFIELDS[0], ca))
    question = normalized("weather", "Springfield", "Springfield", country="CA")
    plan = await service.plan_ask(question, deadline=deadline(), request_id=7)
    assert set(plan.candidates) == {SPRINGFIELDS[0], ca}
    weather.register_location.assert_not_awaited()


@pytest.mark.asyncio
async def test_parallel_both_calls_use_one_verified_location_and_return_both_results():
    service, generate, weather, time_service = build_service((NY, NY_SMALL))
    question = normalized("both", "New York", "New York")
    plan = await service.plan_ask(question, deadline=deadline(), request_id=8)
    generate.side_effect = [
        tool_response((TIME_TOOL, {}), ("get_current_weather", {"location_id": "verified"})),
        message_response("Weather and time"),
    ]
    result, _ = await service.call_model(
        "gemini-3.1-flash-lite", [types.Content(role="user", parts=[types.Part(text="Weather and time in New York")])],
        system=None, thinking_level=None, web_search=False, deadline=deadline(), ask_plan=plan,
    )
    assert "23°C" in parse_response(result).text and "09:15:00" in parse_response(result).text
    assert generate.await_count == 2
    assert len(generate.await_args.kwargs["contents"][-1].parts) == 2
    weather.search_location.assert_awaited_once()
    weather.current.assert_awaited_once()
    time_service.get_current_time.assert_awaited_once()


@pytest.mark.asyncio
async def test_time_followup_reuses_previous_verified_zone_only_without_a_new_place():
    service, _, weather, time_service = build_service((NY, NY_SMALL, LONDON))
    previous = await service.plan_ask(
        normalized("time", "New York", "New York"), deadline=deadline(), request_id=80,
    )
    searches_after_first = weather.search_location.await_count

    contextual = normalized("time", lang="en", uses_conversation_context=True)
    reused = await service.plan_ask(contextual, verified=previous, deadline=deadline(), request_id=81)
    assert reused.timezone == "America/New_York"
    assert reused.location is previous.location
    assert weather.search_location.await_count == searches_after_first

    explicit_new_place = normalized(
        "time", "London, UK", "London, UK", "GB", "en", location_type="city",
        uses_conversation_context=True,
    )
    changed = await service.plan_ask(
        explicit_new_place, verified=previous, deadline=deadline(), request_id=82,
    )
    assert changed.timezone == "Europe/London"
    assert changed.location.name == "London"
    assert weather.search_location.await_count == searches_after_first + 1
    assert time_service.get_current_time.await_count == 0


@pytest.mark.asyncio
async def test_time_geocoding_uses_english_first_then_one_native_name_attempt():
    tokyo_native = candidate("東京", "東京都", "日本", "JP", "Asia/Tokyo", 9_000_000, "PPLC")
    service, _, weather, _ = build_service()
    weather.search_location.side_effect = [
        LocationSearchResult("Tokyo", ()),
        LocationSearchResult("東京", (tokyo_native,)),
    ]
    plan = await service.plan_ask(
        normalized(
            "time", "東京", "Tokyo", lang="ja", normalized_local="東京",
            location_type="city",
        ),
        deadline=deadline(), request_id=83,
    )
    assert plan.timezone == "Asia/Tokyo"
    assert plan.location.name == "東京"
    assert [call.args[0] for call in weather.search_location.await_args_list] == ["Tokyo", "東京"]
    assert weather.search_location.await_args_list[0].kwargs == {}
    assert weather.search_location.await_args_list[1].kwargs == {"language": "ja"}


@pytest.mark.asyncio
async def test_live_time_tool_returns_backend_result_for_the_embed_and_has_bound_empty_schema():
    service, generate, weather, time_service = build_service((LONDON,))
    plan = await service.plan_ask(
        normalized("time", "London", "London"), deadline=deadline(), request_id=84,
    )
    generate.side_effect = [tool_response((TIME_TOOL, {})), message_response("The time is shown below.")]

    response, _ = await service.call_model(
        "gemini-3.1-flash-lite",
        [types.Content(role="user", parts=[types.Part(text="What time is it in London?")])],
        system=None, thinking_level=None, web_search=False, deadline=deadline(), ask_plan=plan,
    )

    assert response.time_results[0]["groups"][0]["times"][0]["timezone"] == "UTC"
    assert time_service.get_current_time.await_args.kwargs["verified"].timezone == "Europe/London"
    declaration = next(
        declaration for tool in generate.await_args_list[0].kwargs["config"].tools
        for declaration in tool.function_declarations if declaration.name == TIME_TOOL
    )
    assert declaration.parameters.properties == {}
    assert weather.register_location.await_count == 1


@pytest.mark.asyncio
async def test_weather_failure_does_not_report_unverified_model_text():
    service, generate, weather, _ = build_service((LONDON,))
    plan = await service.plan_ask(normalized("weather", "London", "London"), deadline=deadline(), request_id=9)
    weather.current.side_effect = TimeoutError()
    generate.side_effect = [tool_response(("get_current_weather", {"location_id": "verified"})), message_response("42 C")]
    result, _ = await service.call_model(
        "gemini-3.1-flash-lite", [types.Content(role="user", parts=[types.Part(text="Weather in London")])],
        system=None, thinking_level=None, web_search=False, deadline=deadline(), ask_plan=plan,
    )
    assert "temporarily unavailable" in parse_response(result).text


def api_error(status=429, *, headers=None, provider_code="RESOURCE_EXHAUSTED", message="rate limited"):
    response = httpx.Response(status, headers=headers or {}, json={"error": {"code": provider_code, "message": message}})
    return genai_errors.APIError(status, {"error": {"code": provider_code, "message": message}}, response=response)


@pytest.mark.asyncio
async def test_normalization_429_retry_after_is_honored_and_not_a_location_error(monkeypatch):
    service, generate, _, _ = build_service()
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("app.features.chat.gemini_service.asyncio.sleep", sleep)
    monkeypatch.setattr("app.features.chat.gemini_service.random.uniform", lambda *_: 0.1)
    expected = normalized("weather", "HCMC", "Ho Chi Minh City", "VN", "vi")
    generate.side_effect = [api_error(headers={"Retry-After": "2.5", "cf-aig-request-id": "gw-test"}),
                            message_response(expected.model_dump_json())]

    result = await service.normalize_ask("weather in HCMC", deadline=deadline(), request_id=20)

    assert result == expected
    assert delays == [pytest.approx(2.6)]
    assert generate.await_count == 2
    assert generate.await_args_list[0].kwargs["config"].automatic_function_calling.disable is True


@pytest.mark.asyncio
async def test_normalization_429_without_retry_after_uses_exponential_backoff(monkeypatch):
    service, generate, _, _ = build_service()
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("app.features.chat.gemini_service.asyncio.sleep", sleep)
    monkeypatch.setattr("app.features.chat.gemini_service.random.uniform", lambda *_: 0.1)
    expected = normalized("weather", "TPHCM", "Ho Chi Minh City", "VN", "vi")
    generate.side_effect = [api_error(), api_error(), message_response(expected.model_dump_json())]

    result = await service.normalize_ask("Thời tiết ở TPHCM", deadline=deadline(), request_id=21)

    assert result == expected
    assert delays == [pytest.approx(1.1), pytest.approx(2.1)]
    assert generate.await_count == 3


@pytest.mark.asyncio
async def test_normalization_429_long_retry_after_skips_retry_and_keeps_provider_status(monkeypatch):
    service, generate, _, _ = build_service()
    monkeypatch.setattr("app.features.chat.gemini_service.random.uniform", lambda *_: 0.1)
    generate.side_effect = api_error(headers={"Retry-After": "30"})

    with pytest.raises(NormalizationFailure) as captured:
        await service.normalize_ask("weather in HCMC", deadline=deadline(), request_id=22)

    assert captured.value.status == "NORMALIZATION_RATE_LIMITED"
    assert captured.value.http_status == 429
    assert generate.await_count == 1


@pytest.mark.asyncio
async def test_gateway_429_is_classified_from_documented_gateway_error_code(monkeypatch, caplog):
    service, generate, _, _ = build_service()
    monkeypatch.setattr("app.features.chat.gemini_service.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("app.features.chat.gemini_service.random.uniform", lambda *_: 0.0)
    generate.side_effect = api_error(headers={"cf-aig-request-id": "gateway-req-1"}, provider_code=2018)

    with pytest.raises(NormalizationFailure) as captured:
        await service.normalize_ask("weather in HCMC", deadline=deadline(), request_id=23)

    assert captured.value.status == "NORMALIZATION_QUOTA_EXHAUSTED"
    assert captured.value.source == "cloudflare_ai_gateway"
    assert "source=cloudflare_ai_gateway" in caplog.text
    assert "provider_request_id=gateway-req-1" in caplog.text
    assert generate.await_count == 1


@pytest.mark.asyncio
async def test_google_rate_limit_source_is_not_guessed_without_provider_metadata(monkeypatch):
    service, generate, _, _ = build_service()
    monkeypatch.setattr("app.features.chat.gemini_service.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("app.features.chat.gemini_service.random.uniform", lambda *_: 0.0)
    generate.side_effect = api_error(headers={"cf-aig-request-id": "gateway-path-1"})

    with pytest.raises(NormalizationFailure) as captured:
        await service.normalize_ask("weather in HCMC", deadline=deadline(), request_id=24)

    assert captured.value.source == "gateway_path_source_unknown"


@pytest.mark.asyncio
async def test_rate_limit_does_not_amplify_across_model_fallback_chain(monkeypatch):
    service, generate, _, _ = build_service()
    generate.side_effect = api_error()

    with pytest.raises(genai_errors.APIError):
        await service.call_with_fallback(
            ["gemini-3.1-flash-lite", "gemini-4-hydrogen"],
            [types.Content(role="user", parts=[types.Part(text="hello")])],
            system=None, thinking_level=None, web_search=False, deadline=deadline(),
        )

    assert generate.await_count == 1


@pytest.mark.asyncio
async def test_gemini_unavailable_uses_geocoding_selector_then_direct_weather(app_container, monkeypatch):
    service, generate, weather, _ = build_service(SPRINGFIELDS)
    monkeypatch.setattr("app.features.chat.gemini_service.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("app.features.chat.gemini_service.random.uniform", lambda *_: 0.0)
    generate.side_effect = api_error()
    _, ask = _build(app_container.config_repo, None, service)
    order = []
    sent_kwargs = []
    menu_message = SimpleNamespace(id=900, edit=AsyncMock(), delete=AsyncMock())
    click_task = None

    async def send(content=None, *, view=None, **kwargs):
        nonlocal click_task
        sent_kwargs.append(kwargs)
        assert kwargs.get("ephemeral") is False
        if view is not None:
            order.append("public selector")
            component = SimpleNamespace(
                user=SimpleNamespace(id=42),
                response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
                data={"values": ["0"]}, message=menu_message, channel_id=2,
            )
            click_task = asyncio.create_task(view.children[0].callback(component))
            return menu_message
        order.append(content or "")
        return menu_message

    interaction = SimpleNamespace(
        id=25, channel_id=2, user=SimpleNamespace(id=42, name="user", display_name="user", roles=[],
                                                  display_avatar=SimpleNamespace(url="")),
        guild=None, locale="en-US", extras={},
        response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
        followup=SimpleNamespace(send=send),
    )
    await asyncio.wait_for(ask.callback(interaction, prompt="weather in Springfield"), 5)
    assert click_task is not None
    await click_task

    assert order[0] == "public selector"
    assert "Temperature: 23°C" in order[1]
    assert weather.search_location.await_count == 1
    weather.current.assert_awaited_once()
    assert generate.await_count == 3  # Normalization attempts only; no legacy/model/tool retry.
    assert sent_kwargs[-1].get("embed") is None
    menu_message.delete.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("prompt", "locale", "status", "provider_code", "message", "expected"), [
    (
        "Explain the difference between RAM and ROM.", "en-US", 429, "RESOURCE_EXHAUSTED",
        "Per day limit: 0", "Gemini API quota is exhausted. Please try again later.",
    ),
    (
        "Giải thích sự khác biệt giữa RAM và ROM.", "vi-VN", 429, "RESOURCE_EXHAUSTED",
        "Per day limit: 0", "Hạn mức Gemini đã hết. Vui lòng thử lại sau.",
    ),
    (
        "Explain the difference between RAM and ROM.", "en-US", 503, "UNAVAILABLE",
        "provider temporarily unavailable", "AI service is temporarily unavailable.",
    ),
    (
        "Giải thích sự khác biệt giữa RAM và ROM.", "vi-VN", 503, "UNAVAILABLE",
        "provider temporarily unavailable", "Dịch vụ AI tạm thời không khả dụng.",
    ),
])
async def test_normalization_quota_and_provider_failures_return_localized_distinct_errors(
    app_container, monkeypatch, prompt, locale, status, provider_code, message, expected,
):
    service, generate, _weather, _time_service = build_service()
    monkeypatch.setattr("app.features.chat.gemini_service.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("app.features.chat.gemini_service.random.uniform", lambda *_: 0.0)
    headers = {"x-goog-request-id": "quota-test"} if status == 429 else {}
    generate.side_effect = api_error(status, headers=headers, provider_code=provider_code, message=message)
    ask = register_test_ask(app_container, service, _EnabledAskSessions())
    sent = []

    async def send(content=None, **_kwargs):
        sent.append(content)

    interaction = SimpleNamespace(
        id=902, channel_id=3, user=SimpleNamespace(id=902), guild=None, locale=locale, extras={},
        response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
        followup=SimpleNamespace(send=send),
    )

    await ask.callback(interaction, prompt=prompt)

    assert len(sent) == 1 and expected in sent[0]
    assert generate.await_count == (1 if status == 429 else 3)


@pytest.mark.asyncio
async def test_invalid_normalization_never_falls_through_to_legacy_ask(monkeypatch, caplog):
    service, generate, weather, _ = build_service()
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("app.features.chat.gemini_service.asyncio.sleep", sleep)
    generate.side_effect = [message_response("{bad json")] * 3
    with pytest.raises(NormalizationFailure) as captured:
        await service.normalize_ask("Hello", deadline=deadline(), request_id=5)

    assert captured.value.status == "NORMALIZATION_INVALID_RESPONSE"
    assert len(delays) == 2 and delays[0] >= 1.0 and delays[1] >= 2.0
    assert generate.await_count == 3
    assert "NORMALIZATION_FALLBACK" in caplog.text
    weather.search_location.assert_not_awaited()


@pytest.mark.parametrize("prompt,place,language", [
    ("weather in HCMC", "HCMC", "en"),
    ("Thời tiết ở TPHCM", "TPHCM", "vi"),
    ("Thời tiết ở Thành phố Hồ Chí Minh", "Thành phố Hồ Chí Minh", "vi"),
])
def test_deterministic_provider_degradation_extracts_only_explicit_location(prompt, place, language):
    fallback = fallback_normalized_ask(prompt)
    assert fallback is not None
    assert fallback.intent == "weather"
    assert fallback.location_original == place
    assert fallback.original_language == language
    assert fallback.resolution_status == "unresolved"


@pytest.mark.asyncio
async def test_verified_location_is_reused_when_normalization_provider_is_unavailable():
    service, _, weather, _ = build_service((HCMC,))
    verified = await service.plan_ask(
        normalized("weather", "HCMC", "Ho Chi Minh City", "VN", "en"),
        deadline=deadline(), request_id=26,
    )

    fallback = fallback_normalized_ask("what about there?", verified=verified)
    assert fallback is not None and fallback.uses_conversation_context
    reused = await service.plan_ask(fallback, verified=verified, deadline=deadline(), request_id=27)

    assert reused.location is verified.location
    weather.search_location.assert_awaited_once()


@pytest.mark.asyncio
async def test_reverse_translation_provider_failure_uses_deterministic_localization(caplog):
    caplog.set_level(logging.INFO)
    service, generate, weather, _ = build_service((LONDON,))
    plan = await service.plan_ask(
        normalized("weather", "Luân Đôn", "London", lang="vi"), deadline=deadline(), request_id=28,
    )
    weather.current.return_value = {"temperature": 31, "weather_description": "Clear sky"}
    generate.side_effect = [tool_response(("get_current_weather", {"location_id": "verified"})),
                            genai_errors.APIError(429, {"error": {"code": "RESOURCE_EXHAUSTED"}})]

    response, _ = await service.call_model(
        "gemini-3.1-flash-lite", [], system=None, thinking_level=None, web_search=False,
        deadline=deadline(), ask_plan=plan,
    )

    answer = parse_response(response).text
    assert "Thời tiết hiện tại" in answer and "31°C" in answer
    assert "WEATHER_ADVISORY_FALLBACK" in caplog.text
    assert "stage=final_generation" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status,name", [("resolved", "Springfield"), ("ambiguous", "Springfield"), ("unresolved", None)])
async def test_every_ambiguous_geocoding_outcome_requires_menu(status, name):
    service, _, weather, _ = build_service(SPRINGFIELDS)
    plan = await service.plan_ask(normalized("weather", "Springfield", name, resolution_status=status),
                                  deadline=deadline(), request_id=10)
    assert plan.candidates == SPRINGFIELDS and plan.location is None
    weather.register_location.assert_not_awaited()


@pytest.mark.asyncio
async def test_geocoder_empty_payload_and_country_filter_have_separate_cache_keys():
    requests = []

    def transport(request):
        requests.append(request.url.params)
        return httpx.Response(200, json={"generationtime_ms": 0.1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        service = WeatherService(client)
        assert not (await service.search_location("Ho Chi Minh City", country_code="VN")).candidates
        await service.search_location("Ho Chi Minh City", country_code="VN")
        await service.search_location("Ho Chi Minh City")
    assert len(requests) == 2
    assert requests[0]["name"] == "Ho Chi Minh City" and requests[0]["countryCode"] == "VN"
    assert "countryCode" not in requests[1]


@pytest.mark.asyncio
async def test_unresolved_name_uses_local_geocoding_fallback():
    tokyo = candidate("東京", "東京都", "日本", "JP", "Asia/Tokyo", 8_000_000)
    service, _, weather, _ = build_service()
    weather.search_location.side_effect = [LocationSearchResult("東京", ()), LocationSearchResult("東京", (tokyo,))]
    plan = await service.plan_ask(normalized("weather", "東京", lang="ja"), deadline=deadline(), request_id=11)
    assert plan.location.name == "東京"
    assert weather.search_location.await_args.kwargs == {"language": "ja"}


@pytest.mark.asyncio
async def test_city_region_country_are_separated_and_checked_against_provider():
    district = candidate("Thủ Đức", "Ho Chi Minh City (HCMC)", "Vietnam", "VN", "Asia/Ho_Chi_Minh", 100_000, "PPLA2")
    homonym = candidate("Thu Đưc", "Tuyen Quang", "Vietnam", "VN", "Asia/Bangkok", 500)
    service, _, weather, _ = build_service((homonym, district))
    question = normalized("weather", "Thủ Đức", "Thu Duc, Ho Chi Minh City, Vietnam", "VN", "vi")
    plan = await service.plan_ask(question, deadline=deadline(), request_id=12)
    assert plan.location.name == district.name
    weather.search_location.assert_awaited_once_with("Thu Duc")


@pytest.mark.asyncio
async def test_follow_up_reuses_verified_place_but_explicit_city_wins():
    service, generate, weather, _ = build_service((HCMC,))
    previous = await service.plan_ask(normalized("weather", "Sài Gòn", "Ho Chi Minh City", lang="vi"), deadline=deadline(), request_id=1)
    tomorrow = normalized("weather", lang="vi", uses_conversation_context=True, weather_action="forecast", forecast_day=1)
    generate.return_value = message_response(tomorrow.model_dump_json())
    question = await service.normalize_ask("Còn ngày mai?", history=(("user", "Thời tiết Sài Gòn"),),
                                           verified=previous, deadline=deadline(), request_id=2)
    assert json.loads(generate.await_args.kwargs["contents"])["verified_context"]["location"] == HCMC.name
    plan = await service.plan_ask(question, verified=previous, deadline=deadline(), request_id=2)
    assert plan.location is previous.location and plan.question.forecast_day == 1
    weather.search_location.assert_awaited_once()
    weather.search_location.return_value = LocationSearchResult("London", (LONDON,))
    plan = await service.plan_ask(normalized("time", "London", "London", uses_conversation_context=True),
                                  verified=previous, deadline=deadline(), request_id=3)
    assert plan.location.name == "London"


@pytest.mark.asyncio
@pytest.mark.parametrize(("prompt", "history", "verified_question", "normalized_result", "language"), [
    (
        "Should I bring an umbrella there?",
        (("user", "Weather in London"), ("model", "Forecast for London")),
        normalized("weather", "London", "London", lang="en", weather_action="current"),
        normalized("weather", lang="en", uses_conversation_context=True, weather_action="forecast"),
        "en",
    ),
    (
        "Có cần mang ô ở đó không?",
        (("user", "Thời tiết ở London"), ("model", "Dự báo ở London")),
        normalized("weather", "London", "London", lang="vi", weather_action="current"),
        normalized("weather", lang="vi", uses_conversation_context=True, weather_action="forecast"),
        "vi",
    ),
    (
        "What day is it there?",
        (("user", "What time is it in London?"), ("model", "It's 09:15 in London")),
        normalized("time", "London", "London", lang="en"),
        normalized("time", lang="en", uses_conversation_context=True, time_action="local_date"),
        "en",
    ),
    (
        "Ở đó hôm nay là thứ mấy?",
        (("user", "Mấy giờ ở London?"), ("model", "09:15 ở London")),
        normalized("time", "London", "London", lang="vi"),
        normalized("time", lang="vi", uses_conversation_context=True, time_action="local_date"),
        "vi",
    ),
])
async def test_normalization_followups_keep_turn_language_and_reuse_only_verified_context(
    prompt, history, verified_question, normalized_result, language,
):
    service, generate, weather, _ = build_service((LONDON,))
    verified = await service.plan_ask(verified_question, deadline=deadline(), request_id=40)
    generate.return_value = message_response(normalized_result.model_dump_json())

    result = await service.normalize_ask(
        prompt, history=history, verified=verified, deadline=deadline(), request_id=41,
    )
    request = json.loads(generate.await_args.kwargs["contents"])
    reused = await service.plan_ask(result, verified=verified, deadline=deadline(), request_id=42)

    assert request["current_turn_language"] == language
    assert request["verified_context"]["location"] == "London"
    assert result.original_language == language
    assert result.uses_conversation_context is True
    assert reused.location is verified.location
    assert reused.timezone == verified.timezone
    if result.intent == "weather":
        assert result.weather_action == "forecast"
    else:
        assert result.time_action == "local_date"
    weather.search_location.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "date_label"), [("en", "Local date"), ("vi", "Ngày tại địa phương")])
async def test_date_followup_renders_verified_local_date_without_clock_fields(language, date_label):
    service, _generate, _weather, _time_service = build_service((LONDON,))
    verified = await service.plan_ask(
        normalized("time", "London", "London", lang=language), deadline=deadline(), request_id=43,
    )
    question = normalized(
        "time", lang=language, uses_conversation_context=True, time_action="local_date",
    )
    plan = await service.plan_ask(question, verified=verified, deadline=deadline(), request_id=44)

    response = await service.direct_ask(plan, deadline=deadline())
    text = parse_response(response).text

    assert date_label in text
    assert "09:15:00" not in text
    assert "UTC+00:00" not in text


@pytest.mark.asyncio
async def test_weather_decision_followup_keeps_latest_question_in_compact_verified_final_input(monkeypatch):
    service, generate, weather, _ = build_service((LONDON,))
    service._weather_config.get_global.return_value = {
        "enabled": True, "features": {"current": True, "forecast": True},
    }
    weather.forecast = AsyncMock(return_value={"days": []})
    previous = await service.plan_ask(
        normalized("weather", "London", "London", lang="en", weather_action="current"),
        deadline=deadline(), request_id=45,
    )
    question = normalized(
        "weather", lang="en", uses_conversation_context=True, weather_action="forecast",
    )
    plan = await service.plan_ask(question, verified=previous, deadline=deadline(), request_id=46)
    current = verified_current(timezone_name=LONDON.timezone)
    monkeypatch.setattr(
        "app.features.chat.gemini_service._verified_weather_objects", lambda _results: (current, None),
    )
    latest_question = "Should I bring an umbrella there?"
    async def generate_content(*, config, **_kwargs):
        if config.tools:
            return tool_response(("get_weather_forecast", {"location_id": "verified", "days": 2}))
        return weather_final_response(config, current, plan.location, "en")

    generate.side_effect = generate_content

    response, _ = await service.call_model(
        "gemini-3.1-flash-lite",
        [types.Content(role="user", parts=[types.Part(text=latest_question)])],
        system=None, thinking_level=None, web_search=False, deadline=deadline(), ask_plan=plan,
    )

    final_call = generate.await_args_list[1]
    final_payload = json.loads(final_call.kwargs["contents"][0].parts[0].text)
    assert final_payload["latest_user_question"] == latest_question
    assert "answer that request directly" in final_call.kwargs["config"].system_instruction
    assert final_call.kwargs["config"].tools is None
    assert response.weather_advisory is not None
    weather.forecast.assert_awaited_once()


@pytest.mark.parametrize("prompt,locale", [
    ("What is the weather there?", "en-US"),
    ("Mấy giờ ở đó?", "vi-VN"),
])
def test_deictic_lookup_followup_without_fresh_verified_context_is_not_invented(prompt, locale):
    assert requires_verified_context(prompt)
    assert fallback_normalized_ask(prompt, locale=locale, verified=None) is None


@pytest.mark.asyncio
async def test_unsupported_geographic_tool_arguments_do_not_execute():
    service, generate, weather, time_service = build_service((LONDON,))
    plan = await service.plan_ask(normalized("both", "London", "London"), deadline=deadline(), request_id=12)
    generate.return_value = tool_response((TIME_TOOL, {"places": ["America/New_York"]}),
                                          ("get_current_weather", {"location_id": "fabricated"}))
    resp, _ = await service.call_model("gemini-3.1-flash-lite", [], system=None, thinking_level=None,
                                      web_search=False, deadline=deadline(), ask_plan=plan)
    assert resp.live_failed is True
    weather.current.assert_not_awaited()
    time_service.get_current_time.assert_not_awaited()


@pytest.mark.asyncio
async def test_localization_cannot_replace_numeric_data():
    service, generate, weather, _ = build_service((LONDON,))
    plan = await service.plan_ask(normalized("weather", "Luân Đôn", "London", lang="vi"), deadline=deadline(), request_id=13)
    weather.current.return_value = {"temperature": 31, "weather_description": "Clear sky"}
    generate.side_effect = [tool_response(("get_current_weather", {"location_id": "verified"})),
                            message_response(json.dumps({"labels": ["Luân Đôn", "Anh", "Vương quốc Anh",
                                                      "Thời tiết", "Trạng thái", "Trời quang", "Nhiệt độ 999"]}))]
    response, _ = await service.call_model("gemini-3.1-flash-lite", [], system=None, thinking_level=None,
                                          web_search=False, deadline=deadline(), ask_plan=plan)
    answer = parse_response(response).text
    assert "Luân Đôn" in answer and "Trời quang" in answer and "31°C" in answer and "999" not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
async def test_verified_weather_translation_and_advisory_share_one_existing_final_generation(language):
    service, generate, weather, _ = build_service((LONDON,))
    plan = await service.plan_ask(
        normalized("weather", "London", "London", lang=language),
        deadline=deadline(), request_id=70,
    )
    current_time = datetime(2026, 12, 21, 19, 0, tzinfo=ZoneInfo(LONDON.timezone))
    current = verified_current(
        timezone_name=LONDON.timezone,
        hourly=(WeatherHour(
            index=1,
            time=current_time.replace(hour=20),
            temperature=15.0,
            apparent_temperature=15.0,
            humidity=55.0,
            precipitation_probability=20.0,
            precipitation=0.0,
            weather_code=0,
            wind_speed=8.0,
            wind_gusts=11.0,
            uv_index=2.0,
        ),),
    )
    weather.current.return_value = current
    location = verified_location(LONDON)

    async def generate_content(*, config, contents, **_kwargs):
        if config.tools:
            return tool_response(("get_current_weather", {"location_id": "verified"}))
        assert config.response_json_schema["required"] == [
            "labels", "advisory", "language", "severity", "condition_tags", "evidence",
        ]
        assert config.tools is None
        return weather_final_response(config, current, location, language)

    generate.side_effect = generate_content
    response, _ = await service.call_model(
        "gemini-3.1-flash-lite", [types.Content(role="user", parts=[types.Part(text="old history must not reach final")])],
        system=None, thinking_level=None, web_search=False, deadline=deadline(), ask_plan=plan,
    )

    assert generate.await_count == 2  # one routed tool turn plus the existing final translation/advisory turn
    final_call = generate.await_args_list[-1]
    final_config = final_call.kwargs["config"]
    assert final_config.response_mime_type == "application/json"
    assert final_config.tools is None and final_config.tool_config is None
    assert len(final_call.kwargs["contents"]) == 1
    payload = json.loads(final_call.kwargs["contents"][0].parts[0].text)
    assert payload["verified_location"]["name"] == "London"
    assert "old history must not reach final" not in str(payload)
    assert any(row["field"] == "current.temperature" and row["unit"] == "°C" for row in payload["fields"])
    assert any(row["field"] == "current.weather_code" and "Clear sky" in row["meaning"] for row in payload["fields"])
    assert payload["hourly_windows"]["next_1h"] == [1]
    assert payload["hourly"]["rows"][0]["time"] == current_time.replace(hour=20).isoformat()
    assert all("provider" not in key.casefold() and key != "source" for key in payload)

    advisory = response.weather_advisory
    assert advisory.language == language
    assert advisory.severity.value == "moderate"
    assert advisory.condition_tags == ("heat", "uv")
    assert {item["field"] for item in advisory.evidence} == {
        "current.temperature", "current.uv_index", "current.hour[1].temperature",
    }
    metrics = parse_response(response).text
    assert "36°C" in metrics
    assert advisory.text not in metrics


@pytest.mark.asyncio
async def test_ask_shared_advisory_validation_accepts_grounded_rounding_and_unit_conversion():
    service, generate, weather, _ = build_service((LONDON,))
    plan = await service.plan_ask(
        normalized("weather", "London", "London", lang="en"), deadline=deadline(), request_id=72,
    )
    current = verified_current(timezone_name=LONDON.timezone)
    weather.current.return_value = current
    location = verified_location(LONDON)
    advisory_text = "It is hot at 97°F; sun protection and shade are sensible."

    async def generate_content(*, config, **_kwargs):
        if config.tools:
            return tool_response(("get_current_weather", {"location_id": "verified"}))
        return weather_final_response(config, current, location, "en", advisory=advisory_text)

    generate.side_effect = generate_content
    response, _ = await service.call_model(
        "gemini-3.1-flash-lite", [], system=None, thinking_level=None, web_search=False,
        deadline=deadline(), ask_plan=plan,
    )

    assert generate.await_count == 2
    assert response.weather_advisory.text == advisory_text
    assert response.weather_advisory.condition_tags == ("heat", "uv")
    assert response.weather_advisory.source == "gemini"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["wrong_language", "wrong_evidence", "malformed", "unsupported_claim"])
async def test_invalid_weather_advisory_uses_semantic_fallback_without_losing_weather(invalid, caplog):
    caplog.set_level(logging.INFO)
    service, generate, weather, _ = build_service((LONDON,))
    plan = await service.plan_ask(
        normalized("weather", "London", "London", lang="en"), deadline=deadline(), request_id=71,
    )
    current = verified_current(timezone_name=LONDON.timezone)
    weather.current.return_value = current
    location = verified_location(LONDON)

    async def generate_content(*, config, **_kwargs):
        if config.tools:
            return tool_response(("get_current_weather", {"location_id": "verified"}))
        if invalid == "malformed":
            return message_response("not-json")
        return weather_final_response(config, current, location, "en", invalid=invalid)

    generate.side_effect = generate_content
    response, _ = await service.call_model(
        "gemini-3.1-flash-lite", [], system=None, thinking_level=None, web_search=False,
        deadline=deadline(), ask_plan=plan,
    )

    assert generate.await_count == 2
    assert getattr(response, "weather_advisory", None) is None
    assert "36°C" in parse_response(response).text
    assert response.weather_advisories
    assert response.weather_advisories[0].source == "emergency"
    assert "WEATHER_ADVISORY_FALLBACK" in caplog.text
    if invalid == "unsupported_claim":
        assert "stage=validation failure_code=unsupported_claim" in caplog.text
        assert "Rain is expected today." not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
        "language,prompt,field_name",
        [
        ("vi", "Thời tiết ở HCMC", "Nhận định"),
        ("en", "Weather in HCMC", "Advisories"),
    ],
)
async def test_ask_sends_verified_metrics_and_advisory_together_and_saves_once(
    app_container, language, prompt, field_name, monkeypatch,
):
    service, generate, weather, _ = build_service((HCMC,))
    current = verified_current()
    weather.current.return_value = current
    location = verified_location(HCMC)
    normalized_question = normalized("weather", "HCMC", "Ho Chi Minh City", "VN", language)

    async def generate_content(*, config, contents, **_kwargs):
        if isinstance(contents, str):
            return message_response(normalized_question.model_dump_json())
        if config.tools:
            return tool_response(("get_current_weather", {"location_id": "verified"}))
        return weather_final_response(config, current, location, language)

    generate.side_effect = generate_content
    sessions = _EnabledAskSessions()
    ask = register_test_ask(app_container, service, sessions)
    renderer_calls = []
    shared_renderer = WeatherEmbedRenderer.render

    def render_spy(**kwargs):
        renderer_calls.append(kwargs)
        return shared_renderer(**kwargs)

    monkeypatch.setattr(
        WeatherEmbedRenderer,
        "render",
        staticmethod(render_spy),
    )
    sent = []

    async def send(content=None, **kwargs):
        sent.append((content, kwargs))
        return SimpleNamespace(id=500)

    interaction = SimpleNamespace(
        id=72,
        channel_id=2,
        user=SimpleNamespace(
            id=42, name="user", display_name="user", roles=[], display_avatar=SimpleNamespace(url=""),
        ),
        guild=None,
        locale="vi-VN" if language == "vi" else "en-US",
        extras={},
        response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
        followup=SimpleNamespace(send=send),
    )
    await asyncio.wait_for(ask.callback(interaction, prompt=prompt), timeout=5)

    assert len(sent) == 1
    content, kwargs = sent[0]
    assert "details" in content.casefold() or "chi tiết" in content.casefold()
    assert kwargs["ephemeral"] is False and kwargs["wait"] is True
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False and mentions.users is False
    assert mentions.roles is False and mentions.replied_user is False
    embeds = kwargs["embeds"]
    assert len(embeds) == 1
    embed = embeds[0]
    assert isinstance(embed, discord.Embed)
    assert len(embed.fields) >= 2
    condition_field = next(field for field in embed.fields if "conditions" in field.name.casefold() or "điều kiện" in field.name.casefold())
    assert "36.0°C" in condition_field.value
    advisory_field = next(field for field in embed.fields if field.name == field_name)
    assert advisory_field.value == (
        "🌡️ Trời nóng và chỉ số UV cao hôm nay; hãy ưu tiên bóng râm."
        if language == "vi" else
        "🌡️ Hot conditions and a high UV index are present today; prefer shade."
    )
    assert advisory_field.inline is False
    assert len(renderer_calls) == 1 and renderer_calls[0]["include_empty_advisory"] is True
    assert generate.await_count == 3  # normalization, tool call, one final output; no advisor generation
    sessions.save_turn.assert_awaited_once()
    saved_answer = sessions.save_turn.await_args.args[2]
    assert "36°C" in saved_answer
    assert "bóng râm" not in saved_answer


@pytest.mark.asyncio
async def test_public_ask_selector_is_not_cleaned_when_same_final_send_fails(app_container):
    service, generate, weather, _ = build_service(SPRINGFIELDS)
    question = normalized(
        "weather", "Springfield", "Springfield", lang="en", resolution_status="ambiguous",
    )

    async def generate_content(*, contents, config, **_kwargs):
        if isinstance(contents, str):
            return message_response(question.model_dump_json())
        if config.tools:
            return tool_response(("get_current_weather", {"location_id": "verified"}))
        return message_response('{"labels": []}')

    generate.side_effect = generate_content
    _, ask = _build(app_container.config_repo, None, service)
    menu_message = SimpleNamespace(id=901, edit=AsyncMock(), delete=AsyncMock())
    callback_task = None
    final_failed = False
    menu_sent = asyncio.Event()

    async def send(content=None, *, view=None, **kwargs):
        nonlocal callback_task, final_failed
        if view is not None:
            component = SimpleNamespace(
                user=SimpleNamespace(id=42),
                response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
                data={"values": ["0"]}, message=menu_message, channel_id=2,
            )
            callback_task = asyncio.create_task(view.children[0].callback(component))
            menu_sent.set()
            return menu_message
        if content and "**Current weather" in content and not final_failed:
            final_failed = True
            raise RuntimeError("public final send failed")
        return menu_message

    interaction = SimpleNamespace(
        id=73, channel_id=2,
        user=SimpleNamespace(id=42, name="user", display_name="user", roles=[], display_avatar=SimpleNamespace(url="")),
        guild=None, locale="en-US", extras={},
        response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
        followup=SimpleNamespace(send=send),
    )
    ask_task = asyncio.create_task(ask.callback(interaction, prompt="Weather in Springfield"))
    await asyncio.wait_for(menu_sent.wait(), timeout=2)
    assert callback_task is not None
    await asyncio.wait_for(callback_task, timeout=2)

    menu_message.delete.assert_not_awaited()
    assert menu_message.edit.await_count >= 2  # disabled for the attempt, then restored after failed send
    ask_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ask_task


@pytest.mark.asyncio
async def test_unsupported_weather_advisory_locale_keeps_translation_only_final_schema():
    service, generate, weather, _ = build_service((LONDON,))
    plan = await service.plan_ask(
        normalized("weather", "London", "London", lang="fr"), deadline=deadline(), request_id=74,
    )
    current = verified_current(timezone_name=LONDON.timezone)
    weather.current.return_value = current

    async def generate_content(*, config, **_kwargs):
        if config.tools:
            return tool_response(("get_current_weather", {"location_id": "verified"}))
        assert set(config.response_json_schema["properties"]) == {"labels"}
        return message_response('{"labels": []}')

    generate.side_effect = generate_content
    response, _ = await service.call_model(
        "gemini-3.1-flash-lite", [], system=None, thinking_level=None, web_search=False,
        deadline=deadline(), ask_plan=plan,
    )

    assert generate.await_count == 2
    assert getattr(response, "weather_advisory", None) is None


@pytest.mark.asyncio
async def test_country_time_selection_exposes_zones_beyond_first_discord_page():
    service, _, weather, _ = build_service()
    async with httpx.AsyncClient() as client:
        service._time_service = TimeService(Geography(), client)
        plan = await service.plan_ask(normalized("time", "Mỹ", "United States", "US", "vi", location_type="country"),
                                      deadline=deadline(), request_id=14)
    assert len(plan.zones) > 25 and "Pacific/Honolulu" in plan.zones
    weather.search_location.assert_not_awaited()
    view = LocationSelectionView(candidates=plan.zones, expected_user_id=42, handler=AsyncMock(), locale="vi",
                                 retryable=True, public_result=True, labels=tuple((z, None) for z in plan.zones))
    assert sum(len(item.options) for item in view.children) == len(plan.zones)


@pytest.mark.asyncio
async def test_failed_lookup_keeps_menu_and_delete_failure_removes_components():
    message = SimpleNamespace(id=100, edit=AsyncMock(), delete=AsyncMock(side_effect=discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "missing permission",
    )))
    handler = AsyncMock(side_effect=[False, True])
    view = LocationSelectionView(candidates=SPRINGFIELDS, expected_user_id=42, handler=handler,
                                 locale="en", retryable=True, public_result=True)
    interaction = SimpleNamespace(user=SimpleNamespace(id=42), response=SimpleNamespace(defer=AsyncMock()),
                                  data={"values": ["1"]}, message=message)
    await view.children[0].callback(interaction)
    assert not view.is_finished() and not view.children[0].disabled
    message.delete.assert_not_awaited()
    await view.children[0].callback(interaction)
    assert view.is_finished()
    assert message.edit.await_args.kwargs["view"] is None


@pytest.mark.asyncio
async def test_ask_command_continues_after_public_select_and_isolates_context(app_container):
    service, generate, weather, _ = build_service(SPRINGFIELDS)
    order, context = [], []
    started = asyncio.Event()
    release = asyncio.Event()
    selected = normalized("weather", "Springfield", "Springfield", weather_action="current")

    async def model(**kwargs):
        config = kwargs["config"]
        if isinstance(kwargs["contents"], str) and kwargs["contents"].startswith("{"):
            data = json.loads(kwargs["contents"])
            context.append(data)
            if data["question"] == "Weather in Springfield":
                return message_response(selected.model_dump_json())
            question = normalized("weather", uses_conversation_context=bool(data["verified_context"]), weather_action="current")
            return message_response(question.model_dump_json())
        if config.tools:
            return tool_response(("get_current_weather", {"location_id": "verified"}))
        return message_response('{"labels": []}')

    async def current(*args, **kwargs):
        started.set()
        await release.wait()
        return {"temperature": 31}

    generate.side_effect = model
    weather.current.side_effect = current
    _, ask = _build(app_container.config_repo, None, service)
    message = SimpleNamespace(id=5, edit=AsyncMock(), delete=AsyncMock(side_effect=lambda: order.append("delete")))
    callback_task = None

    async def send(content=None, *, view=None, **kwargs):
        nonlocal callback_task
        assert kwargs["ephemeral"] is False
        if view:
            order.append("menu")
            response = SimpleNamespace(defer=AsyncMock(), is_done=lambda: False)
            component = SimpleNamespace(user=SimpleNamespace(id=42), response=response, channel_id=2, message=message,
                                        data={"values": ["1"]})

            async def click_twice():
                first = asyncio.create_task(view.children[0].callback(component))
                await started.wait()
                await view.children[0].callback(component)
                release.set()
                await first

            callback_task = asyncio.create_task(click_twice())
        else:
            order.append(content)
        return message

    def interaction(channel_id):
        return SimpleNamespace(id=1, channel_id=channel_id, user=SimpleNamespace(id=42), guild=None,
                               response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
                               followup=SimpleNamespace(send=send))

    await asyncio.wait_for(ask.callback(interaction(2), prompt="Weather in Springfield"), 5)
    await callback_task
    assert order[0] == "menu" and "31°C" in order[1] and order[2] == "delete"
    weather.current.assert_awaited_once()
    await ask.callback(interaction(3), prompt="What about there?")
    await ask.callback(interaction(2), prompt="What about there?")
    assert context[1]["verified_context"] is None
    assert context[2]["verified_context"]["location"] == "Springfield"
    weather.search_location.assert_awaited_once()


@pytest.mark.asyncio
async def test_ask_command_reuses_fresh_context_but_rejects_expired_context(app_container, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.features.chat.commands.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.features.chat.gemini_service.asyncio.sleep", AsyncMock())
    service, generate, _weather, _time_service = build_service((LONDON,))
    normalization_inputs = []

    async def model(**kwargs):
        if isinstance(kwargs["contents"], str) and kwargs["contents"].startswith("{"):
            data = json.loads(kwargs["contents"])
            normalization_inputs.append(data)
            if data["question"] == "What time is it in London?":
                result = normalized("time", "London", "London", lang="en")
            else:
                result = normalized(
                    "time", lang="en", uses_conversation_context=True, time_action="local_date",
                )
            return message_response(result.model_dump_json())
        if kwargs["config"].tools:
            return tool_response((TIME_TOOL, {}))
        return message_response("The verified local result is shown below.")

    generate.side_effect = model
    sessions = SimpleNamespace(enabled=False, ok=True, load=AsyncMock(return_value=None), save_turn=AsyncMock())
    ask = register_test_ask(app_container, service, sessions)
    sent = []

    async def send(content=None, **kwargs):
        sent.append((content, kwargs))

    def interaction(request_id):
        return SimpleNamespace(
            id=request_id, channel_id=3, user=SimpleNamespace(id=903), guild=None, locale="en-US", extras={},
            response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
            followup=SimpleNamespace(send=send),
        )

    await ask.callback(interaction(903), prompt="What time is it in London?")
    clock[0] = 106.0  # Move past the user cooldown while keeping the verified turn fresh.
    await ask.callback(interaction(904), prompt="What day is it there?")
    clock[0] = 1007.0  # The second successful turn refreshed context until 1006.
    await ask.callback(interaction(905), prompt="What day is it there?")

    assert normalization_inputs[0]["verified_context"] is None
    assert normalization_inputs[1]["verified_context"]["location"] == "London"
    assert normalization_inputs[2]["verified_context"] is None
    assert "fresh verified information" in (sent[-1][0] or "")
    assert _time_service.get_current_time.await_count == 2

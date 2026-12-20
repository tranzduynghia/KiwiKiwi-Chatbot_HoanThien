from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import types

from app.core.errors import UserError
from app.features.chat.ask_location_view import AskLocationView, choose_ask_location
from app.features.chat.ask_normalization import NormalizedAsk
from app.features.chat.gemini_service import TIME_TOOL, GeminiChatService
from app.features.chat.parser import parse_response
from app.features.models.cooldown import ModelCooldownTracker
from app.features.weather.schemas import GeocodingCandidate, LocationSearchResult, WeatherLocation


def candidate(name, admin, country, code, zone, population, feature="PPL"):
    return GeocodingCandidate(name, admin, country, 12.0, 34.0, zone, code, feature, population)


HCMC = candidate("Ho Chi Minh City", "Ho Chi Minh", "Vietnam", "VN", "Asia/Ho_Chi_Minh", 9_000_000, "PPLA")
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


def normalized(intent, original=None, name=None, country=None, lang="en", **extra):
    return NormalizedAsk(intent=intent, location_original=original, location_normalized=name,
                         country_code=country, needs_clarification=extra.pop("needs_clarification", False),
                         original_language=lang, multiple_locations=extra.pop("multiple_locations", False),
                         legal_links=extra.pop("legal_links", False), **extra)


def message_response(text):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=[types.Part(text=text)]), finish_reason=types.FinishReason.STOP,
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
    time_service = SimpleNamespace(get_current_time=AsyncMock(return_value={"ok": True, "groups": []}))
    service = GeminiChatService(
        SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate))),
        cfg, ModelCooldownTracker(), weather_service=weather,
        weather_config_repo=SimpleNamespace(get_global=AsyncMock(return_value={"enabled": True, "features": {"current": True}})),
        time_service=time_service,
    )
    return service, generate, weather, time_service


@pytest.mark.parametrize("prompt,result,candidates,expected_zone", [
    ("Mấy giờ rồi?", normalized("time", lang="vi"), (), "UTC"),
    ("What time is it?", normalized("time"), (), "UTC"),
    ("Thời tiết ở HCMC", normalized("weather", "HCMC", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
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
])
@pytest.mark.asyncio
async def test_normalize_route_and_bind_tool_calls(prompt, result, candidates, expected_zone):
    service, generate, weather, time_service = build_service(candidates)
    # Deliberately send the wrong location_id and timezone from the model.
    wants_time = result.intent in {"time", "both"}
    wants_weather = result.intent in {"weather", "both"}
    responses = [message_response(result.model_dump_json())]
    if wants_time:
        responses.append(tool_response((TIME_TOOL, {"places": ["America/Los_Angeles"]})))
    if wants_weather:
        responses.append(tool_response(("get_current_weather", {"location_id": "another-location"})))
    responses.append(message_response("answer"))
    generate.side_effect = responses

    question = await service.normalize_ask(prompt, deadline=deadline(), request_id=1)
    assert question == result
    config = generate.await_args.kwargs["config"]
    assert config.tools is None and config.response_mime_type == "application/json"
    assert "location_original" in config.response_json_schema["required"]
    plan = await service.plan_ask(question, deadline=deadline(), request_id=1)
    assert plan.timezone == expected_zone and not plan.candidates
    resp, _ = await service.call_model("gemini-helium", [types.Content(role="user", parts=[types.Part(text=prompt)])],
                                       system="Policy", thinking_level=None, web_search=False,
                                       deadline=deadline(), ask_plan=plan)
    assert parse_response(resp).text == "answer"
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
    assert f"language {result.original_language}" in second_stage[-1].system_instruction
    if result.intent == "other":
        assert second_stage[0].tools is None
    else:
        assert second_stage[-1].tool_config.function_calling_config.mode == "NONE"
    if result.intent == "both":
        assert second_stage[1].tool_config.function_calling_config.allowed_function_names == ["get_current_weather"]


@pytest.mark.asyncio
async def test_ambiguity_menu_is_owner_bound_and_selects_without_regeocoding():
    service, _, weather, _ = build_service(SPRINGFIELDS)
    plan = await service.plan_ask(normalized("time", "Springfield", "Springfield"), deadline=deadline(), request_id=2)
    assert len(plan.candidates) == 2
    view = AskLocationView(plan, 42, 1)
    stranger = SimpleNamespace(user=SimpleNamespace(id=99), response=SimpleNamespace(send_message=AsyncMock()))
    assert not await view.interaction_check(stranger)
    assert stranger.response.send_message.await_args.kwargs["ephemeral"]
    owner = SimpleNamespace(user=SimpleNamespace(id=42), response=SimpleNamespace(edit_message=AsyncMock()))
    assert await view.interaction_check(owner)
    view.select._values = ["1"]
    await view.select.callback(owner)
    assert view.selected == 1 and view.is_finished()
    final = await service.select_ask_location(plan, plan.candidates[view.selected], deadline=deadline())
    assert final.location.admin == "Massachusetts"
    weather.search_location.assert_awaited_once()


@pytest.mark.asyncio
async def test_menu_expiration_replaces_prompt_and_removes_components():
    service, _, _, _ = build_service(SPRINGFIELDS)
    plan = await service.plan_ask(normalized("time", "Springfield", "Springfield"), deadline=deadline(), request_id=3)
    message = SimpleNamespace(edit=AsyncMock())

    async def send(content, *, view, **kwargs):
        assert "choose" in content and kwargs["wait"]
        asyncio.get_running_loop().call_soon(view._dispatch_timeout)
        return message

    interaction = SimpleNamespace(user=SimpleNamespace(id=42), followup=SimpleNamespace(send=send))
    assert await choose_ask_location(interaction, plan, timeout=10) is None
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
        "gemini-helium", [types.Content(role="user", parts=[types.Part(text="Weather and time in New York")])],
        system=None, thinking_level=None, web_search=False, deadline=deadline(), ask_plan=plan,
    )
    assert parse_response(result).text == "Weather and time"
    assert generate.await_count == 2
    assert len(generate.await_args.kwargs["contents"][-1].parts) == 2
    weather.search_location.assert_awaited_once()
    weather.current.assert_awaited_once()
    time_service.get_current_time.assert_awaited_once()


@pytest.mark.asyncio
async def test_weather_failure_does_not_report_unverified_model_text():
    service, generate, weather, _ = build_service((LONDON,))
    plan = await service.plan_ask(normalized("weather", "London", "London"), deadline=deadline(), request_id=9)
    weather.current.side_effect = TimeoutError()
    generate.side_effect = [tool_response(("get_current_weather", {"location_id": "verified"})), message_response("42 C")]
    result, _ = await service.call_model(
        "gemini-helium", [types.Content(role="user", parts=[types.Part(text="Weather in London")])],
        system=None, thinking_level=None, web_search=False, deadline=deadline(), ask_plan=plan,
    )
    assert "temporarily unavailable" in parse_response(result).text


@pytest.mark.parametrize("failure", ["{bad json", TimeoutError()])
@pytest.mark.asyncio
async def test_failed_normalization_retries_then_uses_legacy_tools(failure, caplog):
    service, generate, weather, _ = build_service()
    output = failure if isinstance(failure, Exception) else message_response(failure)
    generate.side_effect = [output, output, message_response("legacy answer")]
    assert await service.normalize_ask("Hello", deadline=deadline(), request_id=5) is None
    resp, _, _, _ = await service.call_with_fallback(
        ["gemini-helium"], [types.Content(role="user", parts=[types.Part(text="Hello")])],
        system="Policy", thinking_level=None, web_search=False, deadline=deadline(),
    )
    assert parse_response(resp).text == "legacy answer"
    assert "falling back to legacy /ask" in caplog.text
    assert generate.await_count == 3 and generate.await_args.kwargs["config"].tools
    weather.search_location.assert_not_awaited()

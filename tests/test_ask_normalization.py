from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import discord
import httpx
from google.genai import types

from app.core.errors import UserError
from app.features.chat.ask_location_view import choose_ask_location
from app.features.chat.ask_normalization import NormalizedAsk
from app.features.chat.gemini_service import TIME_TOOL, GeminiChatService
from app.features.chat.parser import parse_response
from app.features.models.cooldown import ModelCooldownTracker
from app.features.weather.schemas import GeocodingCandidate, LocationSearchResult, WeatherLocation
from app.features.weather.commands import LocationSelectionView
from app.features.weather.service import WeatherService
from app.features.world_time.geography import Geography
from app.features.world_time.service import TimeService
from tests.test_dnd_and_hot_reload_ask import _build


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
    time_service = SimpleNamespace(get_current_time=AsyncMock(return_value={"ok": True, "groups": [{"times": [{
        "label": "Clock", "timezone": "UTC", "local_date": "2026-07-01", "local_time": "09:15:00", "utc_offset": "UTC+00:00",
    }]}]}))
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
    ("Thời tiết ở TPHCM", normalized("weather", "TPHCM", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
    ("thoi tiet o hcm", normalized("weather", "hcm", "Ho Chi Minh City", "VN", "vi"), (HCMC,), HCMC.timezone),
    ("Weather in 東京", normalized("weather", "東京", "Tokyo", "JP"), (candidate("Tokyo", "Tokyo", "Japan", "JP", "Asia/Tokyo", 9_000_000),), "Asia/Tokyo"),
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
    assert "location_original" in config.response_json_schema["required"]
    plan = await service.plan_ask(question, deadline=deadline(), request_id=1)
    assert plan.timezone == expected_zone and not plan.candidates
    resp, _ = await service.call_model("gemini-helium", [types.Content(role="user", parts=[types.Part(text=prompt)])],
                                       system="Policy", thinking_level=None, web_search=False,
                                       deadline=deadline(), ask_plan=plan)
    answer = parse_response(resp).text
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
        "gemini-helium", [types.Content(role="user", parts=[types.Part(text="Weather and time in New York")])],
        system=None, thinking_level=None, web_search=False, deadline=deadline(), ask_plan=plan,
    )
    assert "23°C" in parse_response(result).text and "09:15:00" in parse_response(result).text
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
async def test_unsupported_geographic_tool_arguments_do_not_execute():
    service, generate, weather, time_service = build_service((LONDON,))
    plan = await service.plan_ask(normalized("both", "London", "London"), deadline=deadline(), request_id=12)
    generate.return_value = tool_response((TIME_TOOL, {"places": ["America/New_York"]}),
                                          ("get_current_weather", {"location_id": "fabricated"}))
    resp, _ = await service.call_model("gemini-helium", [], system=None, thinking_level=None,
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
    response, _ = await service.call_model("gemini-helium", [], system=None, thinking_level=None,
                                          web_search=False, deadline=deadline(), ask_plan=plan)
    answer = parse_response(response).text
    assert "Luân Đôn" in answer and "Trời quang" in answer and "31°C" in answer and "999" not in answer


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

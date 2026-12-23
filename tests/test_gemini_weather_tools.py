"""Offline regression tests for bounded weather/TOS function calling in `/ask`."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from app.features.chat import commands as chat_commands
from app.features.chat.gemini_service import GeminiChatService, _manual_tool_declarations
from app.features.weather.errors import WeatherPayloadError, WeatherTransportError
from app.features.weather.schemas import GeocodingCandidate


class _WeatherConfig:
    def __init__(self, *, enabled=True, features=None, unit="celsius", forecast_days=7):
        self.value = {
            "enabled": enabled,
            "features": features or {"current": True, "forecast": True, "air_quality": True},
            "unit": unit,
            "forecast_days": forecast_days,
        }
        self.reads = 0

    async def get_global(self):
        self.reads += 1
        return dict(self.value, features=dict(self.value["features"]))


class _WeatherService:
    def __init__(self, candidates=None):
        self.candidates = tuple(candidates or [GeocodingCandidate("Paris", None, "France", 48.85, 2.35, "Europe/Paris")])
        self.calls = []

    async def search_location(self, query):
        self.calls.append(("search", query))
        return SimpleNamespace(candidates=self.candidates)

    async def register_location(self, candidate):
        self.calls.append(("register", candidate))
        return SimpleNamespace(
            location_id="opaque-paris-id",
            name=candidate.name,
            admin=candidate.admin,
            country=candidate.country,
            timezone=candidate.timezone,
        )

    async def resolve_location_id(self, location_id):
        self.calls.append(("resolve_id", location_id))
        if location_id != "opaque-paris-id":
            raise ValueError("invalid opaque ID")
        return SimpleNamespace(location_id=location_id)

    async def current(self, location, *, unit):
        self.calls.append(("current", location.location_id, unit))
        return {"location_id": location.location_id, "temperature": 18.5, "unit": unit}

    async def forecast(self, location, *, days, unit):
        self.calls.append(("forecast", location.location_id, days, unit))
        return {"location_id": location.location_id, "days": days, "unit": unit}

    async def air_quality(self, location):
        self.calls.append(("air_quality", location.location_id))
        return {"location_id": location.location_id, "us_aqi": 22}


def _function_call(name, args=None, call_id="call-1"):
    return types.FunctionCall(name=name, args=args or {}, id=call_id)


def _response(*calls, text=None, content=None):
    if content is None:
        parts = [types.Part(function_call=call) for call in calls]
        if text is not None:
            parts = [types.Part(text=text)]
        content = types.Content(role="model", parts=parts)
    return SimpleNamespace(
        candidates=[SimpleNamespace(content=content, finish_reason=SimpleNamespace(name="STOP"), grounding_metadata=None)],
        function_calls=list(calls),
        prompt_feedback=None,
        usage_metadata=None,
    )


def _service(app_container, config=None, weather=None):
    service: GeminiChatService = app_container.gemini_service
    service._weather_config = config or _WeatherConfig()
    service._weather_service = weather or _WeatherService()
    return service


def test_app_container_shares_weather_service_and_global_config_with_gemini(app_container):
    assert app_container.gemini_service._weather_service is app_container.weather_service
    assert app_container.gemini_service._weather_config is app_container.weather_config_repo


@pytest.mark.asyncio
async def test_thinking_config_retry_does_not_log_provider_message_or_prompt(caplog, app_container):
    secret_text = "SENTINEL_PROVIDER_SECRET_AND_PROMPT_TEXT"
    calls = 0

    async def generate_content(*, model, contents, config):
        nonlocal calls
        calls += 1
        if calls == 1:
            error_body = {"error": {"code": "INVALID_ARGUMENT", "message": secret_text}}
            raise genai_errors.APIError(400, error_body, response=httpx.Response(400, json=error_body))
        return _response(text="safe reply")

    app_container.gemini_client.aio.models.generate_content = generate_content
    service = app_container.gemini_service
    with caplog.at_level("INFO", logger="gemini-bot.chat"):
        response, thinking = await service.call_model(
            "gemini-2.5-flash",
            [],
            system=secret_text,
            thinking_level="low",
            web_search=False,
            max_retries=1,
            timeout_sec=1,
            allow_legacy_live=False,
        )

    assert calls == 2
    assert thinking is None
    assert response.candidates[0].content.parts[0].text == "safe reply"
    assert secret_text not in caplog.text
    assert "GEMINI_THINKING_CONFIG_REJECTED status=400 error_type=APIError" in caplog.text


def test_manual_tool_declarations_serialize_compatible_gemini_payload():
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"candidates": []})

    declarations = _manual_tool_declarations({"current": True, "forecast": True, "air_quality": True})
    with httpx.Client(transport=httpx.MockTransport(handle)) as http_client:
        with genai.Client(
            api_key="test-key", vertexai=False, http_options=types.HttpOptions(httpx_client=http_client)
        ) as client:
            client.models.generate_content(
                model="gemini-3.1-flash-lite",
                contents="Weather in Paris?",
                config=types.GenerateContentConfig(tools=[types.Tool(function_declarations=declarations)]),
            )

    (payload,) = requests
    wire_declarations = {item["name"]: item for item in payload["tools"][0]["functionDeclarations"]}
    assert set(wire_declarations) == {
        "get_tos_policy_links", "resolve_location", "get_current_weather", "get_weather_forecast", "get_air_quality"
    }
    for declaration in wire_declarations.values():
        parameters = declaration.get("parameters", {})
        assert "additional_properties" not in parameters
        assert "additionalProperties" not in parameters

    assert "parameters" not in wire_declarations["get_tos_policy_links"]
    assert wire_declarations["resolve_location"]["parameters"]["required"] == ["location"]
    forecast = wire_declarations["get_weather_forecast"]["parameters"]
    assert forecast["required"] == ["location_id"]
    assert forecast["properties"]["days"]["minimum"] == 1
    assert forecast["properties"]["days"]["maximum"] == 7


@pytest.mark.asyncio
async def test_weather_declarations_follow_global_and_category_toggles_and_search_remains(app_container):
    captured = []

    async def generate_content(*, model, contents, config):
        captured.append(config)
        return _response(text="Final")

    app_container.gemini_client.aio.models.generate_content = generate_content
    service = _service(
        app_container,
        _WeatherConfig(features={"current": False, "forecast": True, "air_quality": False}),
    )
    await service.call_model(
        "gemini-3.1-flash-lite", [], system="original system", thinking_level=None, web_search=True,
        max_retries=1, timeout_sec=1,
    )

    declarations = [declaration for tool in captured[0].tools for declaration in (tool.function_declarations or [])]
    names = {declaration.name for declaration in declarations}
    assert names == {"get_tos_policy_links", "resolve_location", "get_weather_forecast", "get_current_time"}
    forecast_declaration = next(declaration for declaration in declarations if declaration.name == "get_weather_forecast")
    assert forecast_declaration.parameters.required == ["location_id"]
    assert any(tool.google_search is not None for tool in captured[0].tools)
    assert "original system" in captured[0].system_instruction
    assert "Weather policy" in captured[0].system_instruction

    service._weather_config = _WeatherConfig(enabled=False)
    await service.call_model(
        "gemini-3.1-flash-lite", [], system="unchanged", thinking_level=None, web_search=False,
        max_retries=1, timeout_sec=1,
    )
    disabled_names = {
        declaration.name
        for tool in captured[1].tools
        for declaration in (tool.function_declarations or [])
    }
    assert disabled_names == {"get_tos_policy_links", "get_current_time"}
    assert captured[1].system_instruction.startswith("unchanged")
    assert "Weather policy" not in captured[1].system_instruction


@pytest.mark.asyncio
async def test_manual_tool_rounds_preserve_candidate_content_and_serial_response_ids(app_container, caplog):
    captured = []
    resolve_call = _function_call("resolve_location", {"location": "Paris"}, "resolve-1")
    call_part = types.Part(function_call=resolve_call, thought_signature=b"opaque-manual-signature")
    first_content = types.Content(
        role="model",
        parts=[call_part, types.Part(text="Internal note", thought=True)],
    )
    current_call = _function_call(
        "get_current_weather", {"location_id": "opaque-paris-id", "temperature_unit": "fahrenheit"}, "current-2"
    )
    forecast_call = _function_call(
        "get_weather_forecast", {"location_id": "opaque-paris-id", "days": 3}, "forecast-3"
    )
    responses = [
        types.GenerateContentResponse(candidates=[types.Candidate(
            content=first_content, finish_reason=types.FinishReason.STOP,
        )]),
        _response(current_call, forecast_call),
        _response(text="Paris is 18.5 degrees Fahrenheit with a three-day forecast.")
    ]

    async def generate_content(*, model, contents, config):
        captured.append((list(contents), config))
        return responses.pop(0)

    app_container.gemini_client.aio.models.generate_content = generate_content
    weather = _WeatherService()
    config_repo = _WeatherConfig(unit="celsius")
    service = _service(app_container, config_repo, weather)
    user_content = types.Content(role="user", parts=[types.Part(text="What's the weather in Paris?")])
    warning = (
        "Warning: there are non-text parts in the response: ['function_call'], "
        "returning concatenated text result. Check the full candidates.content.parts accessor "
        "to get the full model response."
    )
    with caplog.at_level("WARNING"):
        result, _ = await service.call_model(
            "gemini-3.1-flash-lite", [user_content], system="Keep this system instruction", thinking_level=None,
            web_search=False, max_retries=1, timeout_sec=2, deadline=time.monotonic() + 30,
        )

    assert result.candidates[0].content.parts[0].text.startswith("Paris is")
    assert captured[1][0][-2] is first_content  # exact SDK candidate content, including opaque metadata/parts
    assert captured[1][0][-2].parts[0] is call_part
    assert captured[1][0][-2].parts[0].thought_signature == b"opaque-manual-signature"
    response_content = captured[1][0][-1]
    assert response_content.role == "user"
    assert [part.function_response.name for part in response_content.parts] == ["resolve_location"]
    assert response_content.parts[0].function_response.id == "resolve-1"
    response_content_2 = captured[2][0][-1]
    assert [part.function_response.id for part in response_content_2.parts] == ["current-2", "forecast-3"]
    assert [part.function_response.name for part in response_content_2.parts] == [
        "get_current_weather", "get_weather_forecast"
    ]
    assert warning not in caplog.text
    assert weather.calls == [
        ("search", "Paris"),
        ("register", weather.candidates[0]),
        ("resolve_id", "opaque-paris-id"),
        ("current", "opaque-paris-id", "fahrenheit"),
        ("resolve_id", "opaque-paris-id"),
        ("forecast", "opaque-paris-id", 3, "celsius"),
    ]
    assert config_repo.reads >= 3  # initial tool exposure plus an execution-time read for each weather call


@pytest.mark.asyncio
async def test_missing_or_unestablished_location_never_uses_default(app_container):
    weather = _WeatherService()
    config = _WeatherConfig()
    service = _service(app_container, config, weather)
    no_location = [types.Content(role="user", parts=[types.Part(text="What is the weather like?")])]

    missing = await service._dispatch_manual_function("resolve_location", {}, no_location)
    invented = await service._dispatch_manual_function("resolve_location", {"location": "Hanoi"}, no_location)
    coordinates = await service._dispatch_manual_function(
        "resolve_location", {"location": "48.85, 2.35"}, [
            types.Content(role="user", parts=[types.Part(text="Weather for 48.85, 2.35")])
        ]
    )
    assert missing["error"]["code"] == "missing_location"
    assert invented["error"]["code"] == "location_not_in_conversation"
    assert coordinates["error"]["code"] == "invalid_location"
    assert weather.calls == []

    responses = [
        _response(_function_call("resolve_location", {}, "missing-1")),
        _response(text="It is sunny in Ho Chi Minh City.")
    ]

    async def generate_content(*, model, contents, config):
        return responses.pop(0)

    app_container.gemini_client.aio.models.generate_content = generate_content
    final, _ = await service.call_model(
        "gemini-3.1-flash-lite", no_location, system="original", thinking_level=None, web_search=False,
        max_retries=1, timeout_sec=2, deadline=time.monotonic() + 30,
    )
    final_text = final.candidates[0].content.parts[0].text
    assert "thành phố hoặc khu vực nào" in final_text
    assert "Ho Chi Minh City" not in final_text
    assert weather.calls == []

    ambiguous_service = _service(
        app_container,
        _WeatherConfig(),
        _WeatherService(
            [
                GeocodingCandidate("Springfield", "Illinois", "United States", 39.78, -89.64, "America/Chicago"),
                GeocodingCandidate("Springfield", "Massachusetts", "United States", 42.1, -72.59, "America/New_York"),
            ]
        ),
    )
    result = await ambiguous_service._dispatch_manual_function("resolve_location", {"location": "Springfield"}, [
        types.Content(role="user", parts=[types.Part(text="Weather in Springfield")])
    ])
    assert result["error"]["code"] == "ambiguous_location"
    assert len(result["candidates"]) == 2
    assert all("latitude" not in candidate and "longitude" not in candidate for candidate in result["candidates"])


@pytest.mark.asyncio
async def test_ambiguous_weather_resolution_fallback_shows_candidates_and_blocks_data_calls(app_container):
    weather = _WeatherService(
        [
            GeocodingCandidate("Springfield", "Illinois", "United States", 39.78, -89.64, "America/Chicago"),
            GeocodingCandidate("Springfield", "Massachusetts", "United States", 42.1, -72.59, "America/New_York"),
        ]
    )
    service = _service(app_container, _WeatherConfig(), weather)
    calls = [
        _function_call("get_current_weather", {"location_id": "opaque-paris-id"}, "current-1"),
        _function_call("get_weather_forecast", {"location_id": "opaque-paris-id"}, "forecast-1"),
        _function_call("get_air_quality", {"location_id": "opaque-paris-id"}, "air-1"),
        _function_call("resolve_location", {"location": "Springfield"}, "resolve-1"),
    ]
    requests = []

    async def generate_content(*, model, contents, config):
        requests.append((list(contents), config))
        return _response(*calls)

    app_container.gemini_client.aio.models.generate_content = generate_content
    final, _ = await service.call_model(
        "gemini-3.1-flash-lite",
        [types.Content(role="user", parts=[types.Part(text="Weather in Springfield")])],
        system="existing",
        thinking_level=None,
        web_search=False,
        max_retries=1,
        timeout_sec=2,
        deadline=time.monotonic() + 30,
    )

    final_text = final.candidates[0].content.parts[0].text
    assert "Illinois" in final_text
    assert "Massachusetts" in final_text
    assert "United States" in final_text
    assert len(requests) == 2  # the second turn is tools-disabled; no weather tool is dispatched
    assert requests[1][1].tools is None
    assert weather.calls == [("search", "Springfield")]


@pytest.mark.asyncio
async def test_forecast_tool_uses_global_days_when_omitted_and_honors_explicit_days(app_container):
    weather = _WeatherService()
    service = _service(app_container, _WeatherConfig(forecast_days=3), weather)

    default_result = await service._dispatch_manual_function(
        "get_weather_forecast", {"location_id": "opaque-paris-id"}, []
    )
    explicit_result = await service._dispatch_manual_function(
        "get_weather_forecast", {"location_id": "opaque-paris-id", "days": 2}, []
    )
    invalid_result = await service._dispatch_manual_function(
        "get_weather_forecast", {"location_id": "opaque-paris-id", "days": 8}, []
    )

    assert default_result["ok"] is True
    assert explicit_result["ok"] is True
    assert invalid_result["error"]["code"] == "invalid_arguments"
    assert [call[2] for call in weather.calls if call[0] == "forecast"] == [3, 2]


@pytest.mark.asyncio
async def test_location_tool_rejects_qualifier_not_provided_by_user(app_container):
    weather = _WeatherService()
    service = _service(app_container, _WeatherConfig(), weather)
    user_text = [
        types.Content(role="user", parts=[types.Part(text="What's the weather in Paris?")])
    ]

    result = await service._dispatch_manual_function(
        "resolve_location", {"location": "Paris, Texas"}, user_text
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "location_not_in_conversation"
    assert weather.calls == []


@pytest.mark.asyncio
async def test_location_tool_accepts_exact_user_provided_qualified_phrase(app_container):
    weather = _WeatherService()
    service = _service(app_container, _WeatherConfig(), weather)
    user_text = [
        types.Content(role="user", parts=[types.Part(text="What's the weather in Paris, France?")])
    ]

    result = await service._dispatch_manual_function(
        "resolve_location", {"location": "Paris, France"}, user_text
    )

    assert result["ok"] is True
    assert weather.calls == [("search", "Paris, France"), ("register", weather.candidates[0])]


@pytest.mark.asyncio
async def test_stale_disabled_direct_dispatch_and_malformed_args_are_rejected(app_container):
    weather = _WeatherService()
    service = _service(
        app_container,
        _WeatherConfig(features={"current": False, "forecast": True, "air_quality": False}),
        weather,
    )
    stale = await service._dispatch_manual_function(
        "get_current_weather", {"location_id": "opaque-paris-id"}, []
    )
    malformed = await service._dispatch_manual_function(
        "get_weather_forecast", {"location_id": "opaque-paris-id", "days": True}, []
    )
    unknown_arg = await service._dispatch_manual_function(
        "get_weather_forecast", {"location_id": "opaque-paris-id", "days": 3, "latitude": 48.8}, []
    )
    assert stale["error"]["code"] == "weather_disabled"
    assert malformed["error"]["code"] == "invalid_arguments"
    assert unknown_arg["error"]["code"] == "invalid_arguments"
    assert weather.calls == []


@pytest.mark.asyncio
async def test_weather_provider_errors_are_structured_and_do_not_expose_raw_details(app_container):
    class BrokenWeather(_WeatherService):
        async def current(self, location, *, unit):
            raise WeatherTransportError("provider body: secret/raw response")

    service = _service(app_container, _WeatherConfig(), BrokenWeather())
    result = await service._dispatch_manual_function(
        "get_current_weather", {"location_id": "opaque-paris-id"}, []
    )
    assert result == {
        "ok": False,
        "error": {"code": "weather_unavailable", "message": "The weather service is temporarily unavailable."},
    }
    assert "secret/raw" not in str(result)

    class BadPayloadWeather(_WeatherService):
        async def forecast(self, location, *, days, unit):
            raise WeatherPayloadError("untrusted provider body")

    service._weather_service = BadPayloadWeather()
    payload_error = await service._dispatch_manual_function(
        "get_weather_forecast", {"location_id": "opaque-paris-id", "days": 2}, []
    )
    assert payload_error["error"]["code"] == "weather_unavailable"
    assert "untrusted provider body" not in str(payload_error)

    call = _function_call("get_current_weather", {"location_id": "opaque-paris-id"}, "failed-weather")
    replies = [
        _response(call),
        _response(text="The current weather is 31°C and sunny."),
    ]

    async def generate_content(*, model, contents, config):
        return replies.pop(0)

    service._weather_service = BrokenWeather()
    app_container.gemini_client.aio.models.generate_content = generate_content
    final_response, _ = await service.call_model(
        "gemini-2.5-flash", [types.Content(role="user", parts=[types.Part(text="Weather in Paris")])],
        system="existing", thinking_level=None, web_search=False, max_retries=1, timeout_sec=2,
        deadline=time.monotonic() + 30,
    )
    final_text = final_response.candidates[0].content.parts[0].text
    assert "31°C" not in final_text
    assert "không thể báo kết quả" in final_text


@pytest.mark.asyncio
async def test_tool_call_and_iteration_caps_return_without_unresolved_model_calls(app_container):
    captured = []
    calls = [_function_call("get_tos_policy_links", {}, f"tos-{i}") for i in range(5)]
    # Four calls are accepted; the fifth call is answered locally without another tool request.
    responses = [_response(*calls[:4]), _response(calls[4])]

    async def generate_content(*, model, contents, config):
        captured.append((contents, config))
        return responses.pop(0)

    app_container.gemini_client.aio.models.generate_content = generate_content
    service = _service(app_container)
    result, _ = await service.call_model(
        "gemini-2.5-flash", [types.Content(role="user", parts=[types.Part(text="Show policy links")])],
        system="existing", thinking_level=None, web_search=False, max_retries=1, timeout_sec=2,
        deadline=time.monotonic() + 30,
    )
    assert "giới hạn công cụ" in result.candidates[0].content.parts[0].text
    assert len(captured) == 2
    tool_responses = captured[1][0][-1].parts
    assert len(tool_responses) == 4
    assert all(part.function_response.response == chat_commands.get_legal_urls() for part in tool_responses)

    # The round cap similarly disables declarations before requesting one final model answer.
    round_responses = [
        _response(_function_call("get_tos_policy_links", {}, "round-1")),
        _response(_function_call("get_tos_policy_links", {}, "round-2")),
        _response(_function_call("get_tos_policy_links", {}, "round-3")),
        _response(text="Done")
    ]
    round_calls = []

    async def round_generate(*, model, contents, config):
        round_calls.append((list(contents), config))
        return round_responses.pop(0)

    app_container.gemini_client.aio.models.generate_content = round_generate
    await service.call_model(
        "gemini-2.5-flash", [types.Content(role="user", parts=[types.Part(text="Policy")])],
        system="existing", thinking_level=None, web_search=False, max_retries=1, timeout_sec=2,
        deadline=time.monotonic() + 30,
    )
    assert len(round_calls) == 4
    assert round_calls[3][1].tools is None


@pytest.mark.asyncio
async def test_tool_deadline_is_enforced_and_tos_manual_call_is_detected(app_container):
    class SlowWeather(_WeatherService):
        async def search_location(self, query):
            await asyncio.sleep(0.05)
            return await super().search_location(query)

    weather = SlowWeather()
    service = _service(app_container, _WeatherConfig(), weather)
    result = await service._dispatch_manual_function(
        "resolve_location",
        {"location": "Paris"},
        [types.Content(role="user", parts=[types.Part(text="Weather in Paris")])],
    )
    assert result["ok"] is True

    tos_result = await service._dispatch_manual_function("get_tos_policy_links", {}, [])
    assert tos_result == chat_commands.get_legal_urls()

    response = SimpleNamespace(manual_tool_calls=("get_tos_policy_links",))
    assert chat_commands._response_triggered_legal_embed(response) is True

    class SlowWeather(_WeatherService):
        async def search_location(self, query):
            await asyncio.sleep(0.05)
            return await super().search_location(query)

    timed_weather = SlowWeather()
    timed_service = _service(app_container, _WeatherConfig(), timed_weather)
    location_call = _function_call("resolve_location", {"location": "Paris"}, "slow-1")
    responses = [
        _response(location_call),
        _response(text="Weather service timed out; no weather values are available."),
    ]

    slow_requests = []

    async def slow_generate(*, model, contents, config):
        slow_requests.append((list(contents), config))
        return responses.pop(0)

    app_container.gemini_client.aio.models.generate_content = slow_generate
    timed_result, _ = await timed_service.call_model(
        "gemini-2.5-flash",
        [types.Content(role="user", parts=[types.Part(text="Weather in Paris")])],
        system="Keep original", thinking_level=None, web_search=False, max_retries=1,
        timeout_sec=0.01, deadline=time.monotonic() + 10.02,
    )
    assert "không thể báo kết quả" in timed_result.candidates[0].content.parts[0].text
    assert timed_weather.calls == []
    assert slow_requests[1][0][-1].parts[0].function_response.response["error"]["code"] == "tool_timeout"

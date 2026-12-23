from __future__ import annotations

import asyncio
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from app.core.gemini_routing import (
    ErrorClassification,
    FailureKind,
    GeminiResponseError,
    GeminiRoutingService,
    Route,
    RoutingDecision,
    classify_exception,
    extract_response_text,
)
from app.core.settings import AppSettings
from app.main import _direct_fallback_configured, _direct_gemini_settings, build_gemini_http_options


def response(text="ok", *, finish="STOP", function_calls=()):
    parts = [SimpleNamespace(text=text, function_call=None)] if text else []
    parts.extend(SimpleNamespace(text=None, function_call=call) for call in function_calls)
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=parts),
        finish_reason=SimpleNamespace(name=finish),
    )
    return SimpleNamespace(
        text=text,
        candidates=[candidate],
        function_calls=list(function_calls),
        prompt_feedback=None,
    )


def sdk_response(parts, *, other_candidates=(), finish=genai_types.FinishReason.STOP):
    candidates = [genai_types.Candidate(
        content=genai_types.Content(role="model", parts=parts), finish_reason=finish,
    )]
    candidates.extend(other_candidates)
    return genai_types.GenerateContentResponse(candidates=candidates)


def client(handler):
    models = SimpleNamespace(generate_content=AsyncMock(side_effect=handler))
    return SimpleNamespace(aio=SimpleNamespace(models=models))


def api_error(status, *, provider_code="", headers=None, message="provider error"):
    error = {"message": message}
    if provider_code:
        error["code"] = provider_code
    return genai_errors.APIError(
        status,
        {"error": error},
        response=httpx.Response(status, headers=headers or {}, json={"error": error}),
    )


@pytest.mark.asyncio
async def test_generate_content_200_routes_gateway_first_and_preserves_request_arguments():
    gateway = client(AsyncMock(return_value=response("valid")))
    direct = client(AsyncMock(return_value=response("should not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.ai.cloudflare.com/v1/acct/name/google-ai-studio")

    result = await router.generate_content(model="gemini-test", contents="prompt", config={"temperature": 0.2})

    assert result.text == "valid"
    gateway.aio.models.generate_content.assert_awaited_once_with(
        model="gemini-test", contents="prompt", config={"temperature": 0.2},
    )
    direct.aio.models.generate_content.assert_not_awaited()
    assert router.state.gateway_route_ready is True
    assert router.state.active_requests == 0
    await router.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,exc", [
    (FailureKind.DNS, lambda: httpx.ConnectError(
        "DNS failure", request=httpx.Request("POST", "https://gateway.invalid"),
    )),
    (FailureKind.TCP_CONNECT, lambda: httpx.ConnectError(
        "connection refused", request=httpx.Request("POST", "https://gateway.invalid"),
        ),),
    (FailureKind.TLS, lambda: httpx.ConnectError(
        "TLS failure", request=httpx.Request("POST", "https://gateway.invalid"),
    )),
    (FailureKind.CONNECTION_RESET, lambda: ConnectionResetError("connection reset")),
    (FailureKind.TCP_CONNECT, lambda: httpx.ConnectTimeout(
        "connect timeout", request=httpx.Request("POST", "https://gateway.invalid"),
    )),
])
async def test_verified_gateway_transport_failure_uses_same_direct_request_once(kind, exc):
    error = exc()
    if kind is FailureKind.DNS:
        error.__cause__ = socket.gaierror("name resolution failed")
    elif kind is FailureKind.TLS:
        error.__cause__ = ssl.SSLError("TLS handshake failed")
    direct = client(AsyncMock(return_value=response("direct success")))
    gateway = client(AsyncMock(side_effect=error))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    result = await router.generate_content(model="same-model", contents="same input", config={"tools": ["same"]})

    assert result.text == "direct success"
    gateway.aio.models.generate_content.assert_awaited_once()
    direct.aio.models.generate_content.assert_awaited_once_with(
        model="same-model", contents="same input", config={"tools": ["same"]},
    )
    assert router.state.gateway_transport.state == "open"
    assert router.state.preferred_route is Route.DIRECT
    assert router.state.active_requests == 0
    await router.close()


@pytest.mark.asyncio
async def test_read_timeout_is_not_gateway_transport_proof_and_never_uses_direct():
    gateway = client(AsyncMock(side_effect=httpx.ReadTimeout("read timeout")))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    with pytest.raises(httpx.ReadTimeout):
        await router.generate_content(model="m", contents="p")

    direct.aio.models.generate_content.assert_not_awaited()
    assert router.state.gateway_transport.state == "closed"
    await router.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,provider_code,headers,kind,message", [
    (400, "INVALID_ARGUMENT", {}, FailureKind.HTTP_REQUEST, "provider error"),
    (401, "UNAUTHENTICATED", {}, FailureKind.AUTH, "provider error"),
    (403, "PERMISSION_DENIED", {}, FailureKind.PERMISSION, "provider error"),
    (403, "", {}, FailureKind.POLICY, "provider error"),
    (404, "NOT_FOUND", {}, FailureKind.MODEL, "provider error"),
    (413, "", {}, FailureKind.CONTEXT_LIMIT, "provider error"),
    (400, "", {}, FailureKind.CONTEXT_LIMIT, "context window exceeded"),
    (400, "", {}, FailureKind.INPUT_LIMIT, "input token limit reached"),
    (400, "", {}, FailureKind.OUTPUT_LIMIT, "maximum output tokens exceeded"),
    (429, "RESOURCE_EXHAUSTED", {}, FailureKind.RATE_LIMIT, "provider error"),
    (429, 2018, {"cf-aig-request-id": "gw-id"}, FailureKind.QUOTA, "provider error"),
    (500, "INTERNAL", {"cf-aig-request-id": "gateway-path"}, FailureKind.UPSTREAM, "provider error"),
    (502, "", {}, FailureKind.UPSTREAM, "provider error"),
    (503, "", {"cf-aig-request-id": "gateway-path"}, FailureKind.UPSTREAM, "provider error"),
    (504, "", {"cf-aig-error-type": "gateway_connect"}, FailureKind.TCP_CONNECT, "provider error"),
    (504, "", {"cf-aig-error-type": "gateway_internal"}, FailureKind.UPSTREAM, "provider error"),
])
async def test_provider_http_errors_are_classified_and_only_explicit_gateway_transport_fails_over(
    status, provider_code, headers, kind, message,
):
    gateway = client(AsyncMock(side_effect=api_error(
        status, provider_code=provider_code, headers=headers, message=message,
    )))
    direct = client(AsyncMock(return_value=response("direct")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    if kind is FailureKind.TCP_CONNECT:
        result = await router.generate_content(model="m", contents="p")
        assert result.text == "direct"
        direct.aio.models.generate_content.assert_awaited_once()
    else:
        with pytest.raises(genai_errors.APIError):
            await router.generate_content(model="m", contents="p")
        direct.aio.models.generate_content.assert_not_awaited()
    assert router.state.last_error.kind is kind
    if kind is not FailureKind.TCP_CONNECT:
        assert router.state.gateway_transport.state == "closed"
    if kind is FailureKind.MODEL:
        assert router.state.model_status["m"] == "invalid"
    await router.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_response,kind", [
    (response("", finish="STOP"), FailureKind.EMPTY),
    (response("blocked", finish="SAFETY"), FailureKind.SAFETY),
    (response("partial", finish="MAX_TOKENS"), FailureKind.TRUNCATED),
])
async def test_empty_safety_and_truncated_success_responses_are_not_accepted_or_rerouted(bad_response, kind):
    gateway = client(AsyncMock(return_value=bad_response))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    with pytest.raises(GeminiResponseError) as raised:
        await router.generate_content(model="m", contents="p")

    assert raised.value.classification.kind is kind
    assert router.state.gateway_transport.state == "closed"
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
async def test_invalid_json_is_not_accepted_or_rerouted():
    gateway = client(AsyncMock(return_value=response("{bad json")))
    direct = client(AsyncMock(return_value=response('{"ok": true}')))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    with pytest.raises(GeminiResponseError) as raised:
        await router.generate_content(
            model="m", contents="p", config={"response_mime_type": "application/json"},
        )

    assert raised.value.classification.kind is FailureKind.INVALID_RESPONSE
    assert router.state.gateway_transport.state == "closed"
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_text", [False, True], ids=("function-call-only", "mixed-text-and-function-call"))
async def test_sdk_function_call_responses_do_not_read_text_convenience_property(with_text, caplog):
    signature = b"opaque-signature"
    parts = [
        genai_types.Part(
            function_call=genai_types.FunctionCall(name="lookup", args={"query": "🌏"}, id="call-1"),
            thought_signature=signature,
        ),
        genai_types.Part(
            function_call=genai_types.FunctionCall(name="fetch", args={"id": 7}, id="call-2"),
        ),
    ]
    if with_text:
        parts.insert(0, genai_types.Part(text="**Chào 🌏**"))
    original_parts = tuple(parts)
    content = genai_types.Content(role="model", parts=parts)
    sdk_result = genai_types.GenerateContentResponse(candidates=[
        genai_types.Candidate(content=content, finish_reason=genai_types.FinishReason.STOP),
    ])
    gateway = client(AsyncMock(return_value=sdk_result))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    result = await router.generate_content(model="m", contents="p")

    assert result is sdk_result
    assert result.candidates[0].content is content
    assert tuple(result.candidates[0].content.parts) == original_parts
    assert all(
        actual is original
        for actual, original in zip(result.candidates[0].content.parts, original_parts)
    )
    assert result.candidates[0].content.parts[0 if not with_text else 1].thought_signature == signature
    assert [part.function_call.name for part in result.candidates[0].content.parts if part.function_call] == [
        "lookup", "fetch",
    ]
    assert (
        "Warning: there are non-text parts in the response: ['function_call', 'function_call'], "
        "returning concatenated text result. Check the full candidates.content.parts accessor "
        "to get the full model response."
    ) not in caplog.text
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
async def test_sdk_thought_only_response_is_empty_without_reading_text_or_mutating_continuation_parts(monkeypatch):
    signature = b"opaque-thought-signature"
    thought_part = genai_types.Part(
        text="private reasoning", thought=True, thought_signature=signature,
    )
    sdk_result = sdk_response([thought_part])
    original_content = sdk_result.candidates[0].content
    original_parts = tuple(original_content.parts)
    assert extract_response_text(sdk_result) is None
    text_accesses = 0

    def unexpected_text_access(_response):
        nonlocal text_accesses
        text_accesses += 1
        raise AssertionError("GenerateContentResponse.text must not be accessed")

    monkeypatch.setattr(
        genai_types.GenerateContentResponse,
        "text",
        property(unexpected_text_access),
    )
    gateway = client(AsyncMock(return_value=sdk_result))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    with pytest.raises(GeminiResponseError) as raised:
        await router.generate_content(model="m", contents="p")

    assert raised.value.classification.kind is FailureKind.EMPTY
    assert text_accesses == 0
    assert sdk_result.candidates[0].content is original_content
    assert tuple(original_content.parts) == original_parts
    assert original_content.parts[0] is thought_part
    assert thought_part.thought is True
    assert thought_part.thought_signature == signature
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
async def test_json_validation_uses_only_first_candidate_text_and_ignores_thoughts(caplog):
    first_parts = [
        genai_types.Part(text=' {"choice":'),
        genai_types.Part(text='"not-user-facing"', thought=True),
        genai_types.Part(text='"first"}  '),
        genai_types.Part(inline_data=genai_types.Blob(mime_type="image/png", data=b"opaque")),
    ]
    second_candidate = genai_types.Candidate(
        content=genai_types.Content(role="model", parts=[genai_types.Part(text='{"choice":"second"}')]),
        finish_reason=genai_types.FinishReason.STOP,
    )
    sdk_result = sdk_response(first_parts, other_candidates=(second_candidate,))
    expected_text = ' {"choice":"first"}  '
    gateway = client(AsyncMock(return_value=sdk_result))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    result = await router.generate_content(
        model="m", contents="p", config={"response_mime_type": "application/json"},
    )

    assert extract_response_text(result) == expected_text
    assert result is sdk_result
    assert result.candidates[0].content.parts is not None
    assert (
        "Warning: there are non-text parts in the response: ['inline_data'], returning concatenated text result. "
        "Check the full candidates.content.parts accessor to get the full model response."
    ) not in caplog.text
    assert "there are 2 candidates, returning text result from the first candidate" not in caplog.text
    assert (
        "Warning: there are multiple candidates in the response, returning function calls from the first one."
    ) not in caplog.text
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
async def test_later_candidate_function_call_cannot_bypass_first_candidate_json_validation():
    sdk_result = sdk_response(
        [genai_types.Part(text="not valid JSON")],
        other_candidates=(genai_types.Candidate(
            content=genai_types.Content(role="model", parts=[genai_types.Part(
                function_call=genai_types.FunctionCall(name="alternate_tool", args={}, id="alt-call"),
            )]),
            finish_reason=genai_types.FinishReason.STOP,
        ),),
    )
    gateway = client(AsyncMock(return_value=sdk_result))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    with pytest.raises(GeminiResponseError) as raised:
        await router.generate_content(
            model="m", contents="p", config={"response_mime_type": "application/json"},
        )

    assert raised.value.classification.kind is FailureKind.INVALID_RESPONSE
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


def test_first_candidate_text_preserves_part_concatenation_and_excludes_thoughts():
    result = sdk_response(
        [
            genai_types.Part(text="  **Xin "),
            genai_types.Part(text="internal thought", thought=True),
            genai_types.Part(text="chào 🌏**\n"),
        ],
        other_candidates=(genai_types.Candidate(
            content=genai_types.Content(role="model", parts=[genai_types.Part(text="alternate")]),
            finish_reason=genai_types.FinishReason.STOP,
        ),),
    )

    assert extract_response_text(result) == "  **Xin chào 🌏**\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_reason", "first_parts", "expected_kind", "expected_finish"),
    [
        (genai_types.FinishReason.STOP, [], FailureKind.EMPTY, None),
        (genai_types.FinishReason.BLOCKLIST, [genai_types.Part(text="blocked")], FailureKind.SAFETY, "BLOCKLIST"),
        (genai_types.FinishReason.SAFETY, [genai_types.Part(text="safety-limited")], FailureKind.SAFETY, "SAFETY"),
        (genai_types.FinishReason.MAX_TOKENS, [genai_types.Part(text="partial")], FailureKind.TRUNCATED, "MAX_TOKENS"),
    ],
    ids=("empty-first", "blocklist-first", "safety-first", "max-tokens-first"),
)
async def test_response_validation_uses_only_first_candidate_for_content_and_finish_reason(
    first_reason, first_parts, expected_kind, expected_finish,
):
    second_candidate = genai_types.Candidate(
        content=genai_types.Content(role="model", parts=[
            genai_types.Part(text="alternate candidate"),
            genai_types.Part(function_call=genai_types.FunctionCall(name="alternate_tool", args={}, id="alt-1")),
        ]),
        finish_reason=genai_types.FinishReason.STOP,
    )
    sdk_result = sdk_response(first_parts, other_candidates=(second_candidate,), finish=first_reason)
    gateway = client(AsyncMock(return_value=sdk_result))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    with pytest.raises(GeminiResponseError) as raised:
        await router.generate_content(model="m", contents="p")

    assert raised.value.classification.kind is expected_kind
    assert raised.value.classification.finish_reason == expected_finish
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("response_without_content", [
    genai_types.GenerateContentResponse(candidates=[]),
    genai_types.GenerateContentResponse(candidates=[genai_types.Candidate(content=None)]),
    genai_types.GenerateContentResponse(candidates=[genai_types.Candidate(
        content=genai_types.Content(role="model", parts=[]),
    )]),
    sdk_response([genai_types.Part(inline_data=genai_types.Blob(mime_type="image/png", data=b"opaque"))]),
])
async def test_missing_empty_and_unsupported_only_content_remains_empty(response_without_content):
    gateway = client(AsyncMock(return_value=response_without_content))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")

    with pytest.raises(GeminiResponseError) as raised:
        await router.generate_content(model="m", contents="p")

    assert raised.value.classification.kind is FailureKind.EMPTY
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


def test_retry_after_metadata_marks_exact_or_unknown_without_inventing_reset():
    known = classify_exception(
        api_error(429, provider_code=2018, headers={"cf-aig-request-id": "gw", "Retry-After": "12"}),
        route=Route.GATEWAY,
    )
    unknown = classify_exception(api_error(429, provider_code="RESOURCE_EXHAUSTED"), route=Route.GATEWAY)
    rate = classify_exception(
        api_error(429, headers={"Retry-After": "7"}, message="per-minute rate limit"), route=Route.GATEWAY,
    )

    assert known.kind is FailureKind.QUOTA
    assert known.retry_after_seconds == 12
    assert known.retry_after_is_exact is True
    assert unknown.kind is FailureKind.RATE_LIMIT
    assert unknown.retry_after_seconds is None
    assert rate.kind is FailureKind.RATE_LIMIT
    assert rate.retry_after_seconds == 7
    assert rate.retry_after_is_exact is True


def test_direct_client_options_use_official_google_endpoint_without_gateway_headers_or_proxy():
    settings = AppSettings(
        discord_token="discord-token",
        gemini_api_key="test-gemini-key-valid",
        gemini_base_url="https://gateway.ai.cloudflare.com/v1/account/gateway/google-ai-studio",
        cf_aig_token="gateway-only-secret",
        outbound_proxy_url="socks5h://127.0.0.1:40000",
    )

    assert _direct_fallback_configured(settings)
    direct_settings = _direct_gemini_settings(settings)
    options = build_gemini_http_options(direct_settings, proxy_url="")

    assert direct_settings.gemini_api_key == settings.gemini_api_key
    assert direct_settings.gemini_base_url == ""
    assert direct_settings.cf_aig_token == ""
    assert options.base_url is None
    assert options.headers is None
    assert options.async_client_args["proxy"] is None
    assert options.async_client_args["trust_env"] is False
    assert options.retry_options.attempts == 1


def test_direct_fallback_is_disabled_for_missing_key_http_gateway_or_google_primary():
    base = AppSettings(discord_token="d", gemini_api_key="test-gemini-key-valid")
    assert not _direct_fallback_configured(base)
    assert not _direct_fallback_configured(AppSettings(
        discord_token="d", gemini_api_key="test-gemini-key-valid", gemini_base_url="http://gateway.invalid",
    ))
    assert not _direct_fallback_configured(AppSettings(
        discord_token="d", gemini_api_key="test-gemini-key-valid",
        gemini_base_url="https://generativelanguage.googleapis.com/v1beta",
    ))


@pytest.mark.asyncio
async def test_availability_and_quota_cooldown_are_independent_from_transport_recovery():
    gateway = client(AsyncMock(side_effect=api_error(429, provider_code=2018, headers={"cf-aig-request-id": "gw"})))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid/v1/project/name")
    router._monotonic = lambda: 10.0

    with pytest.raises(genai_errors.APIError):
        await router.generate_content(model="m", contents="p")
    availability = await router.availability_check("m")
    cached = await router.availability_check("m", cached=True)

    assert availability.decision is RoutingDecision.USE_RULE_BASED_ADVISORY
    assert cached.decision is RoutingDecision.USE_CACHED_AI_ADVISORY
    assert router.state.gateway_transport.state == "closed"
    assert router.state.quota_cooldown_until > 10
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
async def test_availability_tracks_runtime_config_and_actual_advisory_outcome_without_generation_probe():
    now = [10.0]
    gateway = client(AsyncMock(return_value=response("ok")))
    direct = client(AsyncMock(return_value=response("must not run")))
    probe = AsyncMock(return_value=True)
    router = GeminiRoutingService(
        gateway, direct, gateway_url="https://gateway.invalid/v1/project/name",
        monotonic_fn=lambda: now[0], probe=probe,
    )

    initial = await router.availability_check("m")
    assert initial.decision is RoutingDecision.USE_GATEWAY
    assert initial.last_advisory_outcome == "not_attempted"
    router.record_advisory_outcome("m", "validation_fallback")
    actual = await router.availability_check("m")
    assert actual.decision is RoutingDecision.USE_GATEWAY
    assert actual.last_advisory_outcome == "validation_fallback"
    router.state.config_status = "invalid"
    invalid_config = await router.availability_check("m")
    assert invalid_config.decision is RoutingDecision.USE_RULE_BASED_ADVISORY
    assert invalid_config.last_advisory_outcome == "validation_fallback"
    assert gateway.aio.models.generate_content.await_count == 0
    assert probe.await_count == 0
    await router.close()


@pytest.mark.asyncio
async def test_gateway_recovery_is_transport_only_then_next_generate_proves_route_ready():
    now = [0.0]
    probe = AsyncMock(return_value=True)
    gateway = client(AsyncMock(side_effect=[httpx.ConnectError("down"), response("route ready")]))
    direct = client(AsyncMock(return_value=response("direct fallback")))
    router = GeminiRoutingService(
        gateway,
        direct,
        gateway_url="https://gateway.invalid/v1/project/name",
        monotonic_fn=lambda: now[0],
        probe=probe,
    )

    assert (await router.generate_content(model="m", contents="first")).text == "direct fallback"
    router._closing = True  # Disable the real-time background wait; exercise one probe deterministically.
    router._closing = False
    assert await router.recover_gateway_once() is True
    assert router.state.gateway_transport.state == "half_open"
    assert router.state.gateway_transport_reachable is True
    assert router.state.gateway_route_ready is None
    assert router.state.quota_cooldown_until == 0
    assert router.state.preferred_route is Route.GATEWAY

    assert (await router.generate_content(model="m", contents="second")).text == "route ready"
    assert router.state.gateway_route_ready is True
    assert router.state.gateway_transport.state == "closed"
    assert probe.await_count == 1
    await router.close()


@pytest.mark.asyncio
async def test_gateway_idle_recovery_triggers_only_after_60_seconds_and_has_no_generation_probe():
    now = [0.0]
    probe_started = asyncio.Event()

    async def probe():
        probe_started.set()
        return True

    gateway = client(AsyncMock(side_effect=[httpx.ConnectError("gateway down"), response("recovered")]))
    direct = client(AsyncMock(return_value=response("direct response")))
    router = GeminiRoutingService(
        gateway, direct, gateway_url="https://gateway.invalid/v1/project/name",
        monotonic_fn=lambda: now[0], probe=probe,
    )

    assert (await router.generate_content(model="m", contents="first")).text == "direct response"
    assert router.state.direct_in_use is True
    await asyncio.sleep(0)  # Let the one shared recovery task reach its bounded wait.

    now[0] = 60.0
    router._activity_event.set()
    await asyncio.sleep(0.02)
    assert not probe_started.is_set()
    assert gateway.aio.models.generate_content.await_count == 1
    assert direct.aio.models.generate_content.await_count == 1

    now[0] = 60.01
    router._activity_event.set()
    await asyncio.wait_for(probe_started.wait(), timeout=1)
    for _ in range(10):
        if router.state.gateway_transport.state == "half_open":
            break
        await asyncio.sleep(0)
    assert router.state.gateway_transport.state == "half_open"
    assert router.state.direct_in_use is False
    assert gateway.aio.models.generate_content.await_count == 1
    assert direct.aio.models.generate_content.await_count == 1

    assert (await router.generate_content(model="m", contents="next")).text == "recovered"
    assert gateway.aio.models.generate_content.await_count == 2
    assert direct.aio.models.generate_content.await_count == 1
    await router.close()


@pytest.mark.asyncio
async def test_gateway_half_open_request_failure_is_classified_without_direct_or_false_recovery():
    now = [100.0]
    gateway_error = api_error(429, provider_code="RESOURCE_EXHAUSTED", message="per-minute rate limit")
    gateway = client(AsyncMock(side_effect=gateway_error))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(
        gateway, direct, gateway_url="https://gateway.invalid/v1/project/name",
        monotonic_fn=lambda: now[0], probe=AsyncMock(return_value=True),
    )
    router.state.gateway_transport.state = "open"
    router._next_recovery_at = 0
    assert await router.recover_gateway_once() is True

    with pytest.raises(genai_errors.APIError):
        await router.generate_content(model="m", contents="half-open")

    assert router.state.gateway_transport.state == "half_open"
    assert router.state.gateway_route_ready is None
    assert router.state.rate_cooldown_until > now[0]
    assert gateway.aio.models.generate_content.await_count == 1
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


@pytest.mark.asyncio
async def test_gateway_half_open_transport_failure_reopens_with_bounded_backoff_and_one_direct_retry():
    now = [0.0]
    gateway = client(AsyncMock(side_effect=[
        httpx.ConnectError("initial Gateway connect failed"),
        httpx.ConnectError("half-open Gateway connect failed"),
    ]))
    direct = client(AsyncMock(return_value=response("direct")))
    router = GeminiRoutingService(
        gateway, direct, gateway_url="https://gateway.invalid/v1/project/name",
        monotonic_fn=lambda: now[0], probe=AsyncMock(return_value=True),
    )

    assert (await router.generate_content(model="m", contents="initial")).text == "direct"
    assert await router.recover_gateway_once() is True
    assert router.state.gateway_transport.state == "half_open"
    now[0] = 1.0

    assert (await router.generate_content(model="m", contents="half-open")).text == "direct"
    assert router.state.gateway_transport.state == "open"
    assert router.state.gateway_transport.failures == 2
    assert router.state.gateway_transport.backoff_seconds == 120.0
    assert router._next_recovery_at == 121.0
    assert gateway.aio.models.generate_content.await_count == 2
    assert direct.aio.models.generate_content.await_count == 2
    await router.close()


@pytest.mark.asyncio
async def test_gateway_transport_probe_failure_keeps_breaker_open_and_exponentially_backs_off():
    now = [100.0]
    probe = AsyncMock(return_value=False)
    router = GeminiRoutingService(
        client(AsyncMock()), client(AsyncMock()), gateway_url="https://gateway.invalid",
        monotonic_fn=lambda: now[0], probe=probe,
    )
    router.state.gateway_transport.state = "open"

    assert await router.recover_gateway_once() is False
    assert router.state.gateway_transport.state == "open"
    assert router.state.gateway_transport.backoff_seconds == 120.0
    assert router.state.gateway_transport.open_until == 220.0
    assert router._next_recovery_at == 220.0
    assert router.recovery_due(now=160.01)  # One idle recovery is allowed after >60s.
    assert not router.recovery_due(now=160.0)
    assert probe.await_count == 1
    await router.close()


@pytest.mark.asyncio
async def test_gateway_half_open_allows_one_in_flight_generation_only():
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gateway_request(**_kwargs):
        entered.set()
        await release.wait()
        return response("gateway recovered")

    gateway = client(AsyncMock(side_effect=gateway_request))
    direct = client(AsyncMock(return_value=response("must not run")))
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid")
    router.state.gateway_transport.state = "half_open"
    first = asyncio.create_task(router.generate_content(model="m", contents="half-open probe"))
    await entered.wait()

    with pytest.raises(GeminiResponseError) as busy:
        await router.generate_content(model="m", contents="bounded concurrent request")
    assert busy.value.classification.kind is FailureKind.ROUTE_BUSY
    assert gateway.aio.models.generate_content.await_count == 1
    direct.aio.models.generate_content.assert_not_awaited()

    release.set()
    assert (await first).text == "gateway recovered"
    assert router.state.gateway_transport.state == "closed"
    assert router.state.gateway_route_ready is True
    await router.close()


@pytest.mark.asyncio
async def test_gateway_and_direct_transport_breakers_are_independent_and_direct_call_is_bounded():
    now = [1.0]
    gateway = client(AsyncMock(side_effect=httpx.ConnectError("gateway connect failed")))
    direct = client(AsyncMock(side_effect=[httpx.ConnectError("direct connect failed"), response("direct recovered")]))
    router = GeminiRoutingService(
        gateway, direct, gateway_url="https://gateway.invalid/v1/project/name",
        monotonic_fn=lambda: now[0], probe=AsyncMock(return_value=False),
    )

    with pytest.raises(httpx.ConnectError):
        await router.generate_content(model="m", contents="first")
    assert router.state.gateway_transport.state == "open"
    assert router.state.direct_transport.state == "open"
    assert gateway.aio.models.generate_content.await_count == 1
    assert direct.aio.models.generate_content.await_count == 1

    with pytest.raises(GeminiResponseError) as busy:
        await router.generate_content(model="m", contents="too soon")
    assert busy.value.classification.kind is FailureKind.ROUTE_BUSY
    assert gateway.aio.models.generate_content.await_count == 1
    assert direct.aio.models.generate_content.await_count == 1

    now[0] = router.state.direct_transport.open_until + 0.01
    assert (await router.generate_content(model="m", contents="half-open direct")).text == "direct recovered"
    assert router.state.gateway_transport.state == "open"
    assert router.state.direct_transport.state == "closed"
    assert gateway.aio.models.generate_content.await_count == 1
    assert direct.aio.models.generate_content.await_count == 2
    await router.close()


@pytest.mark.asyncio
async def test_gateway_recovery_probes_are_serialized_even_if_called_concurrently():
    entered = asyncio.Event()
    release = asyncio.Event()

    async def probe():
        entered.set()
        await release.wait()
        return True

    router = GeminiRoutingService(
        client(AsyncMock()), client(AsyncMock()), gateway_url="https://gateway.invalid", probe=probe,
    )
    router.state.gateway_transport.state = "open"
    first = asyncio.create_task(router.recover_gateway_once())
    await entered.wait()
    second = asyncio.create_task(router.recover_gateway_once())
    await asyncio.sleep(0)
    release.set()

    assert await asyncio.gather(first, second) == [True, True]
    assert router.state.recovery_status == "transport_reachable"
    await router.close()


def test_half_open_schedule_bounds_continuous_traffic_and_has_strict_idle_threshold():
    router = GeminiRoutingService(client(AsyncMock()), client(AsyncMock()), gateway_url="https://gateway.invalid")
    router.state.gateway_transport.state = "open"
    router.state.last_activity_monotonic = 0.0
    router._next_recovery_at = 60.0

    assert not router.recovery_due(now=30.0)
    assert not router.recovery_due(now=59.0)
    assert router.recovery_due(now=60.01)
    router._next_recovery_at = 300.0
    router.state.last_activity_monotonic = 100.0
    assert not router.recovery_due(now=160.0)
    assert router.recovery_due(now=160.01)
    router._last_idle_probe_activity = 100.0
    assert not router.recovery_due(now=161.0)


@pytest.mark.asyncio
async def test_close_cancels_recovery_task_drains_requests_and_closes_both_clients():
    gateway = client(AsyncMock(return_value=response("ok")))
    direct = client(AsyncMock(return_value=response("ok")))
    gateway.aio.aclose = AsyncMock()
    direct.aio.aclose = AsyncMock()
    router = GeminiRoutingService(gateway, direct, gateway_url="https://gateway.invalid")
    router.state.gateway_transport.state = "open"
    router._ensure_recovery_task()
    task = router._recovery_task

    await router.close()

    assert task.cancelled() or task.done()
    gateway.aio.aclose.assert_awaited_once()
    direct.aio.aclose.assert_awaited_once()
    assert router.state.recovery_status == "shutdown"

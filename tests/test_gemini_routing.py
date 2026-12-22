from __future__ import annotations

import asyncio
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from google.genai import errors as genai_errors

from app.core.gemini_routing import (
    ErrorClassification,
    FailureKind,
    GeminiResponseError,
    GeminiRoutingService,
    Route,
    RoutingDecision,
    classify_exception,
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
@pytest.mark.parametrize("status,provider_code,headers,kind", [
    (400, "INVALID_ARGUMENT", {}, FailureKind.HTTP_REQUEST),
    (401, "UNAUTHENTICATED", {}, FailureKind.AUTH),
    (403, "PERMISSION_DENIED", {}, FailureKind.POLICY),
    (404, "NOT_FOUND", {}, FailureKind.MODEL),
    (413, "", {}, FailureKind.CONTEXT_LIMIT),
    (429, "RESOURCE_EXHAUSTED", {}, FailureKind.RATE_LIMIT),
    (429, 2018, {"cf-aig-request-id": "gw-id"}, FailureKind.QUOTA),
    (500, "INTERNAL", {"cf-aig-request-id": "gateway-path"}, FailureKind.UPSTREAM),
    (502, "", {}, FailureKind.UPSTREAM),
    (503, "", {"cf-aig-request-id": "gateway-path"}, FailureKind.UPSTREAM),
    (504, "", {"cf-aig-error-type": "gateway_connect"}, FailureKind.TCP_CONNECT),
])
async def test_provider_http_errors_are_classified_and_only_explicit_gateway_transport_fails_over(
    status, provider_code, headers, kind,
):
    gateway = client(AsyncMock(side_effect=api_error(status, provider_code=provider_code, headers=headers)))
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
    direct.aio.models.generate_content.assert_not_awaited()
    await router.close()


def test_retry_after_metadata_marks_exact_or_unknown_without_inventing_reset():
    known = classify_exception(
        api_error(429, provider_code=2018, headers={"cf-aig-request-id": "gw", "Retry-After": "12"}),
        route=Route.GATEWAY,
    )
    unknown = classify_exception(api_error(429, provider_code="RESOURCE_EXHAUSTED"), route=Route.GATEWAY)

    assert known.kind is FailureKind.QUOTA
    assert known.retry_after_seconds == 12
    assert known.retry_after_is_exact is True
    assert unknown.kind is FailureKind.RATE_LIMIT
    assert unknown.retry_after_seconds is None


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
    assert router.state.gateway_transport_reachable is True
    assert router.state.gateway_route_ready is None
    assert router.state.quota_cooldown_until == 0
    assert router.state.preferred_route is Route.GATEWAY

    assert (await router.generate_content(model="m", contents="second")).text == "route ready"
    assert router.state.gateway_route_ready is True
    assert probe.await_count == 1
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

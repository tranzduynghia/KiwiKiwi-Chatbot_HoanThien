"""Shared, bounded routing around the official Google GenAI Generate Content API.

The configured primary endpoint is always tried first. A second request is allowed only
when the primary Gateway connection failed before an upstream response in a way that
identifies DNS, TCP connect, TLS, or connection-reset transport failure. Provider and
request failures are never rerouted.
"""

from __future__ import annotations

import asyncio
import email.utils
import enum
import errno
import hashlib
import json
import logging
import socket
import ssl
import time
from dataclasses import dataclass, field
from datetime import timezone
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("gemini-bot.routing")

GATEWAY_IDLE_RECOVERY_SECONDS = 60.0
RECOVERY_INITIAL_BACKOFF_SECONDS = 60.0
RECOVERY_MAX_BACKOFF_SECONDS = 300.0
QUOTA_RECHECK_SECONDS = 60.0
MAX_COOLDOWN_SECONDS = 24 * 60 * 60.0


class Route(str, enum.Enum):
    GATEWAY = "gateway"
    DIRECT = "direct"


class RoutingDecision(str, enum.Enum):
    USE_CACHED_AI_ADVISORY = "USE_CACHED_AI_ADVISORY"
    USE_GATEWAY = "USE_GATEWAY"
    USE_DIRECT = "USE_DIRECT"
    USE_RULE_BASED_ADVISORY = "USE_RULE_BASED_ADVISORY"


class FailureKind(str, enum.Enum):
    DNS = "dns_transport"
    TCP_CONNECT = "tcp_connect_transport"
    TLS = "tls_transport"
    CONNECTION_RESET = "connection_reset_transport"
    READ_TIMEOUT = "upstream_read_timeout"
    HTTP_REQUEST = "request_error"
    CONTEXT_LIMIT = "context_or_payload_limit"
    INPUT_LIMIT = "input_token_limit"
    OUTPUT_LIMIT = "output_token_limit"
    ROUTE_BUSY = "route_half_open_busy"
    AUTH = "authentication_error"
    PERMISSION = "permission_error"
    POLICY = "policy_error"
    MODEL = "invalid_or_unavailable_model"
    RATE_LIMIT = "rate_limit"
    QUOTA = "quota_exhausted"
    UPSTREAM = "upstream_error"
    SAFETY = "safety_block"
    TRUNCATED = "truncated_output"
    EMPTY = "empty_output"
    INVALID_RESPONSE = "invalid_response"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ErrorClassification:
    kind: FailureKind
    source: str
    scope: str
    route: Route
    status: int | None = None
    retry_after_seconds: float | None = None
    retry_after_is_exact: bool = False
    provider_code: str | None = None
    provider_request_id: str | None = None
    finish_reason: str | None = None
    detail: str | None = None

    @property
    def permits_direct_fallback(self) -> bool:
        return self.route is Route.GATEWAY and self.kind in {
            FailureKind.DNS,
            FailureKind.TCP_CONNECT,
            FailureKind.TLS,
            FailureKind.CONNECTION_RESET,
        }


class GeminiResponseError(RuntimeError):
    """An HTTP-success Generate Content response that cannot be safely consumed."""

    def __init__(self, classification: ErrorClassification):
        self.classification = classification
        super().__init__(classification.kind.value)


@dataclass(frozen=True, slots=True)
class AvailabilityCheck:
    decision: RoutingDecision
    model: str
    source: str
    reason: str
    last_advisory_outcome: str = "not_attempted"


@dataclass(slots=True)
class _Circuit:
    failures: int = 0
    open_until: float = 0.0
    backoff_seconds: float = RECOVERY_INITIAL_BACKOFF_SECONDS
    state: str = "closed"
    half_open_in_flight: bool = False


@dataclass(slots=True)
class RoutingState:
    """Independent in-process state; no fields imply Google provider availability."""

    gateway_transport: _Circuit = field(default_factory=_Circuit)
    direct_transport: _Circuit = field(default_factory=_Circuit)
    rate_cooldown_until: float = 0.0
    quota_cooldown_until: float = 0.0
    quota_reset_is_exact: bool = False
    gateway_limit_status: str | None = None
    gateway_policy_status: str | None = None
    config_status: str = "valid"
    model_status: dict[str, str] = field(default_factory=dict)
    recovery_status: str = "idle"
    gateway_transport_reachable: bool | None = None
    gateway_route_ready: bool | None = None
    direct_in_use: bool = False
    preferred_route: Route = Route.GATEWAY
    active_requests: int = 0
    last_activity_monotonic: float = 0.0
    last_error: ErrorClassification | None = None
    last_advisory_model: str | None = None
    last_advisory_outcome: str = "not_attempted"


def _enum_text(value: Any) -> str:
    if value is None:
        return ""
    name = getattr(value, "name", None)
    raw = name if isinstance(name, str) else getattr(value, "value", value)
    text = str(raw).rsplit(".", 1)[-1].upper()
    return text.removeprefix("FINISH_REASON_")


def _header(headers: Any, *names: str) -> str | None:
    if headers is None:
        return None
    for name in names:
        try:
            value = headers.get(name)
        except (AttributeError, TypeError):
            value = None
        if value is not None and str(value).strip():
            return str(value).strip()[:160]
    return None


def _retry_after(response: Any, *, now_wall: float | None = None) -> tuple[float | None, bool]:
    headers = getattr(response, "headers", None)
    raw = _header(headers, "retry-after")
    reset_header = False
    millis_header = False
    if raw is None:
        raw = _header(headers, "retry-after-ms")
        millis_header = raw is not None
    if raw is None:
        raw = _header(headers, "x-ratelimit-reset", "x-rate-limit-reset")
        reset_header = raw is not None
    if raw is None:
        return None, False
    try:
        number = float(raw)
        if millis_header:
            seconds = number / 1000.0
        elif reset_header:
            seconds = number - (time.time() if now_wall is None else now_wall)
        else:
            seconds = number
    except (TypeError, ValueError, OverflowError):
        try:
            when = email.utils.parsedate_to_datetime(raw)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            seconds = when.timestamp() - (time.time() if now_wall is None else now_wall)
        except (TypeError, ValueError, OverflowError):
            # Some APIs encode reset as Unix seconds rather than an HTTP date.
            try:
                seconds = float(raw) - (time.time() if now_wall is None else now_wall)
            except (TypeError, ValueError, OverflowError):
                return None, False
    if not (0.0 <= seconds < float("inf")):
        return None, False
    return min(seconds, MAX_COOLDOWN_SECONDS), True


def _walk_exception(exc: BaseException) -> tuple[BaseException, ...]:
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    result: list[BaseException] = []
    while pending and len(result) < 8:
        item = pending.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        result.append(item)
        for nested in (item.__cause__, item.__context__):
            if isinstance(nested, BaseException):
                pending.append(nested)
        nested = getattr(item, "__cause__", None)
        if isinstance(nested, BaseException):
            pending.append(nested)
    return tuple(result)


def classify_exception(exc: BaseException, *, route: Route, source: str = "unknown") -> ErrorClassification:
    """Classify actual SDK/transport metadata without guessing from generic status alone."""
    tagged = getattr(exc, "_gemini_error_classification", None)
    if isinstance(tagged, ErrorClassification) and tagged.route is route:
        return tagged
    nested = _walk_exception(exc)
    try:
        from google.genai.errors import APIError
    except ImportError:  # Import is present in production; keeping pure classifiers testable.
        APIError = ()  # type: ignore[assignment,misc]
    api_error = exc if APIError and isinstance(exc, APIError) else None
    if api_error is not None:
        status = getattr(api_error, "code", None)
        status = status if isinstance(status, int) else None
        response = getattr(api_error, "response", None)
        headers = getattr(response, "headers", None)
        details = getattr(api_error, "details", None)
        error = details.get("error", details) if isinstance(details, dict) else {}
        provider_code = None
        message = str(getattr(api_error, "message", "") or "")[:800]
        if isinstance(error, dict):
            raw_code = error.get("status") or error.get("reason") or error.get("code")
            if isinstance(raw_code, (str, int)) and str(raw_code) != str(status):
                provider_code = str(raw_code)[:80]
            message = str(error.get("message") or message)[:800]
        gateway_request_id = _header(headers, "cf-aig-request-id")
        google_request_id = _header(headers, "x-goog-request-id", "x-guploader-uploadid")
        provider_request_id = gateway_request_id or google_request_id
        retry_after, exact = _retry_after(response)
        body_hint = message.casefold()
        # AI Gateway's documented unified-billing code identifies a Gateway limit;
        # a generic 429 or mere Gateway request ID does not identify who limited it.
        gateway_limit = provider_code == "2018" and gateway_request_id is not None
        source_name = (
            "cloudflare_ai_gateway" if gateway_limit else
            "google_gemini_api" if google_request_id else
            "gateway_path_source_unknown" if gateway_request_id else source
        )
        context_hint = any(term in body_hint for term in (
            "context length", "context window", "context limit", "context exceeds", "too many tokens",
        ))
        input_limit_hint = any(term in body_hint for term in (
            "input token", "prompt token", "input_tokens", "input limit",
        ))
        output_limit_hint = any(term in body_hint for term in (
            "output token", "maximum output", "max output", "output_tokens",
        ))
        if status == 413 or (status == 400 and context_hint):
            kind, scope = FailureKind.CONTEXT_LIMIT, "request_or_context"
        elif status == 400 and input_limit_hint:
            kind, scope = FailureKind.INPUT_LIMIT, "input"
        elif status == 400 and output_limit_hint:
            kind, scope = FailureKind.OUTPUT_LIMIT, "output"
        elif status == 400:
            kind, scope = FailureKind.HTTP_REQUEST, "request"
        elif status == 401:
            kind, scope = FailureKind.AUTH, "credentials"
        elif status == 403:
            permission_denied = (
                (provider_code or "").casefold() == "permission_denied"
                or "permission denied" in body_hint
            )
            kind, scope = (
                (FailureKind.PERMISSION, "permission")
                if permission_denied else (FailureKind.POLICY, "account_or_gateway_policy")
            )
        elif status == 404:
            kind, scope = FailureKind.MODEL, "model_or_endpoint"
        elif status == 429:
            known_quota = gateway_limit or (
                provider_code == "RESOURCE_EXHAUSTED"
                and any(term in body_hint for term in ("quota", "per day", "perday", "limit: 0"))
            )
            kind, scope = (FailureKind.QUOTA, "provider_quota") if known_quota else (FailureKind.RATE_LIMIT, "provider_rate_limit")
        elif status in (500, 502, 503, 504):
            # These status codes can also be passed through from Google. Only a
            # established Gateway-connect marker makes the response transport-eligible.
            transport_marker = _header(headers, "cf-aig-error-type")
            normalized_transport_marker = (transport_marker or "").casefold().replace("-", "_").strip()
            gateway_transport_failure = (
                status in (502, 503, 504) and normalized_transport_marker == "gateway_connect"
            )
            kind = FailureKind.TCP_CONNECT if gateway_transport_failure else FailureKind.UPSTREAM
            scope = "gateway_transport" if gateway_transport_failure else "upstream"
            if gateway_transport_failure:
                source_name = "cloudflare_ai_gateway"
        else:
            kind, scope = FailureKind.UNKNOWN, "provider"
        return ErrorClassification(
            kind, source_name, scope, route, status, retry_after, exact, provider_code,
            provider_request_id, detail=message or None,
        )

    for item in nested:
        if isinstance(item, socket.gaierror):
            return ErrorClassification(FailureKind.DNS, source, "gateway_transport", route)
        if isinstance(item, ssl.SSLError):
            return ErrorClassification(FailureKind.TLS, source, "gateway_transport", route)
    for item in nested:
        if isinstance(item, (httpx.ReadTimeout, asyncio.TimeoutError, TimeoutError)):
            # A read/total timeout does not prove the Gateway failed before upstream.
            return ErrorClassification(FailureKind.READ_TIMEOUT, source, "upstream_or_unknown", route)
        if isinstance(item, (httpx.ConnectTimeout,)):
            return ErrorClassification(FailureKind.TCP_CONNECT, source, "gateway_transport", route)
        if isinstance(item, (httpx.ConnectError, ConnectionRefusedError)):
            return ErrorClassification(FailureKind.TCP_CONNECT, source, "gateway_transport", route)
        if isinstance(item, (httpx.RemoteProtocolError, ConnectionResetError)):
            text = str(item).casefold()
            if isinstance(item, ConnectionResetError) or "reset" in text or "server disconnected" in text:
                return ErrorClassification(FailureKind.CONNECTION_RESET, source, "gateway_transport", route)
        if isinstance(item, OSError):
            if item.errno == errno.ECONNRESET:
                return ErrorClassification(FailureKind.CONNECTION_RESET, source, "gateway_transport", route)
            if item.errno in (errno.ECONNREFUSED, errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH):
                return ErrorClassification(FailureKind.TCP_CONNECT, source, "gateway_transport", route)
    return ErrorClassification(FailureKind.UNKNOWN, source, "unknown", route, detail=type(exc).__name__)


def _attach_classification(exc: BaseException, classification: ErrorClassification) -> None:
    try:
        setattr(exc, "_gemini_error_classification", classification)
    except (AttributeError, TypeError):
        pass


def _first_candidate_parts(response: Any) -> Any:
    candidates = getattr(response, "candidates", None) or ()
    candidate = candidates[0] if candidates else None
    content = getattr(candidate, "content", None)
    return getattr(content, "parts", None) or ()


def extract_first_candidate_function_calls(response: Any) -> tuple[Any, ...]:
    """Return the first candidate's original function-call objects in part order."""
    return tuple(
        function_call
        for part in _first_candidate_parts(response)
        if (function_call := getattr(part, "function_call", None)) is not None
    )


def _first_candidate_has_function_call(response: Any) -> bool:
    return bool(extract_first_candidate_function_calls(response))


def extract_response_text(response: Any) -> str | None:
    """Join only non-thought text parts from candidate 0 without touching SDK ``response.text``."""
    text_parts: list[str] = []
    has_text_part = False
    for part in _first_candidate_parts(response):
        text = getattr(part, "text", None)
        if isinstance(text, str) and not getattr(part, "thought", False):
            text_parts.append(text)
            has_text_part = True
    return "".join(text_parts) if has_text_part else None


def _validate_generate_content_response(response: Any, *, route: Route, source: str) -> None:
    feedback = getattr(response, "prompt_feedback", None)
    prompt_block = _enum_text(getattr(feedback, "block_reason", None))
    candidates = getattr(response, "candidates", None) or ()
    candidate = candidates[0] if candidates else None
    if prompt_block and prompt_block not in {"NONE", "0"}:
        raise GeminiResponseError(ErrorClassification(
            FailureKind.SAFETY, source, "safety", route, finish_reason=prompt_block,
        ))
    finish_reason = _enum_text(getattr(candidate, "finish_reason", None))
    has_function_call = _first_candidate_has_function_call(response)
    has_candidate_content = False
    for part in _first_candidate_parts(response):
        if getattr(part, "function_call", None) is not None:
            has_candidate_content = True
        part_text = getattr(part, "text", None)
        if isinstance(part_text, str) and part_text and not getattr(part, "thought", False):
            has_candidate_content = True
    if finish_reason in {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION"}:
        raise GeminiResponseError(ErrorClassification(
            FailureKind.SAFETY, source, "safety", route, finish_reason=finish_reason,
        ))
    if finish_reason == "MAX_TOKENS":
        raise GeminiResponseError(ErrorClassification(
            FailureKind.TRUNCATED, source, "output", route, finish_reason=finish_reason,
        ))
    text = extract_response_text(response)
    if not has_function_call and not has_candidate_content and not (isinstance(text, str) and text.strip()):
        raise GeminiResponseError(ErrorClassification(FailureKind.EMPTY, source, "output", route))


class _RoutedModels:
    def __init__(self, router: "GeminiRoutingService") -> None:
        self._router = router

    async def generate_content(self, *args: Any, **kwargs: Any) -> Any:
        return await self._router.generate_content(*args, **kwargs)


class _RoutedAio:
    def __init__(self, router: "GeminiRoutingService") -> None:
        self.models = _RoutedModels(router)


class RoutedGeminiClient:
    """Small compatibility facade that keeps all app generation on one routing seam."""

    def __init__(self, router: "GeminiRoutingService") -> None:
        self.aio = _RoutedAio(router)

    def set_gateway_client(self, client: Any) -> None:
        self.aio.models._router.set_gateway_client(client)


class GeminiRoutingService:
    """Gateway-first Generate Content router with isolated breakers and recovery state."""

    def __init__(
        self,
        gateway_client: Any,
        direct_client: Any = None,
        *,
        gateway_url: str = "",
        monotonic_fn: Callable[[], float] = time.monotonic,
        probe: Callable[[], Any] | None = None,
    ) -> None:
        self._gateway_client = gateway_client
        self._direct_client = direct_client
        self._gateway_url = gateway_url.strip()
        parsed = urlsplit(self._gateway_url)
        self._gateway_host = parsed.hostname or ""
        self._gateway_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._gateway_tls = parsed.scheme.casefold() == "https"
        self._gateway_configured = bool(self._gateway_url)
        self._monotonic = monotonic_fn
        self._probe = probe
        self.state = RoutingState(last_activity_monotonic=monotonic_fn())
        self._state_lock = asyncio.Lock()
        self._recovery_lock = asyncio.Lock()
        self._idle_condition = asyncio.Condition()
        self._activity_event = asyncio.Event()
        self._recovery_task: asyncio.Task[None] | None = None
        self._closing = False
        self._next_recovery_at = 0.0
        self._last_idle_probe_activity = -1.0

    @property
    def client(self) -> RoutedGeminiClient:
        return RoutedGeminiClient(self)

    @property
    def direct_enabled(self) -> bool:
        return self._client_ready(self._direct_client) and self._gateway_configured

    @staticmethod
    def _client_ready(client: Any) -> bool:
        try:
            return callable(client.aio.models.generate_content)
        except (AttributeError, TypeError):
            return False

    def set_gateway_client(self, client: Any) -> None:
        """Swap the primary client after an outbound-proxy reconfiguration."""
        self._gateway_client = client

    def record_advisory_outcome(self, model: str, outcome: str) -> None:
        """Record the real weather-advisor result without changing transport breakers."""
        allowed = {
            "success", "cached_success", "availability_fallback", "input_limit_fallback",
            "generation_fallback", "validation_fallback",
        }
        safe_outcome = outcome if outcome in allowed else "unknown"
        self.state.last_advisory_model = str(model or "")[:120] or None
        self.state.last_advisory_outcome = safe_outcome

    def _availability(
        self, decision: RoutingDecision, model: str, source: str, reason: str,
    ) -> AvailabilityCheck:
        return AvailabilityCheck(
            decision, model, source, reason, self.state.last_advisory_outcome,
        )

    async def availability_check(self, model: str, *, cached: bool = False) -> AvailabilityCheck:
        """Return a per-request decision; this is a state check, not a health claim."""
        model = str(model or "").strip()
        now = self._monotonic()
        if self.state.gateway_transport.state == "open" and self.direct_enabled:
            self._ensure_recovery_task()
        if (
            not model
            or self.state.config_status != "valid"
            or self.state.model_status.get(model) == "invalid"
            or not self._client_ready(self._gateway_client)
        ):
            return self._availability(
                RoutingDecision.USE_RULE_BASED_ADVISORY, model, "local_state",
                "configuration_or_model_unavailable",
            )
        if cached:
            return self._availability(
                RoutingDecision.USE_CACHED_AI_ADVISORY, model, "bounded_cache", "cache_hit_after_state_check",
            )
        if self.state.quota_cooldown_until > now or self.state.rate_cooldown_until > now:
            return self._availability(
                RoutingDecision.USE_RULE_BASED_ADVISORY, model, "provider_metadata", "provider_cooldown",
            )
        if self.state.gateway_transport.state == "open":
            direct = self.state.direct_transport
            direct_available = (
                self.direct_enabled
                and (
                    direct.state == "closed"
                    or (direct.state == "open" and direct.open_until <= now)
                    or (direct.state == "half_open" and not direct.half_open_in_flight)
                )
            )
            if direct_available:
                return self._availability(
                    RoutingDecision.USE_DIRECT, model, "gateway_transport_breaker", "gateway_transport_open",
                )
            return self._availability(
                RoutingDecision.USE_RULE_BASED_ADVISORY, model, "local_state", "transport_routes_unavailable",
            )
        if self.state.gateway_transport.state == "half_open":
            if self.state.gateway_transport.half_open_in_flight:
                return self._availability(
                    RoutingDecision.USE_RULE_BASED_ADVISORY, model, "local_state", "gateway_half_open_busy",
                )
            return self._availability(
                RoutingDecision.USE_GATEWAY, model, "gateway_half_open", "gateway_transport_reachable",
            )
        return self._availability(
            RoutingDecision.USE_GATEWAY, model, "primary_route", "gateway_preferred",
        )

    async def generate_content(self, *args: Any, **kwargs: Any) -> Any:
        model = str(kwargs.get("model") or (args[0] if args else ""))
        now = self._monotonic()
        gateway_half_open = False
        direct_half_open = False
        async with self._state_lock:
            if self.state.quota_cooldown_until > now or self.state.rate_cooldown_until > now:
                kind = FailureKind.QUOTA if self.state.quota_cooldown_until > now else FailureKind.RATE_LIMIT
                error = ErrorClassification(kind, "local_provider_cooldown", "provider", Route.GATEWAY)
                self.state.last_error = error
                raise GeminiResponseError(error)
            if self.state.gateway_transport.state == "open":
                route = Route.DIRECT
                if not self._reserve_direct_route(now):
                    error = ErrorClassification(
                        FailureKind.ROUTE_BUSY, "transport_breaker", "transport", route,
                    )
                    raise GeminiResponseError(error)
                direct_half_open = self.state.direct_transport.state == "half_open"
            elif self.state.gateway_transport.state == "half_open":
                route = Route.GATEWAY
                if self.state.gateway_transport.half_open_in_flight:
                    error = ErrorClassification(
                        FailureKind.ROUTE_BUSY, "gateway_transport_breaker", "transport", route,
                    )
                    raise GeminiResponseError(error)
                self.state.gateway_transport.half_open_in_flight = True
                gateway_half_open = True
            else:
                route = Route.GATEWAY
            self.state.active_requests += 1
            self.state.last_activity_monotonic = now
            self._activity_event.set()
        try:
            if route is Route.DIRECT:
                self.state.direct_in_use = True
                return await self._request(self._direct_client, Route.DIRECT, model, args, kwargs)
            try:
                response = await self._request(self._gateway_client, Route.GATEWAY, model, args, kwargs)
                self.state.gateway_route_ready = True
                self.state.gateway_transport_reachable = True
                if gateway_half_open:
                    self.state.gateway_transport = _Circuit(state="closed")
                    self.state.recovery_status = "route_ready"
                    self.state.direct_in_use = False
                elif self.state.recovery_status == "transport_reachable":
                    self.state.recovery_status = "route_ready"
                self.state.preferred_route = Route.GATEWAY
                return response
            except GeminiResponseError:
                raise
            except BaseException as exc:
                classification = classify_exception(
                    exc,
                    route=Route.GATEWAY,
                    source="gateway_path_source_unknown" if self._gateway_configured else "google_gemini_api",
                )
                self.state.last_error = classification
                if not classification.permits_direct_fallback or not self._gateway_configured:
                    self._record_provider_failure(model, classification)
                    _attach_classification(exc, classification)
                    raise
                self._open_gateway_transport(classification)
                async with self._state_lock:
                    if not self._reserve_direct_route(self._monotonic()):
                        _attach_classification(exc, classification)
                        raise
                    direct_half_open = self.state.direct_transport.state == "half_open"
                if not self.direct_enabled:
                    _attach_classification(exc, classification)
                    raise
                self.state.direct_in_use = True
                log.warning("Gemini Gateway transport failed kind=%s; trying the same Generate Content request once via Google API", classification.kind.value)
                try:
                    return await self._request(self._direct_client, Route.DIRECT, model, args, kwargs)
                except BaseException as direct_exc:
                    direct_classification = classify_exception(direct_exc, route=Route.DIRECT, source="google_gemini_api")
                    self.state.last_error = direct_classification
                    _attach_classification(direct_exc, direct_classification)
                    raise
        finally:
            async with self._state_lock:
                if gateway_half_open and self.state.gateway_transport.state == "half_open":
                    self.state.gateway_transport.half_open_in_flight = False
                if direct_half_open and self.state.direct_transport.state == "half_open":
                    self.state.direct_transport.half_open_in_flight = False
                self.state.active_requests = max(0, self.state.active_requests - 1)
                self.state.last_activity_monotonic = self._monotonic()
                self._activity_event.set()
            async with self._idle_condition:
                self._idle_condition.notify_all()

    def _reserve_direct_route(self, now: float) -> bool:
        """Reserve Direct only after Gateway transport failure, with one half-open trial."""
        if not self.direct_enabled:
            return False
        circuit = self.state.direct_transport
        if circuit.state == "open":
            if circuit.open_until > now:
                return False
            circuit.state = "half_open"
        if circuit.state == "half_open":
            if circuit.half_open_in_flight:
                return False
            circuit.half_open_in_flight = True
        return True

    async def _request(self, client: Any, route: Route, model: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        try:
            response = await client.aio.models.generate_content(*args, **kwargs)
            source = "cloudflare_ai_gateway" if route is Route.GATEWAY and self._gateway_configured else "google_gemini_api"
            _validate_generate_content_response(response, route=route, source=source)
            content_config = kwargs.get("config")
            mime_type = (
                content_config.get("response_mime_type")
                if isinstance(content_config, dict)
                else getattr(content_config, "response_mime_type", None)
            )
            if mime_type == "application/json" and not _first_candidate_has_function_call(response):
                try:
                    json.loads(extract_response_text(response) or "")
                except (TypeError, ValueError):
                    raise GeminiResponseError(ErrorClassification(
                        FailureKind.INVALID_RESPONSE, source, "structured_output", route,
                    )) from None
            if route is Route.DIRECT:
                self.state.direct_transport = _Circuit(state="closed")
            return response
        except asyncio.CancelledError:
            raise
        except GeminiResponseError as exc:
            self.state.last_error = exc.classification
            if exc.classification.kind is FailureKind.SAFETY:
                self._record_provider_failure(model, exc.classification)
            raise
        except BaseException as exc:
            classification = classify_exception(
                exc,
                route=route,
                source="gateway_path_source_unknown" if route is Route.GATEWAY and self._gateway_configured else "google_gemini_api",
            )
            self.state.last_error = classification
            self._record_provider_failure(model, classification)
            _attach_classification(exc, classification)
            raise

    def _record_provider_failure(self, model: str, classification: ErrorClassification) -> None:
        now = self._monotonic()
        if classification.route is Route.DIRECT and classification.kind in {
            FailureKind.DNS, FailureKind.TCP_CONNECT, FailureKind.TLS, FailureKind.CONNECTION_RESET,
        }:
            circuit = self.state.direct_transport
            circuit.failures += 1
            was_half_open = circuit.state == "half_open"
            circuit.state = "open"
            circuit.half_open_in_flight = False
            if was_half_open:
                circuit.backoff_seconds = min(
                    RECOVERY_MAX_BACKOFF_SECONDS,
                    max(RECOVERY_INITIAL_BACKOFF_SECONDS, circuit.backoff_seconds * 2),
                )
            circuit.open_until = now + circuit.backoff_seconds
        elif classification.kind is FailureKind.MODEL and model:
            self.state.model_status[model] = "invalid"
        elif classification.kind is FailureKind.QUOTA:
            wait = classification.retry_after_seconds
            self.state.quota_cooldown_until = now + (wait if wait is not None else QUOTA_RECHECK_SECONDS)
            self.state.quota_reset_is_exact = classification.retry_after_is_exact
        elif classification.kind is FailureKind.RATE_LIMIT:
            wait = classification.retry_after_seconds
            self.state.rate_cooldown_until = now + (wait if wait is not None else QUOTA_RECHECK_SECONDS)
        elif classification.kind is FailureKind.POLICY:
            if classification.source == "cloudflare_ai_gateway":
                self.state.gateway_policy_status = "blocked"
        if classification.status in (413, 429) and classification.source == "cloudflare_ai_gateway":
            self.state.gateway_limit_status = classification.kind.value

    def _open_gateway_transport(self, classification: ErrorClassification) -> None:
        now = self._monotonic()
        circuit = self.state.gateway_transport
        was_half_open = circuit.state == "half_open"
        circuit.failures += 1
        circuit.state = "open"
        circuit.half_open_in_flight = False
        if was_half_open:
            circuit.backoff_seconds = min(
                RECOVERY_MAX_BACKOFF_SECONDS,
                max(RECOVERY_INITIAL_BACKOFF_SECONDS, circuit.backoff_seconds * 2),
            )
        circuit.open_until = now + max(1.0, circuit.backoff_seconds)
        self.state.gateway_transport_reachable = False
        self.state.gateway_route_ready = False
        self.state.recovery_status = "waiting_for_probe"
        self.state.direct_in_use = self.direct_enabled
        self.state.last_error = classification
        self.state.preferred_route = Route.DIRECT if self.direct_enabled else Route.GATEWAY
        self._next_recovery_at = now + max(RECOVERY_INITIAL_BACKOFF_SECONDS, circuit.backoff_seconds)
        self._last_idle_probe_activity = -1.0
        self._ensure_recovery_task()

    def _ensure_recovery_task(self) -> None:
        if self._closing or not self.direct_enabled:
            return
        if self._recovery_task is None or self._recovery_task.done():
            try:
                self._recovery_task = asyncio.create_task(self._recovery_loop(), name="gemini-gateway-recovery")
            except RuntimeError:
                self._recovery_task = None

    async def _probe_gateway_transport(self) -> bool:
        if self._probe is not None:
            result = self._probe()
            if hasattr(result, "__await__"):
                result = await result
            return bool(result)
        if not self._gateway_host:
            return False
        ssl_context = ssl.create_default_context() if self._gateway_tls else None
        writer = None
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self._gateway_host,
                    self._gateway_port,
                    ssl=ssl_context,
                    server_hostname=self._gateway_host if self._gateway_tls else None,
                ),
                timeout=4.0,
            )
            return True
        except (OSError, ssl.SSLError, asyncio.TimeoutError):
            return False
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except (OSError, asyncio.CancelledError):
                    pass

    async def recover_gateway_once(self) -> bool:
        """Perform one transport-only check. This does not test a model or provider quota."""
        async with self._recovery_lock:
            if self._closing or self.state.gateway_transport.state != "open":
                return self.state.gateway_transport.state != "open"
            self.state.recovery_status = "probing_transport"
            reachable = await self._probe_gateway_transport()
            now = self._monotonic()
            if reachable:
                previous = self.state.gateway_transport
                self.state.gateway_transport = _Circuit(
                    failures=previous.failures,
                    open_until=0.0,
                    backoff_seconds=previous.backoff_seconds,
                    state="half_open",
                )
                self.state.gateway_transport_reachable = True
                self.state.gateway_route_ready = None
                self.state.preferred_route = Route.GATEWAY
                self.state.recovery_status = "transport_reachable"
                self.state.direct_in_use = False
                self._next_recovery_at = now + RECOVERY_INITIAL_BACKOFF_SECONDS
                log.info("Gemini Gateway host transport is reachable; next API request will prove route readiness")
                return True
            self.state.gateway_transport.failures += 1
            self.state.gateway_transport.state = "open"
            self.state.gateway_transport.backoff_seconds = min(
                RECOVERY_MAX_BACKOFF_SECONDS,
                max(RECOVERY_INITIAL_BACKOFF_SECONDS, self.state.gateway_transport.backoff_seconds * 2),
            )
            self.state.gateway_transport.open_until = now + self.state.gateway_transport.backoff_seconds
            self.state.recovery_status = "transport_backoff"
            self._next_recovery_at = now + self.state.gateway_transport.backoff_seconds
            return False

    def recovery_due(self, *, now: float | None = None) -> bool:
        """Whether the shared task may probe now (idle once, or bounded half-open)."""
        if self.state.gateway_transport.state != "open" or self._closing:
            return False
        current = self._monotonic() if now is None else now
        idle_for = max(0.0, current - self.state.last_activity_monotonic)
        idle_due = (
            idle_for > GATEWAY_IDLE_RECOVERY_SECONDS
            and self._last_idle_probe_activity != self.state.last_activity_monotonic
        )
        return idle_due or current > self._next_recovery_at

    async def _recovery_loop(self) -> None:
        try:
            while not self._closing and self.state.gateway_transport.state == "open":
                now = self._monotonic()
                idle_for = max(0.0, now - self.state.last_activity_monotonic)
                # First half-open check is scheduled 60s after the Gateway failure;
                # subsequent checks obey exponential backoff even if the process has
                # stayed idle the whole time. Continuous traffic cannot postpone this.
                if self.recovery_due(now=now):
                    self._last_idle_probe_activity = self.state.last_activity_monotonic
                    await self.recover_gateway_once()
                    if self.state.gateway_transport.state != "open":
                        return
                    continue
                wait_backoff = max(0.01, self._next_recovery_at - now)
                wait_idle = max(0.01, GATEWAY_IDLE_RECOVERY_SECONDS - idle_for + 0.01)
                self._activity_event.clear()
                try:
                    await asyncio.wait_for(self._activity_event.wait(), timeout=min(wait_backoff, wait_idle))
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        finally:
            if self._closing:
                self.state.recovery_status = "shutdown"

    async def wait_for_idle(self, timeout: float | None = None) -> bool:
        async def wait() -> None:
            async with self._idle_condition:
                await self._idle_condition.wait_for(lambda: self.state.active_requests == 0)

        try:
            await asyncio.wait_for(wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def close(self) -> None:
        """Stop the one recovery task and close only after routed requests have drained."""
        self._closing = True
        self._activity_event.set()
        task = self._recovery_task
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        self.state.recovery_status = "shutdown"
        await self.wait_for_idle(timeout=600.0)
        direct = self._direct_client
        self._direct_client = None
        if direct is not None:
            await _close_client(direct)
        gateway = self._gateway_client
        self._gateway_client = None
        if gateway is not None:
            await _close_client(gateway)


async def _close_client(client: Any) -> None:
    aio_obj = getattr(client, "aio", None)
    aclose = getattr(aio_obj, "aclose", None)
    if callable(aclose):
        try:
            result = aclose()
            if hasattr(result, "__await__"):
                await result
        except Exception:
            log.debug("Could not close retired Gemini async client (%s)", type(client).__name__)
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        try:
            result = close_fn()
            if hasattr(result, "__await__"):
                await result
        except Exception:
            log.debug("Could not close retired Gemini client (%s)", type(client).__name__)


def stable_signature(payload: Any) -> str:
    """Hash bounded JSON-like weather data without retaining provider payloads in cache keys."""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")[:64 * 1024]).hexdigest()

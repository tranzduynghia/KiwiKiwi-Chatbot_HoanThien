"""Dịch vụ gọi Gemini API hỗ trợ ThinkingConfig, Google Search, retry 500/503 và chuyển model dự phòng."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from google.genai import errors as genai_errors
from google.genai import types

from app.core.security import redact_secrets
from app.features.config.validators import sanitize_thinking_budgets
from app.core.warp_proxy import is_proxy_transport_error, is_transient_disconnect_error
from app.features.config.repository import ConfigRepository
from app.features.models.cooldown import ModelCooldownTracker
from app.features.models.metadata import auto_thinking_level_for, version_of
from app.features.models.validators import normalize_model_id
from app.features.legal.urls import get_legal_urls

log = logging.getLogger("gemini-bot.chat")

# Độ trễ backoff (giây) cho tối đa 2 lần thử lại khi gặp lỗi ngắt kết nối tạm thời qua WARP NAT (ServerDisconnectedError / RemoteProtocolError)
TRANSIENT_DISCONNECT_BACKOFFS: tuple[float, ...] = (0.4, 0.8)

# These are the documented thinking levels for the model IDs used by the app.
# Keep the fallback for other Gemini 3+ IDs conservative and clamp to levels
# that are accepted across the current Gemini 3/4 families.
_MODEL_THINKING_LEVELS: dict[str, tuple[str, ...]] = {
    "gemini-helium": ("minimal", "low", "medium", "high", "xhigh"),
    "gemini-4-neon": ("low", "medium", "high", "xhigh"),
    "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
    "gemini-4-carbon": ("low", "medium", "high"),
    "gemini-4-argon": ("low", "medium", "high"),
    "gemini-3.8-flash": ("low", "medium", "high"),
    "gemini-3.1-pro-preview": ("low", "medium", "high"),
    "gemini-3.6-flash": ("minimal", "low", "medium", "high"),
    "gemini-3.5-flash-lite": ("minimal", "low", "medium", "high"),
    "gemini-3.1-flash-lite": ("minimal", "low", "medium", "high"),
}
_DEFAULT_GEMINI_3_LEVELS = ("low", "medium", "high")


def get_tos_policy_links() -> dict[str, str]:
    """Return the Dashboard's current URLs for its ToS, privacy, legal, and community-policy pages."""
    return get_legal_urls()


class GeminiChatService:
    """Đóng gói toàn bộ logic gọi Gemini API, cấu hình suy nghĩ sâu và chuỗi fallback tự động."""

    def __init__(
        self,
        gemini_client: Any,
        config_repo: ConfigRepository,
        model_cooldowns: ModelCooldownTracker,
        *,
        on_proxy_error: Optional[Callable[[Exception], Awaitable[bool]]] = None,
        disconnect_backoffs: tuple[float, ...] = TRANSIENT_DISCONNECT_BACKOFFS,
    ):
        self._gemini = gemini_client
        self._config = config_repo
        self._cooldowns = model_cooldowns
        self._on_proxy_error = on_proxy_error
        self._disconnect_backoffs = tuple(disconnect_backoffs)

    def set_client(self, gemini_client: Any) -> None:
        """Cập nhật nóng đối tượng `genai.Client` khi chuyển đổi định tuyến Outbound giữa Cloudflare WARP và Direct."""
        self._gemini = gemini_client

    def build_thinking_configs(self, model_id: str, level: str) -> list[tuple[str, types.ThinkingConfig]]:
        """Build one API-valid config, using levels on Gemini 3+ and budgets on 2.5 and older."""
        model_id = normalize_model_id(model_id)
        version = version_of(model_id)
        if version >= 3 or model_id in _MODEL_THINKING_LEVELS:
            supported = _MODEL_THINKING_LEVELS.get(model_id, _DEFAULT_GEMINI_3_LEVELS)
            if level == "auto":
                # Keep short /ask turns responsive even when a model's default
                # reasoning depth is high.
                selected = self._clamp_thinking_level(auto_thinking_level_for(model_id) or "low", supported)
                used_level = "auto"
                include_thoughts = False
            else:
                selected = self._clamp_thinking_level(level, supported)
                used_level = selected
                include_thoughts = True
            try:
                return [(used_level, types.ThinkingConfig(
                    thinking_level=selected,
                    include_thoughts=include_thoughts,
                ))]
            except Exception as exc:
                log.warning("SDK không nhận thinking_level=%s: %s", selected, exc)
                return []

        # Models before Gemini 3 use Dashboard token budgets. Do not attach
        # `thinking_budget` to Gemini 3/4 requests: newer APIs reject it.
        if not 0 < version < 3:
            return []
        budgets = sanitize_thinking_budgets(self._config.ask_cfg().get("thinking_budgets") or {})
        overrides = budgets["models"].get(model_id, {})
        effective = {tier: overrides.get(tier, budgets[tier]) for tier in ("low", "medium", "high")}
        tier = level if level in ("low", "medium", "high", "xhigh") else "low"
        budget_val = overrides.get(tier, budgets.get(tier))
        if budget_val is None:
            budget_val = max(effective.values()) if tier == "xhigh" else effective.get(tier, 8192)
        if tier == "xhigh":
            budget_val = overrides.get("xhigh", budget_val)
        try:
            used_level = "auto" if level == "auto" else tier
            return [(used_level, types.ThinkingConfig(
                thinking_budget=budget_val,
                include_thoughts=level != "auto",
            ))]
        except Exception as exc:
            log.warning("Không tạo được ThinkingConfig: %s", exc)
            return []

    @staticmethod
    def _clamp_thinking_level(level: str, supported: tuple[str, ...]) -> str:
        """Clamp Dashboard /ask levels to one accepted by the target model."""
        if level in supported:
            return level
        if level == "xhigh":
            return "high" if "high" in supported else supported[-1]
        if level == "minimal":
            return "low" if "low" in supported else supported[0]
        # Medium/high are always supported by the listed modern families. This
        # fallback also keeps unexpected input away from INVALID_ARGUMENT.
        return "low" if "low" in supported else supported[0]

    async def call_model(
        self,
        model: str,
        contents: list,
        *,
        system: Optional[str],
        thinking_level: Optional[str],
        web_search: bool,
        max_retries: Optional[int] = None,
        timeout_sec: Optional[float] = None,
        deadline: Optional[float] = None,
    ) -> tuple[Any, Optional[str]]:
        """Gọi trực tiếp một model Gemini với hạ bậc thinking (400), thử lại ngắt kết nối tạm thời (ServerDisconnectedError/RemoteProtocolError), fallback Direct khi proxy lỗi và retry 500/503."""
        model = normalize_model_id(model)
        acfg = self._config.ask_cfg()
        retries = max_retries if max_retries is not None else int(acfg.get("max_retries", 3))
        timeout = timeout_sec if timeout_sec is not None else float(acfg.get("gemini_timeout_seconds", 170.0))
        timeout = min(timeout, 45.0)

        attempts: list[tuple[types.GenerateContentConfig, Optional[str]]] = []
        base_kwargs: dict[str, Any] = {"system_instruction": system}
        tools: list[Any] = [get_tos_policy_links]
        if web_search:
            tools.append(types.Tool(google_search=types.GoogleSearch()))
        base_kwargs["tools"] = tools
        if thinking_level:
            for used_level, thinking_cfg in self.build_thinking_configs(model, thinking_level):
                attempts.append((types.GenerateContentConfig(**base_kwargs, thinking_config=thinking_cfg), used_level))
        attempts.append((types.GenerateContentConfig(**base_kwargs), None))

        proxy_fallback_used = False
        for idx, (cfg, thinking_used) in enumerate(attempts):
            retry = 0
            disconnect_retry = 0
            while retry < retries:
                remaining = deadline - time.monotonic() if deadline is not None else timeout
                if deadline is not None and remaining < 10.0:
                    raise asyncio.TimeoutError("Gemini total deadline nearly exhausted")
                try:
                    resp = await asyncio.wait_for(
                        self._gemini.aio.models.generate_content(model=model, contents=contents, config=cfg),
                        timeout=min(timeout, remaining),
                    )
                    return resp, thinking_used
                except genai_errors.APIError as exc:
                    if exc.code in (500, 503) and retry < retries - 1:
                        delay = 2 * (retry + 1)
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining < 10.0:
                                raise asyncio.TimeoutError("Gemini total deadline nearly exhausted")
                            delay = min(delay, remaining - 10.0)
                        await asyncio.sleep(delay)
                        retry += 1
                        continue
                    if exc.code == 400 and idx < len(attempts) - 1:
                        log.info("400 với thinking config, thử lại không thinking: %s", exc.message)
                        break
                    raise
                except asyncio.TimeoutError as exc:
                    if (
                        not proxy_fallback_used
                        and self._on_proxy_error is not None
                        and bool(await self._on_proxy_error(exc))
                    ):
                        proxy_fallback_used = True
                        continue
                    raise
                except Exception as exc:
                    if is_transient_disconnect_error(exc) and disconnect_retry < len(self._disconnect_backoffs):
                        delay = self._disconnect_backoffs[disconnect_retry]
                        disconnect_retry += 1
                        log.warning(
                            "Gemini bị ngắt kết nối tạm thời (%s) — thử lại %d/%d sau %.1fs.",
                            redact_secrets(f"{type(exc).__name__}: {exc}", max_len=140),
                            disconnect_retry,
                            len(self._disconnect_backoffs),
                            delay,
                        )
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining < 10.0:
                                raise asyncio.TimeoutError("Gemini total deadline nearly exhausted")
                            delay = min(delay, remaining - 10.0)
                        await asyncio.sleep(delay)
                        continue
                    if (
                        not proxy_fallback_used
                        and self._on_proxy_error is not None
                        and is_proxy_transport_error(exc)
                    ):
                        remaining = deadline - time.monotonic() if deadline is not None else timeout
                        if remaining < 10.0:
                            raise asyncio.TimeoutError("Gemini total deadline nearly exhausted")
                        fell_back = bool(await asyncio.wait_for(self._on_proxy_error(exc), timeout=min(timeout, remaining)))
                        if fell_back:
                            proxy_fallback_used = True
                            continue
                    raise
        raise RuntimeError("Không gọi được Gemini")

    async def call_with_fallback(
        self,
        chain: list[str],
        contents: list,
        *,
        system: Optional[str],
        thinking_level: Optional[str],
        web_search: bool,
        deadline: Optional[float] = None,
    ) -> tuple[Any, Optional[str], str, dict[str, str]]:
        """Thử tuần tự từng model sẵn sàng trong chuỗi Auto; tự động chuyển model kế tiếp khi gặp lỗi tạm thời."""
        if not chain:
            raise RuntimeError("Không có model nào trong chuỗi dự phòng.")
        chain = list(dict.fromkeys(normalize_model_id(mid) for mid in chain))
        deadline = deadline if deadline is not None else time.monotonic() + 600.0
        max_retries = int(self._config.ask_cfg().get("max_retries", 3))
        errors: dict[str, str] = {}
        ready_models = [mid for mid in chain if self._cooldowns.cooldown_left(mid) <= 0]
        for mid in chain:
            if mid not in ready_models:
                errors[mid] = f"đang chờ phục hồi ~{self._cooldowns.cooldown_left(mid):.0f}s"
        if not ready_models:
            ready_models = [min(chain, key=self._cooldowns.cooldown_left)]

        last_exc: Optional[Exception] = None
        for idx, mid in enumerate(ready_models):
            if deadline - time.monotonic() < 10.0:
                raise asyncio.TimeoutError("Gemini total deadline nearly exhausted")
            is_last = idx == len(ready_models) - 1
            try:
                resp, thinking_used = await self.call_model(
                    mid,
                    contents,
                    system=system,
                    thinking_level=thinking_level,
                    web_search=web_search,
                    max_retries=max_retries if is_last else 1,
                    deadline=deadline,
                )
                self._cooldowns.clear_model(mid)
                return resp, thinking_used, mid, errors
            except (genai_errors.APIError, asyncio.TimeoutError) as exc:
                if isinstance(exc, asyncio.TimeoutError) and (deadline - time.monotonic() < 10.0):
                    raise
                if not self._cooldowns.is_retryable(exc):
                    raise
                self._cooldowns.mark_failure(mid, exc)
                errors[mid] = self._cooldowns.failure_reason(exc)
                last_exc = exc
                log.warning("Model %s lỗi (%s), thử model kế tiếp", mid, errors[mid])
            except Exception as exc:
                if not is_last and (is_proxy_transport_error(exc) or is_transient_disconnect_error(exc)):
                    errors[mid] = redact_secrets(f"{type(exc).__name__}: {exc}", max_len=120)
                    last_exc = exc
                    log.warning("Model %s lỗi kết nối (%s), thử model kế tiếp", mid, errors[mid])
                    continue
                raise
        raise last_exc  # type: ignore[misc]

"""Kho đăng ký model Gemini: tự động khám phá từ API, tính chuỗi Auto và kiểm tra kết nối."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from google.genai import errors as genai_errors

from app.core.settings import DEFAULT_FALLBACK_MODELS
from app.features.config.repository import ConfigRepository
from app.features.models.cooldown import ModelCooldownTracker
from app.features.models.metadata import (
    ModelInfo,
    format_model_display_name,
    is_stable,
    resolve_badge,
    resolve_display_name,
    tier_of,
    version_of,
)
from app.features.models.validators import normalize_model_id

log = logging.getLogger("gemini-bot.models")
MODEL_CATALOG_TTL_SECONDS = 30 * 60


def _try_normalize_model_id(value: Any) -> str:
    try:
        return normalize_model_id(value)
    except (TypeError, ValueError):
        return ""


def _normalize_model_list(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[str] = []
    for value in values:
        model_id = _try_normalize_model_id(value)
        if model_id and model_id not in result:
            result.append(model_id)
    return result


class ModelRegistry:
    """Quản lý danh sách model tải từ Gemini API kết hợp cấu hình động từ MongoDB."""

    def __init__(
        self,
        gemini_client: Any,
        config_repo: ConfigRepository,
        cooldown_tracker: ModelCooldownTracker,
    ):
        self._gemini = gemini_client
        self._config = config_repo
        self._cooldowns = cooldown_tracker
        self.text: list[ModelInfo] = []
        self.updated_at: float = 0.0
        self.last_error: Optional[str] = None
        self._updated_monotonic: float = 0.0
        self._refresh_lock = asyncio.Lock()

    def set_client(self, gemini_client: Any) -> None:
        """Cập nhật nóng đối tượng `genai.Client` khi chuyển đổi định tuyến Outbound giữa Cloudflare WARP và Direct."""
        self._gemini = gemini_client

    async def refresh(self, *, force: bool = False) -> bool:
        """Fetch the Models API catalog, reusing the in-memory result for 30 minutes."""
        if not force and self._catalog_is_fresh():
            return True

        async with self._refresh_lock:
            if not force and self._catalog_is_fresh():
                return True
            discovered: list[ModelInfo] = []
            try:
                pager = await self._gemini.aio.models.list(config={"page_size": 100})
                async for model in pager:
                    capabilities = tuple(str(action) for action in (model.supported_actions or ()))
                    if "generateContent" not in capabilities:
                        continue
                    try:
                        # Models.list returns resource names such as `models/gemini-helium`.
                        # Keep the API identifier, never the official display label, for API calls.
                        model_id = normalize_model_id(model.name or "")
                    except ValueError:
                        continue
                    display_name = str(getattr(model, "display_name", "") or "").strip()
                    if not display_name:
                        display_name = format_model_display_name(model_id)
                    discovered.append(
                        ModelInfo(model_id, display_name, capabilities=capabilities)
                    )
                discovered.sort(key=lambda info: (-version_of(info.id), info.id))
                if not discovered:
                    raise ValueError("Models API returned no models supporting generateContent")
                self.text = discovered
                self.updated_at = time.time()
                self._updated_monotonic = time.monotonic()
                self.last_error = None
                log.info("Loaded %d generateContent models", len(discovered))
                return True
            except Exception as exc:
                from app.core.security import redact_secrets

                self.last_error = redact_secrets(f"{type(exc).__name__}: {exc}", max_len=200)
                log.warning("Could not load model catalog: %s", self.last_error)
                return False

    def _catalog_is_fresh(self) -> bool:
        return bool(
            self.text
            and self._updated_monotonic
            and time.monotonic() - self._updated_monotonic < MODEL_CATALOG_TTL_SECONDS
        )

    @property
    def catalog_ttl_seconds(self) -> int:
        return MODEL_CATALOG_TTL_SECONDS

    def badge_for(self, model_id: str) -> str:
        """Lấy nhãn badge hiệu lực của một model theo cấu hình hiện hành."""
        return resolve_badge(model_id, self._model_override(model_id))

    def display_name_for(self, model_id: str, api_display: str = "") -> str:
        """Lấy tên hiển thị hiệu lực của một model theo cấu hình hiện hành."""
        return resolve_display_name(model_id, self._model_override(model_id), api_display)

    def _model_override(self, model_id: str) -> dict[str, Any]:
        override = self._config.model_override(model_id)
        if override:
            return override
        for configured_id, candidate in (self._config.models_cfg().get("overrides") or {}).items():
            if _try_normalize_model_id(configured_id) == model_id and isinstance(candidate, dict):
                return candidate
        return {}

    def auto_chain(self) -> list[str]:
        """Tính thứ tự model cho chế độ tự động (Auto) từ cấu hình động MongoDB."""
        mcfg = self._config.models_cfg()
        auto_model_chain = _normalize_model_list(mcfg.get("auto_model_chain") or [])
        fallback_text = _normalize_model_list(mcfg.get("fallback_text") or list(DEFAULT_FALLBACK_MODELS)) or list(DEFAULT_FALLBACK_MODELS)
        auto_last = _try_normalize_model_id(mcfg.get("auto_last_model") or "")
        default_text_model = _try_normalize_model_id(mcfg.get("default_text_model") or "")

        if auto_model_chain:
            chain = list(auto_model_chain)
        elif not self.text:
            chain = list(fallback_text)
        else:
            ids = [model.id for model in self.text]
            chain = []
            for tier in ("lite", "flash"):
                pool = [mid for mid in ids if tier_of(mid) == tier]
                if pool:
                    chain.append(max(pool, key=lambda mid: (is_stable(mid), version_of(mid), -len(mid))))
            if auto_last and auto_last not in chain:
                chain.append(auto_last)

        if default_text_model:
            chain = [default_text_model] + [mid for mid in chain if mid != default_text_model]
        return chain or list(fallback_text)

    def default_text(self) -> str:
        """Trả về model ưu tiên đầu tiên trong chuỗi Auto."""
        return self.auto_chain()[0]

    def chain_status_text(self) -> str:
        """Định dạng chuỗi Auto kèm thời gian cooldown còn lại cho lệnh `/status`."""
        parts = []
        for model_id in self.auto_chain():
            left = self._cooldowns.cooldown_left(model_id)
            parts.append(f"`{model_id}`" + (f" ⏳{left:.0f}s" if left > 0 else ""))
        return " → ".join(parts)

    def all_known_models(self) -> list[dict[str, Any]]:
        """Tổng hợp toàn bộ model (API + extra_models + overrides) cho bảng quản trị trên Dashboard."""
        mcfg = self._config.models_cfg()
        hide_pro = bool(mcfg.get("hide_pro_models", True))
        extra_models = _normalize_model_list(mcfg.get("extra_models") or [])
        fallback_text = _normalize_model_list(mcfg.get("fallback_text") or list(DEFAULT_FALLBACK_MODELS)) or list(DEFAULT_FALLBACK_MODELS)
        overrides = mcfg.get("overrides") or {}
        auto_chain_list = self.auto_chain()

        base_map: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        for model in self.text:
            base_map[model.id] = (model.display, "api", model.capabilities)
        if not base_map:
            for mid in fallback_text:
                base_map[mid] = (format_model_display_name(mid), "fallback", ())
        for mid in extra_models:
            if mid not in base_map:
                base_map[mid] = (format_model_display_name(mid), "extra", ())
        for configured_id in overrides:
            mid = _try_normalize_model_id(configured_id)
            if mid and mid not in base_map:
                base_map[mid] = (format_model_display_name(mid), "override", ())

        output = []
        for mid, (api_disp, source, capabilities) in base_map.items():
            override = self._model_override(mid)
            is_extra = mid in extra_models
            hidden_by_rule = self._config.is_model_hidden(mid) or (hide_pro and tier_of(mid) == "pro")
            # Model trong extra_models chỉ ẩn nếu admin đặt tường minh hidden=True trong overrides
            if is_extra and override.get("hidden") is None:
                effective_hidden = False
            else:
                effective_hidden = hidden_by_rule
            output.append({
                "id": mid,
                "api_display": api_disp,
                "display_name": self.display_name_for(mid, api_disp),
                "capabilities": list(capabilities),
                "badge": self.badge_for(mid),
                "source": source,
                "is_extra": is_extra,
                "tier": tier_of(mid) or "other",
                "hidden": effective_hidden,
                "in_auto_chain": mid in auto_chain_list,
                "cooldown_left": round(self._cooldowns.cooldown_left(mid), 1),
                "override": override,
            })
        output.sort(key=lambda item: (item["hidden"], -version_of(item["id"]), item["id"]))
        return output

    def is_model_selectable(self, model_id: str) -> bool:
        """Kiểm tra model có được phép chọn trực tiếp trong `/ask` hay đang bị ẩn bởi cấu hình."""
        try:
            mid = normalize_model_id(model_id)
        except ValueError:
            return False
        if not mid:
            return False
        mcfg = self._config.models_cfg()
        hide_pro = bool(mcfg.get("hide_pro_models", True))
        extra_models = _normalize_model_list(mcfg.get("extra_models") or [])
        override = self._model_override(mid)
        if override.get("hidden") is True:
            return False
        if override.get("hidden") is False or mid in extra_models:
            return True
        if self._config.is_model_hidden(mid) or (hide_pro and tier_of(mid) == "pro"):
            return False
        return True

    def choices(self) -> list[ModelInfo]:
        """Danh sách gợi ý hiển thị trong autocomplete của option `model` trên Discord."""
        mcfg = self._config.models_cfg()
        hide_pro = bool(mcfg.get("hide_pro_models", True))
        extra_models = _normalize_model_list(mcfg.get("extra_models") or [])
        fallback_text = _normalize_model_list(mcfg.get("fallback_text") or list(DEFAULT_FALLBACK_MODELS)) or list(DEFAULT_FALLBACK_MODELS)

        base = self.text or [
            ModelInfo(mid, format_model_display_name(mid))
            for mid in fallback_text
        ]
        output: list[ModelInfo] = []
        for model in base:
            override = self._model_override(model.id)
            if override.get("hidden") is True:
                continue
            if override.get("hidden") is not False:
                if self._config.is_model_hidden(model.id) or (hide_pro and tier_of(model.id) == "pro"):
                    continue
            output.append(ModelInfo(model.id, self.display_name_for(model.id, model.display), self.badge_for(model.id)))

        existing_ids = {model.id for model in output}
        for mid in extra_models:
            if mid in existing_ids:
                continue
            override = self._model_override(mid)
            if override.get("hidden") is True:
                continue
            output.append(ModelInfo(mid, self.display_name_for(mid, mid), self.badge_for(mid)))
        return output

    async def build_snapshot(self) -> dict[str, Any]:
        """Tạo ảnh chụp trạng thái runtime danh sách model trả về cho Web Dashboard."""
        return {
            "all_models": self.all_known_models(),
            "catalog": [
                {
                    "id": model.id,
                    "display_name": model.display,
                    "capabilities": list(model.capabilities),
                }
                for model in self.text
            ],
            "auto_chain": self.auto_chain(),
            "updated_at": int(self.updated_at) if self.updated_at else None,
            "last_error": self.last_error,
        }

    async def check_health(self) -> tuple[bool, float, str]:
        """Kiểm tra trực tiếp độ trễ và tình trạng kết nối tới Gemini API."""
        model = normalize_model_id(self.default_text())
        started = time.perf_counter()
        try:
            await asyncio.wait_for(self._gemini.aio.models.get(model=model), timeout=10)
            return True, (time.perf_counter() - started) * 1000, "OK"
        except genai_errors.APIError as exc:
            return False, (time.perf_counter() - started) * 1000, f"{exc.code} {(exc.message or '')[:80]}"
        except Exception as exc:
            return False, (time.perf_counter() - started) * 1000, type(exc).__name__

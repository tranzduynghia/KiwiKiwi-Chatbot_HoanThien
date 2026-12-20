"""Router FastAPI quản lý API đọc/cập nhật cấu hình /ask, phiên chat, System Instruction, Bot Presence và Cloudflare Tunnel."""
from __future__ import annotations

import asyncio
import secrets
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.core.sync import WriteBehindSyncCoordinator
from app.features.auth.dependencies import AccessDeniedError, StepUpRequiredError
from app.features.config.schemas import (
    TimeIntegrationPayload,
    WeatherConfigPayload,
    WeatherLocationResolvePayload,
    WeatherLocationSearchPayload,
)
from app.features.config.repository import TUNNEL_LEGACY_TOP_LEVEL_KEYS, resolve_effective_tunnel_cfg
from app.features.config.response import has_current_step_up, project_config_response, project_config_with_models
from app.features.config.schemas import (
    AskConfigPayload,
    DashboardSettingsPayload,
    PresenceConfigPayload,
    PromptConfigPayload,
    TunnelConfigPayload,
    WarpActionPayload,
    WarpConfigPayload,
)
from app.features.config.service import ConfigService
from app.features.config.validators import (
    sanitize_ask_and_session,
    sanitize_presence_config,
    sanitize_tunnel_config,
)
from app.features.weather.errors import WeatherLocationError
from app.features.weather.schemas import GeocodingCandidate
from app.features.weather.service import (
    AIR_QUALITY_CACHE_TTL_SECONDS,
    CURRENT_CACHE_TTL_SECONDS,
    DEFAULT_LOCATION_TTL_SECONDS,
    FORECAST_CACHE_TTL_SECONDS,
)
from app.features.world_time.geography import available_zone_choices, parse_zone
from app.features.world_time.service import read_settings as read_time_settings

WEATHER_CANDIDATE_TTL_SECONDS = 10 * 60
WEATHER_CANDIDATE_MAX_ENTRIES = 80


def create_config_router(
    config_service: ConfigService,
    sync_coordinator: WriteBehindSyncCoordinator,
    get_models_snapshot: Callable[[], Awaitable[dict[str, Any]]],
    auth_deps: Any,
    apply_presence_fn: Optional[Callable[[dict[str, Any]], Awaitable[bool]]] = None,
    apply_tunnel_fn: Optional[Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = None,
    schedule_tunnel_fn: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
    apply_warp_fn: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None,
    start_warp_fn: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None,
    update_warp_fn: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None,
    stop_warp_fn: Optional[Callable[[], Awaitable[dict[str, Any]]]] = None,
    trace_warp_fn: Optional[Callable[[], Awaitable[dict[str, Any]]]] = None,
    get_tunnel_status_fn: Optional[Callable[[], dict[str, Any]]] = None,
    maintenance_gate: Any = None,
    weather_config_repo: Any = None,
    weather_service: Any = None,
) -> APIRouter:
    """Tạo router cho `/api/config*`, `/api/tunnel/update`, `/api/tunnel/status` và `/api/warp/*`."""
    router = APIRouter(tags=["config"])

    # Location choices are opaque, short-lived, bounded tokens. The browser never
    # submits coordinates, timezone data, or a guild scope.
    weather_candidate_choices: OrderedDict[str, tuple[float, GeocodingCandidate]] = OrderedDict()
    weather_candidate_lock = asyncio.Lock()

    def reject_weather_guild_scope(request: Request) -> None:
        if "guild_id" in request.query_params:
            raise HTTPException(status_code=400, detail="Weather Dashboard chỉ quản lý mặc định toàn cục.")

    def weather_location_projection(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        # Coordinates and internal service IDs are intentionally redacted.
        return {
            key: value[key]
            for key in ("name", "admin", "country", "country_code", "timezone")
            if isinstance(value.get(key), str)
        }

    def weather_projection(settings: dict[str, Any]) -> dict[str, Any]:
        default_location = weather_location_projection(settings.get("default_location"))
        fallback_location = weather_location_projection(settings.get("fallback_location"))
        enabled = bool(settings.get("enabled", True))
        return {
            "enabled": enabled,
            "features": {
                key: bool((settings.get("features") or {}).get(key, True))
                for key in ("current", "forecast", "air_quality")
            },
            "language": settings.get("language", "follow_user"),
            "unit": settings.get("unit", "celsius"),
            "forecast_days": settings.get("forecast_days", 3),
            "default_location": default_location,
            "fallback_city": settings.get("fallback_city", "ho_chi_minh"),
            "fallback_location": fallback_location,
            "status": {
                "ask_policy": "enabled" if enabled else "disabled",
                "default_location": "configured" if default_location else "not_set",
            },
            "ttl_seconds": {
                "current": CURRENT_CACHE_TTL_SECONDS,
                "forecast": FORECAST_CACHE_TTL_SECONDS,
                "air_quality": AIR_QUALITY_CACHE_TTL_SECONDS,
                "verified_location": DEFAULT_LOCATION_TTL_SECONDS,
                "search_selection": WEATHER_CANDIDATE_TTL_SECONDS,
            },
        }

    async def remember_weather_candidate(candidate: GeocodingCandidate) -> str:
        async with weather_candidate_lock:
            now = time.monotonic()
            for token, (expires_at, _) in list(weather_candidate_choices.items()):
                if expires_at <= now:
                    weather_candidate_choices.pop(token, None)
            token = secrets.token_urlsafe(18)
            weather_candidate_choices[token] = (now + WEATHER_CANDIDATE_TTL_SECONDS, candidate)
            while len(weather_candidate_choices) > WEATHER_CANDIDATE_MAX_ENTRIES:
                weather_candidate_choices.popitem(last=False)
            return token

    async def take_weather_candidate(token: str) -> GeocodingCandidate:
        async with weather_candidate_lock:
            now = time.monotonic()
            for candidate_token, (expires_at, _) in list(weather_candidate_choices.items()):
                if expires_at <= now:
                    weather_candidate_choices.pop(candidate_token, None)
            entry = weather_candidate_choices.pop(token, None)
        if entry is None:
            raise HTTPException(status_code=400, detail="Lựa chọn địa điểm đã hết hạn hoặc không hợp lệ. Hãy tìm lại.")
        return entry[1]

    @router.get("/api/config/time")
    async def api_get_time_config(
        request: Request,
        response: Response,
        _admin: dict[str, Any] = Depends(auth_deps.require_admin),
    ):
        if "guild_id" in request.query_params:
            raise HTTPException(status_code=400, detail="Time Integration chỉ có cấu hình toàn cục.")
        response.headers["Cache-Control"] = "no-store"
        return {"ok": True, "scope": "global", "time": read_time_settings(await config_service.get_config()),
                "timezones": available_zone_choices()}

    @router.put("/api/config/time")
    async def api_update_time_config(
        payload: TimeIntegrationPayload,
        request: Request,
        response: Response,
        admin: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        if "guild_id" in request.query_params:
            raise HTTPException(status_code=400, detail="Time Integration chỉ có cấu hình toàn cục.")
        patch = payload.model_dump(exclude_unset=True)
        if not patch or any(value is None for value in patch.values()):
            raise HTTPException(status_code=400, detail="Hãy gửi ít nhất một giá trị cấu hình hợp lệ.")
        if "default_timezone" in patch:
            zone = parse_zone(patch["default_timezone"])
            if zone is None:
                raise HTTPException(status_code=400, detail="Múi giờ không hợp lệ. Hãy nhập mã IANA, UTC hoặc UTC+05:30.")
            patch["default_timezone"] = zone[0]
        actor, actor_type = auth_deps.actor_label(admin)
        updated = await config_service.update_config(
            {"time_integration": patch}, updated_by=actor, actor_type=actor_type,
            actor_meta=auth_deps.actor_meta(admin), section="ask", summary="Cập nhật Time Integration toàn cục",
        )
        response.headers["Cache-Control"] = "no-store"
        persisted = sync_coordinator.connected and not sync_coordinator.sync_status()["pending_config"]
        return {"ok": True, "scope": "global", "time": read_time_settings(updated), "persisted": persisted}

    @router.get("/api/config/weather")
    async def api_get_weather_config(
        request: Request,
        response: Response,
        _admin: dict[str, Any] = Depends(auth_deps.require_admin),
    ):
        """Return only the redacted global ASK-weather projection; this is not guild-scoped."""
        reject_weather_guild_scope(request)
        if weather_config_repo is None:
            raise HTTPException(status_code=503, detail="Weather configuration is unavailable.")
        response.headers["Cache-Control"] = "no-store"
        return {"ok": True, "weather": weather_projection(await weather_config_repo.get_global())}

    @router.put("/api/config/weather")
    async def api_update_weather_config(
        payload: WeatherConfigPayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        """Update global ASK weather defaults with unconditional Admin + Step-up Auth."""
        reject_weather_guild_scope(request)
        if weather_config_repo is None:
            raise HTTPException(status_code=503, detail="Weather configuration is unavailable.")
        patch = payload.dict(exclude_unset=True)
        features = patch.get("features")
        if features is not None:
            if any(value is None for value in features.values()):
                raise HTTPException(status_code=400, detail="Weather feature switches must be booleans.")
        if "default_location_id" in patch:
            location_id = patch.pop("default_location_id")
            if location_id is None:
                patch["default_location"] = None
            else:
                patch["default_location"] = location_id
        if not patch:
            raise HTTPException(status_code=400, detail="Không có trường cấu hình weather nào được gửi.")

        actor, actor_type = auth_deps.actor_label(user)
        try:
            updated = await weather_config_repo.update_global(
                patch,
                updated_by=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(user),
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "weather": weather_projection(updated),
            "sync": sync_coordinator.sync_status(),
        }

    @router.post("/api/config/weather/location-search")
    async def api_search_weather_locations(
        payload: WeatherLocationSearchPayload,
        request: Request,
        _admin: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        """Search through the shared bounded WeatherService and return at most ten redacted candidates."""
        reject_weather_guild_scope(request)
        if weather_service is None:
            raise HTTPException(status_code=503, detail="Weather location service is unavailable.")
        try:
            result = await weather_service.search_location(payload.query)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail="Không thể tìm kiếm địa điểm lúc này.") from exc

        candidates = []
        for candidate in result.candidates[:10]:
            if (
                not isinstance(candidate.name, str) or not candidate.name.strip() or len(candidate.name) > 100
                or (candidate.admin is not None and (not isinstance(candidate.admin, str) or len(candidate.admin) > 100))
                or (candidate.country is not None and (not isinstance(candidate.country, str) or len(candidate.country) > 100))
                or (candidate.country_code is not None and (not isinstance(candidate.country_code, str) or len(candidate.country_code) > 3))
                or (candidate.timezone is not None and (not isinstance(candidate.timezone, str) or len(candidate.timezone) > 64))
            ):
                continue
            candidates.append({
                "candidate_id": await remember_weather_candidate(candidate),
                "name": candidate.name[:100],
                "admin": candidate.admin[:100] if isinstance(candidate.admin, str) else None,
                "country": candidate.country[:100] if isinstance(candidate.country, str) else None,
                "country_code": candidate.country_code[:3] if isinstance(candidate.country_code, str) else None,
            })
        return {"ok": True, "candidates": candidates, "selection_ttl_seconds": WEATHER_CANDIDATE_TTL_SECONDS}

    @router.post("/api/config/weather/location-resolve")
    async def api_resolve_weather_location(
        payload: WeatherLocationResolvePayload,
        request: Request,
        _admin: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        """Turn one server-held search choice into a verified, opaque WeatherService location ID."""
        reject_weather_guild_scope(request)
        if weather_service is None:
            raise HTTPException(status_code=503, detail="Weather location service is unavailable.")
        candidate = await take_weather_candidate(payload.candidate_id)
        try:
            location = await weather_service.register_location(candidate)
        except (WeatherLocationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Địa điểm không còn được xác minh. Hãy tìm lại.") from exc
        return {
            "ok": True,
            "location": {
                "location_id": location.location_id,
                "name": location.name[:100],
                "admin": location.admin[:100] if isinstance(location.admin, str) else None,
                "country": location.country[:100] if isinstance(location.country, str) else None,
                "timezone": location.timezone[:64],
            },
            "ttl_seconds": DEFAULT_LOCATION_TTL_SECONDS,
        }

    @router.get("/api/config")
    async def api_get_config(
        request: Request,
        _user: dict[str, Any] = Depends(auth_deps.require_user),
    ):
        cfg = await config_service.get_config(force=True)
        return await project_config_with_models(cfg, request, auth_deps, get_models_snapshot)

    def _config_saved(updated: dict[str, Any], request: Request) -> dict[str, Any]:
        return {
            "ok": True,
            **project_config_response(updated, request, auth_deps),
            "sync": sync_coordinator.sync_status(),
        }

    @router.put("/api/config/ask")
    async def api_update_ask_config(
        payload: AskConfigPayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("ask")),
    ):
        try:
            clean_ask, clean_session = sanitize_ask_and_session(payload.ask or {}, payload.session or {})
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        actor, actor_type = auth_deps.actor_label(user)
        updated = await config_service.update_config(
            {"ask": clean_ask, "session": clean_session},
            updated_by=actor,
            actor_type=actor_type,
            actor_meta=auth_deps.actor_meta(user),
            section="ask",
            summary="Cập nhật cấu hình /ask & phiên chat",
            client_changes=payload.changes,
        )
        return _config_saved(updated, request)

    @router.put("/api/config/prompt")
    async def api_update_prompt_config(
        payload: PromptConfigPayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("prompt")),
    ):
        actor, actor_type = auth_deps.actor_label(user)
        updated = await config_service.update_config(
            {
                "system_prompt": payload.system_prompt.strip(),
                "ocr_instruction": payload.ocr_instruction.strip(),
                "append_current_date": bool(payload.append_current_date),
            },
            updated_by=actor,
            actor_type=actor_type,
            actor_meta=auth_deps.actor_meta(user),
            section="prompt",
            summary="Cập nhật System Instruction / OCR Instruction",
            client_changes=payload.changes,
        )
        return _config_saved(updated, request)

    @router.put("/api/config/presence")
    async def api_update_presence_config(
        payload: PresenceConfigPayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_section_unlocked("status")),
    ):
        before_cfg = await config_service.get_config(force=False)
        before_presence = before_cfg.get("presence") if isinstance(before_cfg.get("presence"), dict) else {}
        previous_status = str(before_presence.get("status") or "online").strip().lower()

        target_status = str(payload.status or "").strip().lower()
        if (target_status == "dnd" or previous_status == "dnd") and not user.get("is_admin"):
            await auth_deps.record_access_denial(request, user, "not_authorized")
            raise AccessDeniedError()
        try:
            clean_presence = sanitize_presence_config(
                payload.status,
                payload.activity_type,
                payload.activity_text,
                custom_status=payload.custom_status,
                auto_rotate=payload.auto_rotate,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        actor, actor_type = auth_deps.actor_label(user)
        actor_meta = auth_deps.actor_meta(user)
        updated = await config_service.update_config(
            {"presence": clean_presence},
            updated_by=actor,
            actor_type=actor_type,
            actor_meta=actor_meta,
            section="presence",
            summary="Cập nhật trạng thái hiển thị & hoạt động Bot",
            client_changes=payload.changes,
        )

        if maintenance_gate is not None:
            maintenance_gate.sync_from_config(clean_presence)
            if previous_status != clean_presence["status"]:
                await maintenance_gate.record_status_transition(
                    from_status=previous_status,
                    to_status=clean_presence["status"],
                    actor=actor,
                    actor_type=actor_type,
                    actor_meta=actor_meta,
                    source="Dashboard",
                    flush=True,
                )

        applied_live = False
        if apply_presence_fn is not None:
            applied_live = bool(await apply_presence_fn(clean_presence))

        result = _config_saved(updated, request)
        result["applied_live"] = applied_live
        if "status" not in result["locked_sections_omitted"]:
            result["bot_status"] = clean_presence["status"]
            result["maintenance_mode"] = clean_presence["status"] == "dnd"
        return result

    ALLOWED_LOCKABLE_SECTIONS = ("perms", "sessions", "temp", "legal", "audit", "ask", "prompt", "models", "status")

    @router.get("/api/dashboard-security-policy")
    async def api_dashboard_security_policy(
        response: Response,
        _user: dict[str, Any] = Depends(auth_deps.require_user),
    ):
        """Chỉ công bố chính sách UI cho phiên hợp lệ, không lộ cấu hình nhạy cảm."""
        cfg = await config_service.get_config(force=False)
        sec = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
        response.headers["Cache-Control"] = "no-store"
        return {
            "locked_sections": auth_deps.get_locked_sections(),
            "step_up_cooldown_sec": auth_deps.get_step_up_cooldown_seconds(),
            "presence_interval_sec": max(15, min(3600, int(sec.get("presence_interval_sec", 20)))),
        }

    @router.get("/api/dashboard-settings")
    async def api_get_dashboard_settings(
        request: Request,
        _user: dict[str, Any] = Depends(auth_deps.require_step_up_auth),
    ):
        """Đọc cấu hình bảo mật Step-up Auth & chu kỳ Presence (bắt buộc Step-up Auth cứng)."""
        cfg = await config_service.get_config(force=False)
        if not has_current_step_up(request, auth_deps):
            raise StepUpRequiredError()
        sec = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
        pres = cfg.get("presence") if isinstance(cfg.get("presence"), dict) else {}
        raw_locked = sec.get("locked_sections") if isinstance(sec.get("locked_sections"), list) else ["perms", "sessions", "temp"]
        locked_sections = [s for s in raw_locked if s in ALLOWED_LOCKABLE_SECTIONS]
        return {
            "ok": True,
            "locked_sections": locked_sections,
            "step_up_cooldown_sec": max(15, min(300, int(sec.get("step_up_cooldown_sec", 60)))),
            "presence_interval_sec": max(15, min(3600, int(sec.get("presence_interval_sec", 20)))),
            "presence_auto_rotate": bool(pres.get("auto_rotate", False)),
            "can_manage": bool(_user.get("is_admin")),
        }

    @router.put("/api/dashboard-settings")
    async def api_update_dashboard_settings(
        payload: DashboardSettingsPayload,
        request: Request,
        response: Response,
        admin: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        """Cập nhật & áp dụng tức thì (live) danh sách mục khóa, cooldown Step-up và chu kỳ Presence."""
        cleaned_sections = []
        seen = set()
        for item in payload.locked_sections:
            key = str(item or "").strip().lower()
            if key in ALLOWED_LOCKABLE_SECTIONS and key not in seen:
                seen.add(key)
                cleaned_sections.append(key)

        cooldown_sec = max(15, min(300, int(payload.step_up_cooldown_sec)))
        interval_sec = max(15, min(3600, int(payload.presence_interval_sec)))

        patch: dict[str, Any] = {
            "security": {
                "locked_sections": cleaned_sections,
                "step_up_cooldown_sec": cooldown_sec,
                "presence_interval_sec": interval_sec,
            }
        }
        if payload.presence_auto_rotate is not None:
            patch["presence"] = {"auto_rotate": bool(payload.presence_auto_rotate)}

        actor, actor_type = auth_deps.actor_label(admin)
        updated = await config_service.update_config(
            patch,
            updated_by=actor,
            actor_type=actor_type,
            actor_meta=auth_deps.actor_meta(admin),
            section="security",
            summary="Cập nhật Cấu hình Dashboard (Step-up Auth & Presence Interval)",
            client_changes=payload.changes,
        )

        # Áp dụng ngay lập tức cho vòng lặp Discord Presence đang chạy (không cần restart container)
        applied_presence_live = False
        if apply_presence_fn is not None:
            updated_presence = updated.get("presence") if isinstance(updated.get("presence"), dict) else {}
            applied_presence_live = bool(await apply_presence_fn(updated_presence))

        # Gia hạn cả grant và cookie bằng timeout vừa lưu, không chỉ đổi bộ đếm UI.
        # Không hồi sinh một grant đã hết hạn trong lúc chờ I/O.
        step_up_still_valid = has_current_step_up(request, auth_deps)
        if step_up_still_valid:
            auth_deps._require_valid_step_up(request, response, renew=True)

        result = {
            "ok": True,
            "applied_presence_live": applied_presence_live,
            "sync": sync_coordinator.sync_status(),
        }
        # Chỉ trả chính sách nhạy cảm khi grant vẫn hợp lệ sau các thao tác I/O.
        if step_up_still_valid:
            result.update({
                "locked_sections": cleaned_sections,
                "step_up_cooldown_sec": cooldown_sec,
                "presence_interval_sec": interval_sec,
                "presence_auto_rotate": bool((updated.get("presence") or {}).get("auto_rotate", False)),
            })
        return result

    async def _persist_tunnel_payload(
        payload: TunnelConfigPayload,
        user: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Xác thực payload Tunnel, lưu cấu hình vào MongoDB, ghi Audit Log và đồng bộ WARP nếu có."""
        def build_patch(current_cfg: dict[str, Any]) -> dict[str, Any]:
            # Đọc token giữ lại bên trong cùng khóa cập nhật, không lấy snapshot cũ trước I/O.
            existing = resolve_effective_tunnel_cfg(current_cfg)
            try:
                clean = sanitize_tunnel_config(
                    cf_tunnel_enabled=payload.cf_tunnel_enabled,
                    cf_tunnel_mode=payload.cf_tunnel_mode,
                    cf_tunnel_token=payload.cf_tunnel_token,
                    tunnel_only_inbound=payload.tunnel_only_inbound,
                    proxy_headers=payload.proxy_headers,
                    warp_outbound_enabled=payload.warp_outbound_enabled,
                    existing_warp_enabled=bool(existing.get("warp_outbound_enabled", True)),
                    existing_token=existing.get("cf_tunnel_token") or "",
                    clear_token=payload.clear_token,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {"tunnel": clean}

        actor, actor_type = auth_deps.actor_label(user)
        action_summary = (
            "Bật/cập nhật Cloudflare Tunnel"
            if payload.cf_tunnel_enabled
            else "Tắt Cloudflare Tunnel"
        )
        updated = await config_service.update_config(
            build_patch,
            updated_by=actor,
            actor_type=actor_type,
            actor_meta=auth_deps.actor_meta(user),
            section="tunnel",
            summary=action_summary,
            confirm_tunnel_write=True,
        )
        clean_tunnel = {key: updated["tunnel"][key] for key in TUNNEL_LEGACY_TOP_LEVEL_KEYS}

        if apply_warp_fn is not None and payload.warp_outbound_enabled is not None:
            await apply_warp_fn(clean_tunnel["warp_outbound_enabled"])

        return clean_tunnel, updated

    @router.put("/api/config/tunnel")
    async def api_update_tunnel_config(
        payload: TunnelConfigPayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Lưu cấu hình Cloudflare Tunnel vào MongoDB, ghi Audit Log và khởi động/tắt nóng tiến trình `cloudflared`."""
        clean_tunnel, updated = await _persist_tunnel_payload(payload, user)
        tunnel_status: Optional[dict[str, Any]] = None
        if apply_tunnel_fn is not None:
            tunnel_status = await apply_tunnel_fn(clean_tunnel)

        result = _config_saved(updated, request)
        result["cloudflare_tunnel"] = tunnel_status if "status" not in result["locked_sections_omitted"] else None
        return result

    @router.post("/api/tunnel/update", status_code=202)
    async def api_tunnel_deferred_update(
        payload: TunnelConfigPayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Lưu cấu hình Tunnel, ghi Audit Log và trì hoãn restart `cloudflared` 0.8s trong nền (trả 202 Accepted tránh 502 qua Tunnel cũ)."""
        clean_tunnel, updated = await _persist_tunnel_payload(payload, user)
        tunnel_status: Optional[dict[str, Any]] = None
        if schedule_tunnel_fn is not None:
            tunnel_status = schedule_tunnel_fn(clean_tunnel)
        elif apply_tunnel_fn is not None:
            tunnel_status = await apply_tunnel_fn(clean_tunnel)

        result = _config_saved(updated, request)
        result["status"] = "restarting"
        result["cloudflare_tunnel"] = tunnel_status if "status" not in result["locked_sections_omitted"] else None
        return JSONResponse(status_code=202, content=result)

    @router.get("/api/tunnel/status")
    async def api_get_tunnel_status(
        _user: dict[str, Any] = Depends(auth_deps.require_section_unlocked("status", renew=False)),
    ):
        """Trả về trạng thái thực tế của `cloudflared` (`restarting` / `connected` / `error` / `stopped`) để Dashboard xác minh sau khi cập nhật."""
        snap = get_tunnel_status_fn() if callable(get_tunnel_status_fn) else None
        if snap is None:
            return {"status": "stopped", "running": False, "edge_connected": False, "last_error": None}
        return snap

    async def _execute_warp_change(
        *,
        request: Request,
        enabled: bool,
        port: Optional[int],
        force_reconnect: bool,
        user: dict[str, Any],
        summary: str,
        client_changes: Optional[dict[str, dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        actor, actor_type = auth_deps.actor_label(user)
        updated = await config_service.update_config(
            {"tunnel": {"warp_outbound_enabled": enabled}},
            updated_by=actor,
            actor_type=actor_type,
            actor_meta=auth_deps.actor_meta(user),
            section="tunnel",
            summary=summary,
            client_changes=client_changes,
        )

        warp_status: Optional[dict[str, Any]] = None
        if enabled:
            if force_reconnect and update_warp_fn is not None:
                warp_status = await update_warp_fn(port=port)
            elif start_warp_fn is not None:
                warp_status = await start_warp_fn(port=port)
            elif apply_warp_fn is not None:
                warp_status = await apply_warp_fn(True, port=port)
        else:
            if stop_warp_fn is not None:
                warp_status = await stop_warp_fn()
            elif apply_warp_fn is not None:
                warp_status = await apply_warp_fn(False, port=port)

        result = _config_saved(updated, request)
        status_visible = "status" not in result["locked_sections_omitted"]
        result["warp"] = warp_status if status_visible else None
        result["cloudflare_tunnel"] = get_tunnel_status_fn() if status_visible and callable(get_tunnel_status_fn) else None
        return result

    @router.put("/api/config/warp")
    async def api_update_warp_config(
        payload: WarpConfigPayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Bật/tắt nóng định tuyến Outbound (Gemini & Discord) qua Cloudflare WARP User-Space Proxy và poll socket loopback."""
        enabled = bool(payload.warp_outbound_enabled)
        summary = (
            "Bật định tuyến Outbound qua Cloudflare WARP (127.0.0.1)"
            if enabled
            else "Tắt định tuyến Outbound Cloudflare WARP (chuyển về Direct)"
        )
        return await _execute_warp_change(
            request=request,
            enabled=enabled,
            port=payload.warp_proxy_port,
            force_reconnect=False,
            user=user,
            summary=summary,
            client_changes=payload.changes,
        )

    @router.post("/api/warp/start")
    async def api_warp_start(
        request: Request,
        payload: Optional[WarpActionPayload] = None,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Tạo hồ sơ `wgcf` (nếu thiếu), sinh `wireproxy.conf` bind `127.0.0.1:<port>`, khởi chạy `wireproxy` và poll socket trước khi trả trạng thái."""
        port = payload.warp_proxy_port if payload is not None else None
        changes = payload.changes if payload is not None else None
        return await _execute_warp_change(
            request=request,
            enabled=True,
            port=port,
            force_reconnect=False,
            user=user,
            summary="Khởi động & kết nối Cloudflare WARP User-Space Proxy",
            client_changes=changes,
        )

    @router.post("/api/warp/update")
    async def api_warp_update(
        request: Request,
        payload: Optional[WarpActionPayload] = None,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Sinh lại `wireproxy.conf`, khởi động lại `wireproxy` và poll socket `127.0.0.1:<port>` tới 6–8 giây."""
        enabled = True if (payload is None or payload.warp_outbound_enabled is None) else bool(payload.warp_outbound_enabled)
        port = payload.warp_proxy_port if payload is not None else None
        changes = payload.changes if payload is not None else None
        summary = (
            "Cập nhật & kết nối lại Cloudflare WARP User-Space Proxy"
            if enabled
            else "Tắt định tuyến Outbound Cloudflare WARP (chuyển về Direct)"
        )
        return await _execute_warp_change(
            request=request,
            enabled=enabled,
            port=port,
            force_reconnect=enabled,
            user=user,
            summary=summary,
            client_changes=changes,
        )

    @router.post("/api/warp/stop")
    async def api_warp_stop(
        request: Request,
        payload: Optional[WarpActionPayload] = None,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Tắt định tuyến Outbound Cloudflare WARP, dừng `wireproxy` và chuyển ngay về Direct."""
        changes = payload.changes if payload is not None else None
        return await _execute_warp_change(
            request=request,
            enabled=False,
            port=None,
            force_reconnect=False,
            user=user,
            summary="Tắt định tuyến Outbound Cloudflare WARP (chuyển về Direct)",
            client_changes=changes,
        )

    @router.api_route("/api/warp/trace", methods=["GET", "POST"])
    async def api_warp_trace(_user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status"))):
        """Xác minh lưu lượng đi qua WARP bằng `cdn-cgi/trace` qua `socks5h://127.0.0.1:<port>` (chỉ trả `warp`/`colo`/`loc`, không lộ IP thô)."""
        if trace_warp_fn is None:
            return {"ok": False, "trace": None, "warp": None}
        result = await trace_warp_fn()
        trace = result.get("trace") if isinstance(result, dict) else None
        return {
            "ok": bool(trace and trace.get("warp_ok")),
            "trace": trace,
            "warp": result.get("warp") if isinstance(result, dict) else None,
        }

    return router

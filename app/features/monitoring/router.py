"""Router FastAPI cho endpoint `/health`, `/api/status` và `/api/system/watchdog/test`."""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.bot.lifecycle import LifecycleController, LifecycleCooldownError
from app.core.memory_watchdog import MemoryWatchdog
from app.features.config.response import can_read_section
from app.features.monitoring.service import MonitoringService


def create_monitoring_router(
    monitoring_service: MonitoringService,
    get_bot: Callable[[], Any],
    auth_deps: Any,
    memory_watchdog: Optional[MemoryWatchdog] = None,
    lifecycle_controller: Optional[LifecycleController] = None,
) -> APIRouter:
    """Tạo router phục vụ kiểm tra sức khỏe tiến trình, giám sát thời gian thực, MemoryWatchdog và điều khiển vòng đời Bot."""
    router = APIRouter(tags=["monitoring"])

    @router.api_route("/health", methods=["GET", "HEAD"])
    @router.api_route("/api/health", methods=["GET", "HEAD"])
    async def health():
        bot = get_bot()
        return JSONResponse({
            "status": "ok",
            "discord_ready": bool(bot.is_ready()) if bot is not None else False,
            "uptime_seconds": int(monitoring_service.uptime_seconds()),
        })

    @router.get("/api/status")
    async def api_status(
        request: Request,
        check_gemini: bool = Query(default=False),
        _user: dict[str, Any] = Depends(auth_deps.require_section_unlocked("status", renew=False)),
    ):
        snapshot = await monitoring_service.build_status_snapshot(get_bot(), check_gemini=check_gemini)
        gemini = snapshot.get("gemini")
        if isinstance(gemini, dict) and not can_read_section(request, auth_deps, "models"):
            # Status vẫn hiển thị health tổng hợp; chain và lỗi chi tiết có thể chứa ID model.
            check = gemini.get("check")
            gemini_summary = {
                "discovered_count": gemini.get("discovered_count", 0),
                "updated_at": gemini.get("updated_at"),
                "last_error": None,
                "auto_chain": [],
                "check": None,
            }
            if isinstance(check, dict):
                gemini_summary["check"] = {"ok": check["ok"], "latency_ms": check["latency_ms"], "message": ""}
            snapshot = {**snapshot, "gemini": gemini_summary}
        return snapshot

    @router.post("/api/system/watchdog/test")
    async def api_test_memory_watchdog(
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Kích hoạt an toàn quy trình 4 bước Sync-Before-Purge của MemoryWatchdog theo yêu cầu Admin."""
        if memory_watchdog is None:
            raise HTTPException(status_code=503, detail="MemoryWatchdog chưa được khởi tạo.")

        actor, actor_type = auth_deps.actor_label(user)
        event = await memory_watchdog.simulate_emergency_cleanup(
            triggered_by={
                "actor": actor,
                "actor_type": actor_type,
                "actor_meta": auth_deps.actor_meta(user),
            }
        )
        return {
            "ok": True,
            "simulated": True,
            "event": event,
            "synced_total": event.get("synced_total", 0),
            "synced_details": event.get("synced_details", {}),
            "purged_total": event.get("purged_total", 0),
            "purged_details": event.get("purged_details", {}),
            "gc_collected": event.get("gc_collected", 0),
            "sync_timed_out": event.get("sync_timed_out", False),
            "memory_watchdog": memory_watchdog.status_snapshot(),
        }

    @router.post("/api/system/reload-commands")
    async def api_reload_commands(
        admin: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Hot-Reload an toàn các module lệnh Discord + gc.collect() (giữ nguyên Gateway, WARP, Tunnel và MongoDB)."""
        if lifecycle_controller is None:
            raise HTTPException(status_code=503, detail="LifecycleController chưa được khởi tạo.")

        actor, actor_type = auth_deps.actor_label(admin)
        try:
            result = await lifecycle_controller.reload_command_modules(
                get_bot(),
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
                source="web_dashboard",
            )
            return result
        except LifecycleCooldownError as exc:
            return JSONResponse(
                {"detail": str(exc), "retry_after": exc.retry_after},
                status_code=exc.status_code,
                headers={"Retry-After": str(max(1, int(exc.retry_after)))},
            )

    @router.post("/api/system/soft-restart")
    async def api_soft_restart_container(
        admin: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("status")),
    ):
        """Trả HTTP 202 Accepted trước khi đóng sạch bot/DB và thoát mã 0 để Northflank khởi động lại container sạch RAM."""
        if lifecycle_controller is None:
            raise HTTPException(status_code=503, detail="LifecycleController chưa được khởi tạo.")

        actor, actor_type = auth_deps.actor_label(admin)
        try:
            result = await lifecycle_controller.schedule_soft_restart(
                get_bot(),
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
                source="web_dashboard",
                delay_seconds=1.0,
            )
            return JSONResponse(result, status_code=202)
        except LifecycleCooldownError as exc:
            return JSONResponse(
                {"detail": str(exc), "retry_after": exc.retry_after},
                status_code=exc.status_code,
                headers={"Retry-After": str(max(1, int(exc.retry_after)))},
            )

    return router

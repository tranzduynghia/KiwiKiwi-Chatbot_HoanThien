"""Router FastAPI cho quản lý model Gemini (tải lại API, xóa cooldown, cập nhật cấu hình model)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.sync import WriteBehindSyncCoordinator
from app.features.config.response import project_config_with_models, project_models_runtime
from app.features.config.service import ConfigService
from app.features.models.cooldown import ModelCooldownTracker
from app.features.models.registry import ModelRegistry
from app.features.models.schemas import ModelsConfigPayload
from app.features.models.validators import sanitize_models_config


def create_models_router(
    model_registry: ModelRegistry,
    model_cooldowns: ModelCooldownTracker,
    config_service: ConfigService,
    sync_coordinator: WriteBehindSyncCoordinator,
    auth_deps: Any,
) -> APIRouter:
    """Tạo router cho `/api/models/refresh`, `/api/models/clear-cooldowns` và `/api/config/models`."""
    router = APIRouter(tags=["models"])

    @router.post("/api/models/refresh")
    async def api_refresh_models(
        request: Request,
        _user: dict[str, Any] = Depends(auth_deps.require_section_unlocked("models")),
    ):
        refreshed = await model_registry.refresh(force=True)
        return {
            "ok": refreshed,
            "models": await project_models_runtime(request, auth_deps, model_registry.build_snapshot),
        }

    @router.post("/api/models/clear-cooldowns")
    async def api_clear_cooldowns(
        _user: dict[str, Any] = Depends(auth_deps.require_section_unlocked("status")),
    ):
        cleared = model_cooldowns.clear_all()
        return {"ok": True, "cleared": cleared}

    @router.put("/api/config/models")
    async def api_update_models_config(
        payload: ModelsConfigPayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("models")),
    ):
        try:
            clean_models = sanitize_models_config(payload)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        actor, actor_type = auth_deps.actor_label(user)
        updated = await config_service.update_config(
            {"models": clean_models},
            updated_by=actor,
            actor_type=actor_type,
            actor_meta=auth_deps.actor_meta(user),
            section="models",
            summary="Cập nhật cấu hình Model Gemini",
            client_changes=payload.changes,
            background_persist=True,
        )
        projected = await project_config_with_models(updated, request, auth_deps, model_registry.build_snapshot)
        return {
            "ok": True,
            **projected,
            "sync": sync_coordinator.sync_status(),
        }

    return router

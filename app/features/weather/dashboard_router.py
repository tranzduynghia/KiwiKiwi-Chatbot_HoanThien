"""Authenticated, MongoDB-backed Dashboard API for advisory rules."""
from __future__ import annotations

import copy
import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.features.weather.dashboard_schemas import (
    AdvisoryRuleDraft,
    DefaultAdvisoryUpdate,
    FIELD_CAPABILITIES,
    MAX_CONDITIONS_PER_RULE,
    MAX_CUSTOM_RULES,
    MAX_RULE_TEXT_LENGTH,
    RuleRestorePayload,
    RuleStateUpdate,
    RuleTestPayload,
    VersionedRuleDraft,
)
from app.features.weather.rules_repository import WeatherAdvisoryConflict

log = logging.getLogger("gemini-bot.weather-advisory-dashboard")


def create_weather_advisory_router(repository: Any, audit_service: Any, auth_deps: Any) -> APIRouter:
    router = APIRouter(tags=["weather-advisory-rules"])

    def reject_guild_scope(request: Request) -> None:
        if "guild_id" in request.query_params:
            raise HTTPException(status_code=400, detail="Weather advisory rules are global Dashboard settings.")

    def conflict_response(exc: WeatherAdvisoryConflict) -> JSONResponse:
        return JSONResponse({
            "ok": False,
            "code": "CONFLICT",
            "message": "Weather advisory rules changed in MongoDB. Reload the latest version before saving.",
            "current_version": exc.current_version,
        }, status_code=409)

    async def audit_change(user: dict[str, Any], action: str, rule_id: str, summary: str, changes: list[dict[str, Any]]) -> None:
        if audit_service is None:
            return
        actor, actor_type = auth_deps.actor_label(user)
        try:
            await audit_service.record(
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(user),
                action=action,
                section="weather",
                summary=summary,
                changes=changes,
                extra_fields={"rule_id": rule_id, "source": "weather-advisory-dashboard"},
            )
        except Exception as exc:
            # Mongo persistence was already verified; do not report a false save failure
            # because the independent audit write-behind path is temporarily unavailable.
            log.info("WEATHER_RULE_AUDIT_FAILURE action=%s failure_code=%s", action, type(exc).__name__)

    def unavailable() -> JSONResponse:
        return JSONResponse({"ok": False, "code": "DATABASE_UNAVAILABLE"}, status_code=503)

    @router.get("/api/weather-advisory-rules")
    async def list_rules(
        request: Request,
        q: str = Query(default="", max_length=80),
        enabled: bool | None = None,
        severity: Literal["critical", "high", "moderate", "low", "info"] | None = None,
        kind: Literal["all", "default", "custom"] = "all",
        limit: int = Query(default=100, ge=1, le=100),
        _admin: dict[str, Any] = Depends(auth_deps.require_admin),
    ):
        reject_guild_scope(request)
        result = await repository.dashboard_list(search=q, enabled=enabled, severity=severity, kind=kind, limit=limit)
        if result is None:
            return unavailable()
        return {"ok": True, **result}

    @router.get("/api/weather-advisory-rules/capabilities")
    async def capabilities(
        request: Request,
        _admin: dict[str, Any] = Depends(auth_deps.require_admin),
    ):
        reject_guild_scope(request)
        return {
            "ok": True,
            "fields": copy.deepcopy(FIELD_CAPABILITIES),
            "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"],
            "scopes": ["current", "hourly", "daily"],
            "aggregations": ["latest", "max", "min", "mean", "any", "all"],
            "template_variables": ["value", "threshold", "unit", "field", "scope", "window_hours", "window_days", "rule_name"],
            "limits": {
                "custom_rules": MAX_CUSTOM_RULES,
                "conditions_per_rule": MAX_CONDITIONS_PER_RULE,
                "condition_nesting": 0,
                "template_characters": MAX_RULE_TEXT_LENGTH,
                "window_hours": 48,
                "window_days": 7,
            },
            "persistence": repository.persistence_state,
        }

    @router.post("/api/weather-advisory-rules")
    async def create_rule(
        payload: AdvisoryRuleDraft,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        reject_guild_scope(request)
        actor, _actor_type = auth_deps.actor_label(user)
        try:
            result = await repository.create_custom_rule(payload.model_dump(), updated_by=actor)
        except WeatherAdvisoryConflict as exc:
            return conflict_response(exc)
        except RuntimeError:
            return unavailable()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await audit_change(user, "create", result["rule"]["id"], "Created weather advisory rule", [
            {"field": "name", "before": "", "after": result["rule"]["name"]},
            {"field": "priority", "before": None, "after": result["rule"]["priority"]},
        ])
        return {"ok": True, "persisted": True, **result}

    @router.put("/api/weather-advisory-rules/{rule_id}")
    async def update_custom_rule(
        rule_id: str,
        payload: VersionedRuleDraft,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        reject_guild_scope(request)
        actor, _actor_type = auth_deps.actor_label(user)
        try:
            result = await repository.update_custom_rule(
                rule_id, payload.model_dump(exclude={"version"}), expected_version=payload.version, updated_by=actor,
            )
        except WeatherAdvisoryConflict as exc:
            return conflict_response(exc)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Custom weather advisory rule was not found.") from exc
        except RuntimeError:
            return unavailable()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await audit_change(user, "update", rule_id, "Updated weather advisory rule", [
            {"field": "priority", "before": None, "after": result["rule"]["priority"]},
            {"field": "enabled", "before": None, "after": result["rule"]["enabled"]},
        ])
        return {"ok": True, "persisted": True, **result}

    @router.put("/api/weather-advisory-rules/defaults/{rule_id}")
    async def update_default_rule(
        rule_id: str,
        payload: DefaultAdvisoryUpdate,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        reject_guild_scope(request)
        actor, _actor_type = auth_deps.actor_label(user)
        try:
            result = await repository.update_default_rule(
                rule_id,
                payload.model_dump(exclude={"version"}, exclude_unset=True),
                expected_version=payload.version,
                updated_by=actor,
            )
        except WeatherAdvisoryConflict as exc:
            return conflict_response(exc)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Default weather advisory was not found.") from exc
        except RuntimeError:
            return unavailable()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await audit_change(user, "update-default", rule_id, "Updated default weather advisory", [
            {"field": "priority", "before": None, "after": result["rule"]["priority"]},
            {"field": "enabled", "before": None, "after": result["rule"]["enabled"]},
        ])
        return {"ok": True, "persisted": True, **result}

    @router.patch("/api/weather-advisory-rules/{rule_id}/state")
    async def update_rule_state(
        rule_id: str,
        payload: RuleStateUpdate,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        reject_guild_scope(request)
        actor, _actor_type = auth_deps.actor_label(user)
        try:
            result = await repository.update_rule_state(
                rule_id,
                expected_version=payload.version,
                updated_by=actor,
                enabled=payload.enabled,
                priority=payload.priority,
            )
        except WeatherAdvisoryConflict as exc:
            return conflict_response(exc)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Weather advisory rule was not found.") from exc
        except RuntimeError:
            return unavailable()
        await audit_change(user, "state", rule_id, "Changed weather advisory rule state", [
            {"field": key, "before": None, "after": value}
            for key, value in (("enabled", payload.enabled), ("priority", payload.priority)) if value is not None
        ])
        return {"ok": True, "persisted": True, **result}

    @router.delete("/api/weather-advisory-rules/{rule_id}")
    async def delete_custom_rule(
        rule_id: str,
        request: Request,
        version: int = Query(ge=1),
        user: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        reject_guild_scope(request)
        actor, _actor_type = auth_deps.actor_label(user)
        try:
            result = await repository.delete_custom_rule(rule_id, expected_version=version, updated_by=actor)
        except WeatherAdvisoryConflict as exc:
            return conflict_response(exc)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Custom weather advisory rule was not found.") from exc
        except RuntimeError:
            return unavailable()
        await audit_change(user, "delete", rule_id, "Deleted custom weather advisory rule", [
            {"field": "rule_id", "before": rule_id, "after": ""},
        ])
        return {"ok": True, "persisted": True, **result}

    @router.post("/api/weather-advisory-rules/defaults/{rule_id}/restore")
    async def restore_default_rule(
        rule_id: str,
        payload: RuleRestorePayload,
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        reject_guild_scope(request)
        actor, _actor_type = auth_deps.actor_label(user)
        try:
            config = await repository.restore_default(rule_id, expected_version=payload.version, updated_by=actor)
        except WeatherAdvisoryConflict as exc:
            return conflict_response(exc)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Default weather advisory was not found.") from exc
        except RuntimeError:
            return unavailable()
        await audit_change(user, "restore-default", rule_id, "Restored default weather advisory", [
            {"field": "rule_id", "before": "customized", "after": "default"},
        ])
        rule = next(item for item in config["rules"] if item["id"] == rule_id)
        return {"ok": True, "persisted": True, "rule": rule, "version": config["version"],
                "updated_at": config["updated_at"], "updated_by": config["updated_by"]}

    @router.post("/api/weather-advisory-rules/preview")
    async def preview_rule(
        payload: AdvisoryRuleDraft,
        request: Request,
        _admin: dict[str, Any] = Depends(auth_deps.require_admin),
    ):
        reject_guild_scope(request)
        try:
            previews = await repository.preview_rule(payload.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Weather advisory draft is invalid.") from exc
        return {"ok": True, "preview": previews, "source": "local-deterministic"}

    @router.post("/api/weather-advisory-rules/test")
    async def test_rule(
        payload: RuleTestPayload,
        request: Request,
        _admin: dict[str, Any] = Depends(auth_deps.require_admin),
    ):
        reject_guild_scope(request)
        sample = {
            "current": payload.current.model_dump() if payload.current is not None else None,
            "hourly": [item.model_dump() for item in payload.hourly],
            "daily": [item.model_dump() for item in payload.daily],
        }
        try:
            result = await repository.test_sample(
                payload.selected_rule_id,
                sample,
                draft=payload.draft.model_dump() if payload.draft is not None else None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Selected weather advisory rule was not found.") from exc
        except RuntimeError:
            return unavailable()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Weather advisory draft is invalid.") from exc
        return {"ok": True, "test": result, "source": "local-deterministic"}

    return router

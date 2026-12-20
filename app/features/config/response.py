"""Projection cấu hình Dashboard theo quyền đọc tại thời điểm trả response."""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from fastapi import Request

from app.core.security import sanitize_config_for_response
from app.features.auth.dependencies import AuthDependencies
from app.features.config.repository import TUNNEL_LEGACY_TOP_LEVEL_KEYS, resolve_effective_tunnel_cfg


_SECTION_FIELDS = {
    # Weather has a dedicated Admin-only redacted projection; never expose its
    # geocoded coordinates through the broader /api/config endpoint.
    "ask": ("ask", "session"),
    "prompt": ("system_prompt", "ocr_instruction", "append_current_date"),
    "models": ("models",),
    "status": ("presence", "warp"),
}
_PUBLIC_LEGAL_FIELDS = ("active_tos_version", "tos_updated_at")


def _project_tunnel_fields(node: dict[str, Any]) -> dict[str, Any]:
    projected = {
        key: node[key] for key in TUNNEL_LEGACY_TOP_LEVEL_KEYS
        if key in node and type(node[key]) is bool and key not in ("cf_tunnel_mode", "cf_tunnel_token")
    }
    mode = node.get("cf_tunnel_mode")
    if isinstance(mode, str) and mode.strip().lower() in ("named", "quick"):
        projected["cf_tunnel_mode"] = mode.strip().lower()
    return projected


def has_current_step_up(request: Request, auth_deps: AuthDependencies) -> bool:
    valid, _, _ = auth_deps.inspect_step_up(
        request,
        user_id=str(getattr(request.state, "auth_user_id", "") or ""),
        session_id=str(getattr(request.state, "auth_session_id", "") or ""),
    )
    return valid


def can_read_section(request: Request, auth_deps: AuthDependencies, section: str) -> bool:
    return not auth_deps.is_section_locked(section) or has_current_step_up(request, auth_deps)


def project_config_response(
    cfg: dict[str, Any], request: Request, auth_deps: AuthDependencies,
) -> dict[str, Any]:
    # Cấu hình security chỉ có DTO riêng ở /api/dashboard-settings. Bootstrap SSR độc lập.
    visible: dict[str, Any] = {
        key: cfg[key] for key in ("updated_at", "updated_by") if isinstance(cfg.get(key), str)
    }
    legal = cfg.get("legal")
    if isinstance(legal, dict):
        visible["legal"] = {
            key: legal[key] for key in _PUBLIC_LEGAL_FIELDS
            if key in legal and (legal[key] is None or isinstance(legal[key], str))
        }

    valid = has_current_step_up(request, auth_deps)
    omitted: list[str] = []
    for section, fields in _SECTION_FIELDS.items():
        if not valid and auth_deps.is_section_locked(section):
            omitted.append(section)
        else:
            visible.update((key, cfg[key]) for key in fields if key in cfg)

    # Không cho sanitizer theo tên khóa xử lý scalar hoặc giá trị tùy ý tại nhánh Tunnel.
    safe = sanitize_config_for_response(visible)
    if "status" not in omitted:
        safe.update(_project_tunnel_fields(cfg))
        branch = cfg.get("tunnel")
        if isinstance(branch, dict):
            token = resolve_effective_tunnel_cfg(cfg).get("cf_tunnel_token")
            has_token = isinstance(token, str) and bool(token.strip())
            safe["tunnel"] = {
                **_project_tunnel_fields(branch),
                "has_cf_tunnel_token": has_token,
                "cf_tunnel_has_token": has_token,
            }
    return {"config": safe, "locked_sections_omitted": omitted}


async def project_models_runtime(
    request: Request, auth_deps: AuthDependencies, get_snapshot: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    if not can_read_section(request, auth_deps, "models"):
        return {}
    snapshot = await get_snapshot()
    # Không dùng kết quả dependency đầu request: grant có thể đã bị thu hồi trong await.
    return snapshot if can_read_section(request, auth_deps, "models") else {}


async def project_config_with_models(
    cfg: dict[str, Any], request: Request, auth_deps: AuthDependencies,
    get_snapshot: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    snapshot = await project_models_runtime(request, auth_deps, get_snapshot)
    response = project_config_response(cfg, request, auth_deps)
    response["models_runtime"] = {} if "models" in response["locked_sections_omitted"] else snapshot
    return response

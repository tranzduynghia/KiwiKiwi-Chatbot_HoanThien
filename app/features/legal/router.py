"""Router API quản trị nội dung Pháp lý Rich-Text 5 trang (đọc theo yêu cầu), danh sách chấp thuận ToS và Web Consent Gate."""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.core.security import apply_no_store_noindex_headers, is_prefetch_request
from app.core.timezone import format_timezone_badge, resolve_request_timezone
from app.features.auth.dependencies import AuthDependencies
from app.features.legal.defaults import LEGAL_DOC_KEYS
from app.features.legal.schemas import (
    AcceptTosPayload,
    PushTempDocumentPayload,
    SaveTempDocumentPayload,
    UpdateDiscordPromptPayload,
    UpdateLegalDocumentPayload,
)
from app.features.legal.service import LegalService


def _reject_temp_prefetch(request: Request) -> None:
    """Chặn ngay lập tức mọi request prefetch/prerender tới API `/temp` trước khi chạm Auth hoặc MongoDB."""
    if is_prefetch_request(request.headers):
        raise HTTPException(
            status_code=403,
            detail="Prefetch/prerender bị chặn đối với trang nháp /temp.",
        )


def _web_user_consent_key(user: dict[str, Any]) -> tuple[str, str]:
    """Xác định khóa định danh & tên hiển thị cho người dùng Web Dashboard khi kiểm tra/ghi nhận ToS."""
    discord_id = str(user.get("discord_id") or "").strip()
    if discord_id:
        display = str(user.get("display_name") or user.get("username") or discord_id)
        return discord_id, display
    username = str(user.get("username") or "admin").strip()
    return f"web:{username}", username


def create_legal_router(
    *,
    legal_service: LegalService,
    auth_deps: AuthDependencies,
) -> APIRouter:
    """Tạo các endpoint `/api/legal*` phục vụ tab Điều khoản & Pháp lý và Web Consent Gate."""
    router = APIRouter(prefix="/api/legal", tags=["legal"])

    async def _public_document(doc_key: str, request: Request, response: Response):
        """Đọc đúng một tài liệu công khai cho SPA mà không cần phiên Dashboard."""
        key = str(doc_key or "").strip().lower()
        if key == "tos":
            key = "toslinks"
        if key not in LEGAL_DOC_KEYS:
            raise HTTPException(status_code=404, detail="Không tìm thấy tài liệu pháp lý.")
        tz_name, tz_info = resolve_request_timezone(request.headers)
        doc = await legal_service.get_doc(key, tz_info=tz_info)
        # Phòng vệ khi đọc dữ liệu cũ đã lưu trước bộ lọc hiện hành.
        from app.features.legal.sanitizer import sanitize_legal_html
        from app.features.legal.sanitizer import build_google_fonts_stylesheet_urls

        doc["body"] = sanitize_legal_html(doc.get("body", ""))
        response.headers["Cache-Control"] = "public, s-maxage=86400, stale-while-revalidate=60"
        response.headers["Vary"] = "CF-Timezone"
        return {
            "doc": doc,
            "doc_key": key,
            "timezone": tz_name,
            "timezone_label": format_timezone_badge(tz_name, tz_info),
            "google_fonts_urls": build_google_fonts_stylesheet_urls(doc["body"]),
        }

    @router.get("/tos")
    async def api_get_public_tos(request: Request, response: Response):
        return await _public_document("toslinks", request, response)

    @router.get("/public/{doc_key}")
    async def api_get_public_legal_document(doc_key: str, request: Request, response: Response):
        return await _public_document(doc_key, request, response)

    @router.get("")
    async def api_get_legal(
        request: Request,
        doc_key: str = Query(default="toslinks"),
        tz: Optional[str] = Query(default=None),
        user: dict[str, Any] = Depends(auth_deps.require_section_unlocked("legal")),
    ):
        if str(doc_key or "").strip().lower() not in LEGAL_DOC_KEYS:
            raise HTTPException(status_code=400, detail="doc_key không hợp lệ.")
        tz_name, tz_info = resolve_request_timezone(request.headers, fallback_tz=tz)
        try:
            data = await legal_service.get_cms_overview(doc_key=doc_key, tz_info=tz_info)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            **data,
            "timezone": tz_name,
            "timezone_label": format_timezone_badge(tz_name, tz_info),
            "can_manage": bool(user.get("is_admin")),
        }

    @router.put("")
    async def api_update_legal(
        payload: UpdateLegalDocumentPayload,
        request: Request,
        admin: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("legal")),
    ):
        tz_name, tz_info = resolve_request_timezone(request.headers)
        actor, actor_type = auth_deps.actor_label(admin)
        try:
            await legal_service.update_document(
                doc_key=payload.doc_key,
                title=payload.title,
                subtitle=payload.subtitle,
                body=payload.body,
                active_tos_version=payload.active_tos_version,
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
                client_changes=payload.changes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        data = await legal_service.get_cms_overview(doc_key=payload.doc_key, tz_info=tz_info)
        return {
            "ok": True,
            **data,
            "timezone": tz_name,
            "timezone_label": format_timezone_badge(tz_name, tz_info),
        }

    @router.put("/discord-prompt")
    async def api_update_discord_prompt(
        payload: UpdateDiscordPromptPayload,
        admin: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("legal")),
    ):
        actor, actor_type = auth_deps.actor_label(admin)
        try:
            updated = await legal_service.update_discord_prompt_config(
                welcome_template=payload.discord_tos_welcome_template,
                update_template=payload.discord_tos_update_template,
                button_label=payload.discord_tos_button_label,
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
                client_changes=payload.changes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "discord_prompt": updated,
        }

    @router.get("/acceptances")
    async def api_list_tos_acceptances(
        request: Request,
        limit: int = Query(default=15, ge=1, le=50),
        cursor: Optional[str] = Query(default=None),
        q: str = Query(default=""),
        tz: Optional[str] = Query(default=None),
        _user: dict[str, Any] = Depends(auth_deps.require_section_unlocked("legal")),
    ):
        tz_name, tz_info = resolve_request_timezone(request.headers, fallback_tz=tz)
        result = await legal_service.list_acceptances(
            limit=limit,
            cursor=cursor,
            search=q,
            tz_info=tz_info,
        )
        return {
            **result,
            "timezone": tz_name,
            "timezone_label": format_timezone_badge(tz_name, tz_info),
        }

    @router.post("/acceptances/{discord_user_id}/revoke")
    async def api_revoke_tos_acceptance(
        discord_user_id: str,
        admin: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("legal")),
    ):
        actor, actor_type = auth_deps.actor_label(admin)
        try:
            result = await legal_service.revoke_user_consent(
                discord_user_id=discord_user_id,
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            **result,
        }

    @router.get("/consent-status")
    async def api_consent_status(user: dict[str, Any] = Depends(auth_deps.require_user)):
        uid, _ = _web_user_consent_key(user)
        status = await legal_service.get_user_consent_status(uid)
        return {
            **status,
            "requires_consent": not status["accepted"],
        }

    @router.get("/temp")
    async def api_get_temp_draft(
        request: Request,
        response: Response,
        tz: Optional[str] = Query(default=None),
        _: None = Depends(_reject_temp_prefetch),
        user: dict[str, Any] = Depends(auth_deps.require_section_unlocked("temp")),
    ):
        tz_name, tz_info = resolve_request_timezone(request.headers, fallback_tz=tz)
        doc = await legal_service.get_temp_document(tz_info=tz_info)
        # Dùng chung Response của dependency để FastAPI giữ cả Set-Cookie và header Step-up.
        apply_no_store_noindex_headers(response)
        return {
            "doc": doc,
            "active_tos_version": legal_service.active_tos_version,
            "timezone": tz_name,
            "timezone_label": format_timezone_badge(tz_name, tz_info),
            "can_manage": bool(user.get("is_admin")),
        }

    @router.put("/temp")
    async def api_save_temp_draft(
        payload: SaveTempDocumentPayload,
        request: Request,
        response: Response,
        _: None = Depends(_reject_temp_prefetch),
        admin: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("temp")),
    ):
        tz_name, tz_info = resolve_request_timezone(request.headers)
        actor, actor_type = auth_deps.actor_label(admin)
        try:
            await legal_service.save_temp_document(
                title=payload.title,
                subtitle=payload.subtitle,
                body=payload.body,
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
                client_changes=payload.changes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        doc = await legal_service.get_temp_document(tz_info=tz_info)
        apply_no_store_noindex_headers(response)
        return {
            "ok": True,
            "doc": doc,
            "active_tos_version": legal_service.active_tos_version,
            "timezone": tz_name,
            "timezone_label": format_timezone_badge(tz_name, tz_info),
        }

    @router.post("/temp/push")
    async def api_push_temp_to_page(
        payload: PushTempDocumentPayload,
        request: Request,
        response: Response,
        _: None = Depends(_reject_temp_prefetch),
        admin: dict[str, Any] = Depends(auth_deps.require_admin_section_unlocked("temp")),
    ):
        tz_name, tz_info = resolve_request_timezone(request.headers)
        actor, actor_type = auth_deps.actor_label(admin)
        try:
            await legal_service.push_temp_to_page(
                target_doc_key=payload.target_doc_key,
                title=payload.title,
                subtitle=payload.subtitle,
                body=payload.body,
                active_tos_version=payload.active_tos_version,
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
                client_changes=payload.changes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        data = await legal_service.get_cms_overview(doc_key=payload.target_doc_key, tz_info=tz_info)
        apply_no_store_noindex_headers(response)
        return {
            "ok": True,
            "pushed_to": payload.target_doc_key,
            **data,
            "timezone": tz_name,
            "timezone_label": format_timezone_badge(tz_name, tz_info),
        }

    @router.post("/accept")
    async def api_accept_tos(
        payload: AcceptTosPayload,
        user: dict[str, Any] = Depends(auth_deps.require_user),
    ):
        uid, display_name = _web_user_consent_key(user)
        doc = await legal_service.accept_current_tos(
            user_id=uid,
            username=display_name,
            source=payload.source or "web",
        )
        return {
            "ok": True,
            "accepted": True,
            "active_tos_version": doc["tos_accepted_version"],
            "consent_source": doc["consent_source"],
        }

    return router

"""Static HTML entry points for the client-rendered web application."""
from __future__ import annotations

from pathlib import Path
import os
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from app.core.security import apply_no_store_noindex_headers
from app.core.security import sanitize_https_url
from app.features.auth.dependencies import AuthDependencies
from app.features.auth.oauth import DiscordOAuthService
from app.core.sync import WriteBehindSyncCoordinator
from app.features.monitoring.stats import UsageStats

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SPA_DIR = PROJECT_ROOT / "static" / "spa"
PUBLIC_LEGAL_CACHE_CONTROL = "public, s-maxage=86400, stale-while-revalidate=60"
ASSET_VERSION = "".join(ch for ch in (os.getenv("BUILD_SHA") or "spa-20261222-weather") if ch.isalnum() or ch in "_-")[:24]


def create_pages_router(
    *,
    templates: Any = None,
    auth_deps: AuthDependencies,
    oauth_service: DiscordOAuthService,
    sync_coordinator: WriteBehindSyncCoordinator,
    get_bot: Optional[Callable[[], Any]] = None,
    usage_stats: Optional[UsageStats] = None,
    tunnel_origin_url: str = "http://127.0.0.1:8080",
    get_tunnel_running: Optional[Callable[[], bool]] = None,
    get_bot_status: Optional[Callable[[], str]] = None,
    legal_service: Optional[Any] = None,
    blacklist_repo: Optional[Any] = None,
) -> APIRouter:
    """Serve static SPA shells; page-specific state is fetched from JSON APIs."""
    del templates, sync_coordinator
    del tunnel_origin_url, get_tunnel_running, get_bot_status, legal_service, blacklist_repo
    router = APIRouter(tags=["pages"])

    def shell(name: str) -> FileResponse:
        return FileResponse(SPA_DIR / name, media_type="text/html; charset=utf-8")

    @router.api_route("/", methods=["GET", "HEAD"])
    async def root_page(request: Request):
        if request.method == "HEAD":
            return JSONResponse({"status": "ok"})
        user = await auth_deps.get_current_user(request)
        if getattr(request.state, "access_denied", False):
            return auth_deps.access_denied_response(request)
        return RedirectResponse(url="/dashboard" if user else "/login", status_code=302)

    @router.get("/api/public/branding")
    @router.get("/api/public/meta")
    async def public_branding(request: Request):
        bot = get_bot() if callable(get_bot) else None
        user = getattr(bot, "user", None) if bot is not None else None
        avatar = getattr(user, "display_avatar", None) if user is not None else None
        if avatar is not None:
            sized = avatar.with_size(128) if callable(getattr(avatar, "with_size", None)) else avatar
            avatar_url = sanitize_https_url(str(getattr(sized, "url", "") or getattr(avatar, "url", "") or ""))
        else:
            avatar_url = ""
        name = str(getattr(user, "display_name", "") or getattr(user, "name", "") or "KiwiKiwi")
        if not avatar_url and usage_stats is not None:
            cached_url, cached_name = await usage_stats.get_cached_bot_branding()
            avatar_url = sanitize_https_url(cached_url) or avatar_url
            name = cached_name or name
        return {
            "bot_avatar_url": avatar_url,
            "bot_display_name": name,
            "discord_enabled": oauth_service.is_enabled(request),
        }

    @router.get("/login")
    async def login_page():
        return apply_no_store_noindex_headers(shell("login.html"))

    @router.get("/dashboard")
    async def dashboard_page():
        # Always serve the inert shell; the protected bootstrap and feature APIs gate all user data.
        return apply_no_store_noindex_headers(shell("dashboard.html"))

    @router.get("/temp")
    async def private_temp_draft_page():
        # The shell contains no draft data; protected APIs and client bootstrap enforce access.
        return apply_no_store_noindex_headers(shell("temp-draft.html"))

    @router.get("/toslinks")
    @router.get("/legal")
    @router.get("/terms")
    @router.get("/policies")
    @router.get("/guidelines")
    async def public_legal_page():
        response = shell("legal.html")
        response.headers["Cache-Control"] = PUBLIC_LEGAL_CACHE_CONTROL
        response.headers["Vary"] = "CF-Timezone"
        return response

    @router.get("/me")
    async def user_portal_page(request: Request):
        user = await auth_deps.get_current_user(request)
        if not user:
            if getattr(request.state, "access_denied", False):
                return auth_deps.access_denied_response(request)
            return RedirectResponse(url="/login", status_code=302)
        return RedirectResponse(url="/dashboard", status_code=302)

    return router

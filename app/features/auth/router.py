"""Router FastAPI cho xác thực kép (Password + Discord OAuth2) và quản lý tài khoản Dashboard."""
from __future__ import annotations

import re
import secrets
import time
from typing import Any, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.background import BackgroundTask

from app.core.settings import DEFAULT_OCR_INSTRUCTION, DEFAULT_SYSTEM_PROMPT
from app.core.security import (
    SlidingWindowRateLimiter,
)
from app.core.sync import WriteBehindSyncCoordinator
from app.core.timezone import extract_cf_country, format_timezone_badge, resolve_request_timezone
from app.features.auth.dependencies import (
    AuthDependencies,
    CSRF_COOKIE_NAME,
    CSRF_TOKEN_MAX_AGE,
    OAUTH_STATE_COOKIE_NAME,
    OAUTH_STATE_MAX_AGE,
    STEP_UP_COOKIE_NAME,
    StepUpRequiredError,
)
from app.features.auth.login_history import AdminLoginHistoryRepository, extract_client_ip as _extract_client_ip
from app.features.auth.oauth import DiscordOAuthError, DiscordOAuthService
from app.features.auth.repository import CredentialStorageUnavailable, PasswordChangeConflict
from app.features.auth.schemas import (
    ChangePasswordPayload,
    CreateUserPayload,
    LoginPayload,
    StepUpPasswordPayload,
)
from app.features.auth.service import AuthService
from app.features.permissions.service import PermissionService

DISCORD_AVATAR_HASH_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
STEP_UP_TAB_MAP = {
    "perms": "perms",
    "admin": "perms",
    "permissions": "perms",
    "sessions": "sessions",
    "session": "sessions",
    "temp": "temp",
    "temp-page": "temp-page",
    "dashboard-settings": "dashboard-settings",
    "legal": "legal",
    "audit": "audit",
    "ask": "ask",
    "prompt": "prompt",
    "models": "models",
    "status": "status",
}


def _normalize_step_up_tab(raw_tab: Optional[str]) -> str:
    """Chuẩn hóa tên tab nhạy cảm đích cho luồng Discord OAuth2 Step-up (chống Open Redirect)."""
    cleaned = str(raw_tab or "").strip().lower().lstrip("#")
    return STEP_UP_TAB_MAP.get(cleaned, "perms")


def _matches_oauth_value(left: Any, right: Any) -> bool:
    return (
        isinstance(left, str) and isinstance(right, str)
        and bool(left) and left.isascii() and right.isascii()
        and secrets.compare_digest(left, right)
    )


def _login_error_redirect(
    message: str,
    *,
    clear_oauth_state: bool = False,
    secure: bool = False,
) -> RedirectResponse:
    """Chuyển hướng về trang đăng nhập kèm thông báo lỗi rút gọn trên query string (và dọn cookie OAuth state nếu cần)."""
    clean_msg = " ".join(str(message or "").split()).strip()[:200]
    response = RedirectResponse(url="/login?" + urlencode({"error": clean_msg}), status_code=302)
    if clear_oauth_state:
        response.delete_cookie(
            key=OAUTH_STATE_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=secure,
        )
    return response


def create_auth_router(
    auth_service: AuthService,
    oauth_service: DiscordOAuthService,
    permission_service: PermissionService,
    sync_coordinator: WriteBehindSyncCoordinator,
    auth_deps: AuthDependencies,
    login_history_repo: Optional[AdminLoginHistoryRepository] = None,
    blacklist_repo: Any = None,
) -> APIRouter:
    """Tạo router cho `/auth/*`, `/api/me`, `/api/auth/login-history` và `/api/permissions/users*`."""
    router = APIRouter(tags=["auth"])
    login_ip_limiter = SlidingWindowRateLimiter(max_attempts=5, window_seconds=60.0, max_keys=2048)
    login_user_limiter = SlidingWindowRateLimiter(max_attempts=5, window_seconds=60.0, max_keys=1024)
    stepup_ip_limiter = SlidingWindowRateLimiter(max_attempts=5, window_seconds=60.0, max_keys=1024)
    stepup_user_limiter = SlidingWindowRateLimiter(max_attempts=5, window_seconds=60.0, max_keys=1024)

    @router.get("/api/csrf-token")
    async def api_csrf_token(request: Request):
        """Issue a short-lived CSRF token bound to the active session or anonymous login browser."""
        cookie_response = JSONResponse({})
        token = auth_deps.issue_csrf_token(request, cookie_response)
        response = JSONResponse({"csrf_token": token, "expires_in": CSRF_TOKEN_MAX_AGE})
        for name, value in cookie_response.headers.items():
            if name.lower() == "set-cookie":
                response.headers.append(name, value)
        return response

    def _blacklist_denial(uid: str) -> str | None:
        return blacklist_repo.access_denial_fast(uid) if blacklist_repo is not None else None

    async def _access_denied_redirect(request: Request, user: dict[str, Any], reason: str):
        await auth_deps.record_access_denial(request, user, reason)
        response = auth_deps.access_denied_response(request)
        auth_deps.revoke_step_up(request)
        auth_deps.clear_step_up_cookie(response, request)
        response.delete_cookie(
            OAUTH_STATE_COOKIE_NAME, path="/", httponly=True, samesite="lax",
            secure=auth_deps.is_secure_cookie_request(request),
        )
        return response

    def _begin_step_up(method: str):
        async def _dep(request: Request) -> str | None:
            return auth_deps.begin_step_up(request, method=method)

        return _dep

    def _step_up_error_redirect(
        target_tab: str,
        error_code: str,
        *,
        request: Request,
        clear_oauth_state: bool = True,
    ) -> RedirectResponse:
        safe_tab = _normalize_step_up_tab(target_tab)
        safe_code = re.sub(r"[^a-z0-9_-]", "", str(error_code or "failed").lower())[:64] or "failed"
        if safe_tab == "temp-page":
            target_url = f"/temp?{urlencode({'step_up_error': safe_code})}"
        elif safe_tab == "temp":
            target_url = f"/dashboard?{urlencode({'step_up_error': safe_code})}#legal"
        else:
            target_url = f"/dashboard?{urlencode({'step_up_error': safe_code})}#{safe_tab}"
        response = RedirectResponse(
            url=target_url,
            status_code=302,
        )
        is_secure = auth_deps.is_secure_cookie_request(request)
        if clear_oauth_state:
            response.delete_cookie(
                key=OAUTH_STATE_COOKIE_NAME,
                path="/",
                httponly=True,
                samesite="lax",
                secure=is_secure,
            )
        auth_deps.clear_step_up_cookie(response, request)
        return response

    async def _record_login_event(
        request: Request,
        *,
        username: str,
        status: str,
        auth_method: str,
        failure_reason: Optional[str] = None,
    ) -> None:
        if login_history_repo is None:
            return
        tz_name, _ = resolve_request_timezone(request.headers)
        await login_history_repo.record_attempt(
            username=username,
            status=status,
            failure_reason=failure_reason,
            auth_method=auth_method,
            ip_address=_extract_client_ip(request),
            country_code=extract_cf_country(request.headers),
            client_timezone=tz_name,
            user_agent=request.headers.get("user-agent") or "",
        )

    # ------------------------------------------------------------------
    # Xác thực kép: Username/Password + Discord OAuth2
    # ------------------------------------------------------------------
    @router.post("/auth/login")
    async def auth_login(payload: LoginPayload, request: Request):
        client_ip = _extract_client_ip(request)
        uname_key = payload.username.strip().lower()

        ip_ok, ip_retry = login_ip_limiter.check(client_ip)
        user_ok, user_retry = login_user_limiter.check(uname_key)
        if not ip_ok or not user_ok:
            retry_after = max(ip_retry, user_retry, 1)
            await _record_login_event(
                request,
                username=uname_key or "unknown",
                status="failed",
                auth_method="password",
                failure_reason="rate_limited",
            )
            return JSONResponse(
                {"detail": f"Quá nhiều lần đăng nhập sai. Vui lòng thử lại sau {retry_after} giây."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )

        user = await auth_service.authenticate_password(payload.username, payload.password)
        if not user:
            login_ip_limiter.record_failure(client_ip)
            login_user_limiter.record_failure(uname_key)
            await _record_login_event(
                request,
                username=uname_key or "unknown",
                status="failed",
                auth_method="password",
                failure_reason="invalid_credentials",
            )
            raise HTTPException(status_code=401, detail="Sai tên đăng nhập hoặc mật khẩu.")

        login_user_limiter.reset(uname_key)
        cookie_session_data = {
            "auth_type": "password",
            "username": user["username"],
            "display_name": user["username"],
            "role": user["role"],
            "is_admin": user["is_admin"],
            "session_version": user.get("session_version", ""),
            "session_id": secrets.token_urlsafe(16),
            "login_at": int(time.time()),
        }
        public_user = auth_deps.public_user_payload(cookie_session_data)
        # Không await I/O lịch sử giữa lần kiểm credential cuối và lúc ký cookie.
        response = JSONResponse(
            {"ok": True, "user": public_user},
            background=BackgroundTask(
                _record_login_event, request, username=user["username"], status="success", auth_method="password",
            ),
        )
        auth_deps.set_session_cookie(response, request, cookie_session_data)
        auth_deps.clear_step_up_cookie(response, request)
        return response

    @router.get("/auth/discord")
    async def auth_discord_start(request: Request):
        client_id, client_secret, redirect_uri = oauth_service.resolve_config(request)
        if not client_id or not client_secret:
            return _login_error_redirect("Chưa cấu hình DISCORD_CLIENT_ID / DISCORD_CLIENT_SECRET trong .env")

        state = secrets.token_urlsafe(24)
        authorize_url = oauth_service.build_authorize_url(client_id, redirect_uri, state)
        response = RedirectResponse(url=authorize_url, status_code=302)
        response.set_cookie(
            key=OAUTH_STATE_COOKIE_NAME,
            value=auth_deps.signer.encode({"state": state}),
            max_age=OAUTH_STATE_MAX_AGE,
            path="/",
            httponly=True,
            samesite="lax",
            secure=auth_deps.is_secure_cookie_request(request),
        )
        return response

    @router.get("/auth/discord/callback")
    async def auth_discord_callback(
        request: Request,
        code: Optional[str] = None,
        state: Optional[str] = None,
        error: Optional[str] = None,
    ):
        is_secure = auth_deps.is_secure_cookie_request(request)
        saved_payload = auth_deps.signer.decode(
            request.cookies.get(OAUTH_STATE_COOKIE_NAME),
            max_age=OAUTH_STATE_MAX_AGE,
        )

        # Luồng riêng cho Step-up Authentication bằng Discord OAuth2
        if isinstance(saved_payload, dict) and saved_payload.get("mode") == "step_up":
            target_tab = _normalize_step_up_tab(saved_payload.get("tab"))
            if error:
                return _step_up_error_redirect(target_tab, "cancelled", request=request)
            if not code or not state:
                return _step_up_error_redirect(target_tab, "missing_params", request=request)

            saved_state = saved_payload.get("state")
            if not _matches_oauth_value(saved_state, state):
                return _step_up_error_redirect(target_tab, "invalid_state", request=request)

            decoded_state = auth_deps.signer.decode(state, max_age=OAUTH_STATE_MAX_AGE)
            if (
                not isinstance(decoded_state, dict)
                or decoded_state.get("mode") != "step_up"
                or not _matches_oauth_value(decoded_state.get("uid"), saved_payload.get("uid"))
                or not _matches_oauth_value(decoded_state.get("sid"), saved_payload.get("sid"))
                or decoded_state.get("nonce") != saved_payload.get("nonce")
            ):
                return _step_up_error_redirect(target_tab, "invalid_state", request=request)

            current_user = await auth_deps.get_current_user(request)
            if getattr(request.state, "access_denied", False):
                return await _access_denied_redirect(request, {}, "not_authorized")
            current_uid = str(getattr(request.state, "auth_user_id", "") or "")
            current_sid = str(getattr(request.state, "auth_session_id", "") or "")
            expected_discord_id = str(saved_payload.get("uid") or "").strip()
            if (
                not current_user
                or current_user.get("auth_type") != "discord"
                or not expected_discord_id.isdigit()
                or not _matches_oauth_value(current_user.get("discord_id"), expected_discord_id)
                or not _matches_oauth_value(current_sid, saved_payload.get("sid"))
            ):
                return _step_up_error_redirect(target_tab, "session_mismatch", request=request)

            challenge = str(decoded_state.get("nonce") or "")
            if not auth_deps.is_step_up_pending(current_uid, current_sid, challenge):
                return _step_up_error_redirect(target_tab, "challenge_expired", request=request)

            client_id, client_secret, redirect_uri = oauth_service.resolve_config(request)
            try:
                discord_user = await oauth_service.fetch_discord_user(
                    code=code,
                    client_id=client_id,
                    client_secret=client_secret,
                    redirect_uri=redirect_uri,
                )
            except DiscordOAuthError:
                return _step_up_error_redirect(target_tab, "oauth_failed", request=request)

            returned_uid = str(discord_user.get("id", "")).strip()
            if not returned_uid.isdigit() or not _matches_oauth_value(returned_uid, expected_discord_id):
                return _step_up_error_redirect(target_tab, "discord_mismatch", request=request)
            denial = _blacklist_denial(returned_uid)
            if denial is not None:
                return await _access_denied_redirect(request, current_user, denial)

            allowed, _is_admin = await permission_service.can_access_dashboard(returned_uid)
            denial = _blacklist_denial(returned_uid)
            if denial is not None or not allowed:
                return await _access_denied_redirect(request, current_user, denial or "not_authorized")

            if target_tab == "temp-page":
                ok_url = "/temp?step_up=ok"
            elif target_tab == "temp":
                ok_url = "/dashboard?step_up=ok&step_up_tab=temp#legal"
            else:
                ok_url = f"/dashboard?step_up=ok#{target_tab}"
            response = RedirectResponse(url=ok_url, status_code=302)
            response.delete_cookie(
                key=OAUTH_STATE_COOKIE_NAME,
                path="/",
                httponly=True,
                samesite="lax",
                secure=is_secure,
            )
            if not auth_deps.complete_step_up(
                response,
                request,
                user_id=current_uid,
                session_id=current_sid,
                challenge=challenge,
                method="discord",
            ):
                return _step_up_error_redirect(target_tab, "challenge_expired", request=request)
            return response

        if error:
            safe_err = re.sub(r"[^A-Za-z0-9_ -]", "", str(error))[:64] or "access_denied"
            await _record_login_event(
                request,
                username="discord-oauth",
                status="failed",
                auth_method="discord_oauth",
                failure_reason=f"oauth_{safe_err}",
            )
            return _login_error_redirect(
                f"Đăng nhập Discord bị hủy: {safe_err}",
                clear_oauth_state=True,
                secure=is_secure,
            )
        if not code or not state:
            await _record_login_event(
                request,
                username="discord-oauth",
                status="failed",
                auth_method="discord_oauth",
                failure_reason="missing_oauth_params",
            )
            return _login_error_redirect(
                "Thiếu tham số xác thực từ Discord OAuth2.",
                clear_oauth_state=True,
                secure=is_secure,
            )

        saved_state = saved_payload.get("state") if isinstance(saved_payload, dict) else None
        if not _matches_oauth_value(saved_state, state):
            await _record_login_event(
                request,
                username="discord-oauth",
                status="failed",
                auth_method="discord_oauth",
                failure_reason="invalid_oauth_state",
            )
            return _login_error_redirect(
                "Phiên OAuth2 không hợp lệ hoặc đã hết hạn. Vui lòng thử lại.",
                clear_oauth_state=True,
                secure=is_secure,
            )

        client_id, client_secret, redirect_uri = oauth_service.resolve_config(request)
        try:
            discord_user = await oauth_service.fetch_discord_user(
                code=code,
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=redirect_uri,
            )
        except DiscordOAuthError as exc:
            await _record_login_event(
                request,
                username="discord-oauth",
                status="failed",
                auth_method="discord_oauth",
                failure_reason="oauth_exchange_failed",
            )
            return _login_error_redirect(str(exc), clear_oauth_state=True, secure=is_secure)

        uid = str(discord_user.get("id", "")).strip()
        if not uid.isascii() or not uid.isdigit():
            await _record_login_event(
                request,
                username="discord-oauth",
                status="failed",
                auth_method="discord_oauth",
                failure_reason="invalid_discord_id",
            )
            return _login_error_redirect(
                "Không xác thực được Discord User ID hợp lệ.",
                clear_oauth_state=True,
                secure=is_secure,
            )

        uname_label = str(discord_user.get("username") or uid)[:64]
        denial = _blacklist_denial(uid)
        allowed, is_admin = False, False
        if denial is None:
            allowed, is_admin = await permission_service.can_access_dashboard(uid)
            denial = _blacklist_denial(uid)
        if denial is not None or not allowed:
            return await _access_denied_redirect(
                request, {"auth_type": "discord", "discord_id": uid, "username": uname_label},
                denial or "not_authorized",
            )

        raw_avatar = str(discord_user.get("avatar") or "").strip()
        avatar_url = (
            f"https://cdn.discordapp.com/avatars/{uid}/{raw_avatar}.png?size=64"
            if raw_avatar and DISCORD_AVATAR_HASH_RE.fullmatch(raw_avatar)
            else ""
        )
        session_data = {
            "auth_type": "discord",
            "discord_id": uid,
            "username": uname_label,
            "display_name": str(discord_user.get("global_name") or discord_user.get("username") or uid)[:64],
            "avatar_url": avatar_url,
            "role": "admin" if is_admin else "operator",
            "is_admin": is_admin,
            "session_id": secrets.token_urlsafe(16),
            "login_at": int(time.time()),
        }
        response = RedirectResponse(
            url="/dashboard", status_code=302,
            background=BackgroundTask(
                _record_login_event, request, username=f"{uname_label} ({uid})",
                status="success", auth_method="discord_oauth",
            ),
        )
        response.delete_cookie(
            key=OAUTH_STATE_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=is_secure,
        )
        auth_deps.set_session_cookie(response, request, session_data)
        auth_deps.clear_step_up_cookie(response, request)
        return response

    def _logout_response(request: Request, redirect: str = "/login") -> RedirectResponse:
        # Chỉ nhận đường dẫn nội bộ đơn giản; chặn URL tuyệt đối, //, \, %, và ký tự điều khiển.
        safe_redirect = redirect if re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]*", redirect) else "/login"
        response = RedirectResponse(url=safe_redirect, status_code=303)
        auth_deps.revoke_step_up(request)
        auth_deps.revoke_session(request)
        auth_deps.clear_session_cookie(response, request)
        auth_deps.clear_step_up_cookie(response, request)
        response.delete_cookie(
            OAUTH_STATE_COOKIE_NAME, path="/", httponly=True, samesite="lax",
            secure=auth_deps.is_secure_cookie_request(request),
        )
        response.delete_cookie(
            CSRF_COOKIE_NAME, path="/", httponly=True, samesite="lax",
            secure=auth_deps.is_secure_cookie_request(request),
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.post("/auth/logout")
    async def auth_logout(request: Request):
        return _logout_response(request)

    @router.get("/logout")
    async def logout(request: Request, redirect: str = "/login"):
        # Không cho website khác chủ động đăng xuất người dùng qua điều hướng GET.
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(status_code=403, detail="Không cho phép đăng xuất từ website khác.")
        # Chỉ xóa cookie xác thực, không xóa dữ liệu giao diện hoặc kiwi_theme.
        return _logout_response(request, redirect)

    # ------------------------------------------------------------------
    # Step-up Authentication (server-side grant, sliding idle window)
    # ------------------------------------------------------------------
    @router.get("/api/auth/step-up/status")
    async def api_step_up_status(
        request: Request,
        _user: dict[str, Any] = Depends(auth_deps.require_user),
    ):
        """Kiểm tra trạng thái Step-up hiện tại mà KHÔNG làm trượt `last_active_at`."""
        user_id = str(getattr(request.state, "auth_user_id", "") or "")
        session_id = str(getattr(request.state, "auth_session_id", "") or "")
        valid, remaining, _payload = auth_deps.inspect_step_up(
            request,
            user_id=user_id,
            session_id=session_id,
        )
        response = JSONResponse({
            "unlocked": valid,
            "remaining_seconds": remaining if valid else 0,
            "timeout_seconds": auth_deps.get_step_up_cooldown_seconds(),
        })
        if not valid and request.cookies.get(STEP_UP_COOKIE_NAME):
            auth_deps.clear_step_up_cookie(response, request)
        return response

    @router.post("/api/auth/step-up/password")
    async def api_step_up_password(
        payload: StepUpPasswordPayload,
        request: Request,
        challenge: str | None = Depends(_begin_step_up("password")),
        user: dict[str, Any] = Depends(auth_deps.require_user),
    ):
        """Xác thực lại mật khẩu quản trị (có rate-limit) để cấp cookie `kiwikiwi_stepup` 60s."""
        client_ip = _extract_client_ip(request)
        user_id = str(getattr(request.state, "auth_user_id", "") or "")
        session_id = str(getattr(request.state, "auth_session_id", "") or "")

        ip_ok, ip_retry = stepup_ip_limiter.check(client_ip)
        user_ok, user_retry = stepup_user_limiter.check(user_id or client_ip)
        if not ip_ok or not user_ok:
            retry_after = max(ip_retry, user_retry, 1)
            return JSONResponse(
                {"detail": f"Quá nhiều lần xác thực sai. Vui lòng thử lại sau {retry_after} giây."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )

        if user.get("auth_type") != "password":
            raise HTTPException(
                status_code=400,
                detail="Phiên hiện tại đăng nhập bằng Discord — vui lòng xác thực lại bằng Discord OAuth2.",
            )

        if not challenge or not auth_deps.is_step_up_pending(user_id, session_id, challenge):
            raise StepUpRequiredError()
        ok = await auth_service.verify_user_password(str(user.get("username") or ""), payload.password)
        if not ok:
            stepup_ip_limiter.record_failure(client_ip)
            stepup_user_limiter.record_failure(user_id or client_ip)
            raise HTTPException(status_code=401, detail="Mật khẩu xác thực không chính xác.")

        now_ts = int(time.time())
        response = JSONResponse({
            "ok": True,
            "expires_in": auth_deps.get_step_up_cooldown_seconds(),
            "last_active_at": now_ts,
        })
        if not auth_deps.complete_step_up(
            response,
            request,
            user_id=user_id,
            session_id=session_id,
            challenge=challenge,
            method="password",
            now=now_ts,
        ):
            raise StepUpRequiredError()
        stepup_user_limiter.reset(user_id or client_ip)
        return response

    @router.get("/api/auth/step-up/discord")
    async def api_step_up_discord(
        request: Request,
        tab: Optional[str] = Query(default="perms", max_length=32),
        challenge: str | None = Depends(_begin_step_up("discord")),
        user: dict[str, Any] = Depends(auth_deps.require_user),
    ):
        """Khởi tạo luồng xác thực lại qua Discord OAuth2 với state đã ký lưu target tab hash."""
        target_tab = _normalize_step_up_tab(tab)
        if user.get("auth_type") != "discord":
            return _step_up_error_redirect(target_tab, "not_discord", request=request, clear_oauth_state=False)

        expected_discord_id = str(user.get("discord_id") or "").strip()
        session_id = str(getattr(request.state, "auth_session_id", "") or "")
        user_id = str(getattr(request.state, "auth_user_id", "") or "")
        if (
            not expected_discord_id.isdigit()
            or not challenge
            or not auth_deps.is_step_up_pending(user_id, session_id, challenge)
        ):
            return _step_up_error_redirect(target_tab, "session_invalid", request=request, clear_oauth_state=False)

        client_id, client_secret, redirect_uri = oauth_service.resolve_config(request)
        if not client_id or not client_secret:
            return _step_up_error_redirect(target_tab, "oauth_not_configured", request=request, clear_oauth_state=False)

        signed_state = auth_deps.signer.encode({
            "mode": "step_up",
            "nonce": challenge,
            "uid": expected_discord_id,
            "sid": session_id,
            "tab": target_tab,
        })
        authorize_url = oauth_service.build_authorize_url(client_id, redirect_uri, signed_state)
        response = RedirectResponse(url=authorize_url, status_code=302)
        response.set_cookie(
            key=OAUTH_STATE_COOKIE_NAME,
            value=auth_deps.signer.encode({
                "mode": "step_up",
                "state": signed_state,
                "nonce": challenge,
                "uid": expected_discord_id,
                "sid": session_id,
                "tab": target_tab,
            }),
            max_age=OAUTH_STATE_MAX_AGE,
            path="/",
            httponly=True,
            samesite="lax",
            secure=auth_deps.is_secure_cookie_request(request),
        )
        return response

    @router.post("/api/auth/step-up/ping")
    async def api_step_up_ping(
        _user: dict[str, Any] = Depends(auth_deps.require_step_up_auth),
    ):
        """Gia hạn nhẹ cookie `kiwikiwi_stepup` khi người dùng đang thao tác thật trên giao diện."""
        return {
            "ok": True,
            "expires_in": auth_deps.get_step_up_cooldown_seconds(),
        }

    @router.post("/api/auth/step-up/lock")
    async def api_step_up_lock(
        request: Request,
        _user: dict[str, Any] = Depends(auth_deps.require_user),
    ):
        """Thu hồi grant/challenge của SID hiện tại và xóa cookie Step-up."""
        response = JSONResponse({"ok": True, "locked": True})
        auth_deps.revoke_step_up(request)
        auth_deps.clear_step_up_cookie(response, request)
        return response

    # ------------------------------------------------------------------
    # Thông tin phiên hiện tại, Lịch sử đăng nhập & Quản trị tài khoản Dashboard
    # ------------------------------------------------------------------
    @router.get("/api/me")
    async def api_me(user: dict[str, Any] = Depends(auth_deps.require_user)):
        # Blacklist đã được kiểm tra tập trung (kèm ghi lịch sử) trong require_user.
        return {"user": auth_deps.public_user_payload(user)}

    @router.get("/api/dashboard-bootstrap")
    async def api_dashboard_bootstrap(
        request: Request,
        user: dict[str, Any] = Depends(auth_deps.require_user),
    ):
        """Trả dữ liệu khởi tạo tối thiểu cho SPA sau khi phiên đã được xác thực."""
        return {
            "user": auth_deps.public_user_payload(user),
            "default_system_prompt": DEFAULT_SYSTEM_PROMPT,
            "default_ocr_instruction": DEFAULT_OCR_INSTRUCTION,
            "is_admin": bool(user.get("is_admin")),
            "auth_type": str(user.get("auth_type") or "password"),
            "discord_oauth_enabled": oauth_service.is_enabled(request),
            "step_up_timeout_seconds": auth_deps.get_step_up_cooldown_seconds(),
            "locked_sections": auth_deps.get_locked_sections(),
        }

    @router.get("/api/public/bootstrap")
    async def api_public_bootstrap(request: Request):
        """Thông tin công khai cần thiết để dựng màn đăng nhập, không chứa dữ liệu phiên."""
        return {
            "discord_oauth_enabled": oauth_service.is_enabled(request),
            "db_connected": bool(sync_coordinator.connected),
        }

    @router.get("/api/auth/login-history")
    async def api_login_history(
        request: Request,
        limit: int = Query(default=15, ge=1, le=50),
        cursor: Optional[str] = Query(default=None),
        status: str = Query(default="all"),
        tz: Optional[str] = Query(default=None),
        _user: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        tz_name, tz_info = resolve_request_timezone(request.headers, fallback_tz=tz)
        if login_history_repo is None:
            return {
                "items": [],
                "total": 0,
                "limit": limit,
                "status_filter": status,
                "cursor": "0",
                "next_cursor": None,
                "prev_cursor": None,
                "has_more": False,
                "timezone": tz_name,
                "timezone_label": format_timezone_badge(tz_name, tz_info),
            }
        result = await login_history_repo.list_history(
            limit=limit,
            cursor=cursor,
            status_filter=status,
            tz_info=tz_info,
        )
        return {
            **result,
            "timezone": tz_name,
            "timezone_label": format_timezone_badge(tz_name, tz_info),
        }

    @router.get("/api/permissions/users")
    async def api_list_users(user: dict[str, Any] = Depends(auth_deps.require_admin_step_up)):
        return {
            "items": await auth_service.list_users(),
            "can_manage": bool(user.get("is_admin")),
        }

    @router.post("/api/permissions/users")
    async def api_create_user(
        payload: CreateUserPayload,
        admin: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        try:
            actor, actor_type = auth_deps.actor_label(admin)
            created = await auth_service.create_user(
                payload.username,
                payload.password,
                role=payload.role,
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
            )
            return {"ok": True, "item": created, "sync": sync_coordinator.sync_status()}
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/api/permissions/users/{username}/password")
    async def api_change_password(
        username: str,
        payload: ChangePasswordPayload,
        admin: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        try:
            actor, actor_type = auth_deps.actor_label(admin)
            updated = await auth_service.change_password(
                username,
                payload.password,
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
            )
            if not updated:
                raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản.")
            return {"ok": True}
        except PasswordChangeConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except CredentialStorageUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/permissions/users/{username}")
    async def api_delete_user(
        username: str,
        admin: dict[str, Any] = Depends(auth_deps.require_admin_step_up),
    ):
        try:
            actor, actor_type = auth_deps.actor_label(admin)
            deleted = await auth_service.delete_user(
                username,
                current_admin=admin,
                actor=actor,
                actor_type=actor_type,
                actor_meta=auth_deps.actor_meta(admin),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản.")
        return {"ok": True}

    return router

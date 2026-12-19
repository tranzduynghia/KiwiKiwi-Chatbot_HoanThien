"""Dependency xác thực phiên đăng nhập FastAPI và tiện ích cookie cho Dashboard."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import time
from time import monotonic
from typing import Any, Optional

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse

from app.core.security import SessionTokenSigner, is_trusted_proxy_ip, sanitize_https_url
from app.core.timezone import extract_cf_country, resolve_request_timezone
from app.features.auth.login_history import extract_client_ip
from app.features.auth.step_up import StepUpStore
from app.features.permissions.service import PermissionService

SESSION_COOKIE_NAME = "kiwikiwi_session"
CSRF_COOKIE_NAME = "kiwikiwi_csrf"
OAUTH_STATE_COOKIE_NAME = "kiwikiwi_oauth_state"
STEP_UP_COOKIE_NAME = "kiwikiwi_stepup"
STEP_UP_IDLE_SECONDS = 60
STEP_UP_DETAIL = "STEP_UP_REQUIRED"
DEFAULT_SESSION_MAX_AGE = 60 * 60 * 24  # 24 giờ (mặc định an toàn)
OAUTH_STATE_MAX_AGE = 300  # 5 phút
CSRF_TOKEN_MAX_AGE = 60 * 60
UNAUTHORIZED_LOGIN_URL = "/login#forbidden"
MAX_REVOKED_SESSIONS = 2048


class AccessDeniedError(HTTPException):
    """Từ chối quyền thực sự, không bao gồm hết phiên hoặc Step-up Auth."""

    def __init__(self) -> None:
        super().__init__(status_code=403, detail="Không có quyền truy cập.")


class StepUpRequiredError(Exception):
    """Ngoại lệ bắt buộc xác thực lại (Step-up Auth) — trả HTTP 403 và xóa cookie kiwikiwi_stepup."""


def _resolve_session_max_age() -> int:
    """Đọc thời hạn phiên từ `SESSION_MAX_AGE_SECONDS` và kẹp trong khoảng 5 phút..7 ngày."""
    raw = (os.getenv("SESSION_MAX_AGE_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_SESSION_MAX_AGE
    try:
        parsed = int(raw)
        return max(300, min(60 * 60 * 24 * 7, parsed))
    except ValueError:
        return DEFAULT_SESSION_MAX_AGE


SESSION_MAX_AGE = _resolve_session_max_age()


class AuthDependencies:
    """Cung cấp các dependency FastAPI (`require_user`, `require_admin`) và xử lý cookie phiên."""

    def __init__(
        self,
        signer: SessionTokenSigner,
        permission_service: PermissionService,
        user_repo: Any = None,
        config_repo: Any = None,
        blacklist_repo: Any = None,
        step_up_store: StepUpStore | None = None,
        login_history_repo: Any = None,
    ):
        self.signer = signer
        self.stepup_signer = signer.derive_signer("kiwikiwi-stepup-v1")
        self.csrf_signer = signer.derive_signer("kiwikiwi-csrf-v1")
        self._permissions = permission_service
        self._users = user_repo
        self._config_repo = config_repo
        self._blacklist_repo = blacklist_repo
        self._step_up_store = step_up_store if step_up_store is not None else StepUpStore()
        self._login_history_repo = login_history_repo
        self._revoked_sessions: dict[str, float] = {}
        self._session_epoch = ""

    def _prune_revoked_sessions(self) -> None:
        now = monotonic()
        self._revoked_sessions = {key: expiry for key, expiry in self._revoked_sessions.items() if expiry > now}

    def revoke_session(self, request: Request) -> None:
        """Thu hồi token đã ký; khi đầy bộ nhớ, vô hiệu hóa thế hệ cũ thay vì quên token."""
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        if not raw or self.signer.decode(raw, max_age=SESSION_MAX_AGE) is None:
            return
        self._prune_revoked_sessions()
        if len(self._revoked_sessions) >= MAX_REVOKED_SESSIONS:
            self._session_epoch = secrets.token_urlsafe(16)
            self._revoked_sessions.clear()
        self._revoked_sessions[hashlib.sha256(raw.encode()).hexdigest()] = monotonic() + SESSION_MAX_AGE

    async def record_access_denial(self, request: Request, user: dict[str, Any], reason: str) -> None:
        """Ghi tối đa một lượt từ chối cho mỗi request; không ghi query/token OAuth."""
        if getattr(request.state, "access_denied", False):
            return
        request.state.access_denied = True
        if self._login_history_repo is None:
            return
        uid = str(user.get("discord_id") or "")
        username = str(user.get("username") or user.get("display_name") or "unknown")
        label = f"{uid} ({username})" if uid else username
        reasons = {
            "blacklisted": "403 Forbidden - Tài khoản trong Blacklist",
            "blacklist_unavailable": "403 Forbidden - Không xác nhận được Blacklist",
        }
        tz_name, _ = resolve_request_timezone(request.headers)
        await self._login_history_repo.record_attempt(
            username=label, status="failed",
            failure_reason=reasons.get(reason, "403 Forbidden - Không có quyền truy cập"),
            auth_method=str(user.get("auth_type") or "password"),
            ip_address=extract_client_ip(request),
            country_code=extract_cf_country(request.headers), client_timezone=tz_name,
            user_agent=request.headers.get("user-agent") or "", request_path=request.url.path,
        )

    def access_denied_response(self, request: Request, *, api: bool = False) -> Response:
        if api:
            return JSONResponse(
                {"ok": False, "code": "FORBIDDEN"}, status_code=403,
                headers={"X-Auth-Redirect": UNAUTHORIZED_LOGIN_URL},
            )
        return RedirectResponse(UNAUTHORIZED_LOGIN_URL, status_code=303, headers={"Cache-Control": "no-store"})

    def set_blacklist_repo(self, blacklist_repo: Any) -> None:
        self._blacklist_repo = blacklist_repo

    def set_config_repo(self, config_repo: Any) -> None:
        """Gắn `ConfigRepository` để đọc động `locked_sections` và `step_up_cooldown_sec`."""
        self._config_repo = config_repo

    def get_step_up_cooldown_seconds(self) -> int:
        """Đọc thời gian cooldown Step-up (15..300 giây, mặc định 60s) từ cấu hình động."""
        if self._config_repo is not None:
            cfg = getattr(self._config_repo, "current_config", None) or {}
            sec = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
            raw = sec.get("step_up_cooldown_sec", STEP_UP_IDLE_SECONDS)
            try:
                return max(15, min(300, int(raw)))
            except (TypeError, ValueError):
                pass
        return STEP_UP_IDLE_SECONDS

    def get_locked_sections(self) -> list[str]:
        """Trả về danh sách các mục đang bật khóa Step-up Auth."""
        default_locked = ["perms", "sessions", "temp"]
        if self._config_repo is not None:
            cfg = getattr(self._config_repo, "current_config", None) or {}
            sec = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
            raw_list = sec.get("locked_sections")
            if isinstance(raw_list, list):
                return [str(item).strip().lower() for item in raw_list if str(item).strip()]
        return default_locked

    def is_section_locked(self, section: str) -> bool:
        """Kiểm tra mục có đang bật khóa Step-up hay không (`dashboard_settings` luôn khóa cứng)."""
        key = str(section or "").strip().lower()
        if key in ("dashboard_settings", "dashboard-settings", "security"):
            return True
        if key == "temp-page":
            key = "temp"
        return key in self.get_locked_sections()

    @staticmethod
    def resolve_user_id(session_data: dict[str, Any]) -> str:
        """Tạo định danh duy nhất gắn với tài khoản đăng nhập hiện tại."""
        auth_type = str(session_data.get("auth_type") or "").strip()
        if auth_type == "discord":
            uid = str(session_data.get("discord_id") or "").strip()
            return f"discord:{uid}" if uid else ""
        if auth_type == "password":
            uname = str(session_data.get("username") or "").strip().lower()
            return f"password:{uname}" if uname else ""
        return ""

    @staticmethod
    def resolve_session_id(session_data: dict[str, Any]) -> str:
        """Step-up cần SID thực; phiên đăng nhập cũ không có SID vẫn giữ quyền đăng nhập cơ bản."""
        sid = session_data.get("session_id")
        return sid.strip() if isinstance(sid, str) else ""

    def begin_step_up(self, request: Request, *, method: str) -> str | None:
        # Đăng ký trước lần await đầu tiên của luồng xác thực lại. Chỉ cookie
        # phiên đã ký mới được giữ chỗ, và vẫn phải kiểm tra account ở route.
        session = self.signer.decode(request.cookies.get(SESSION_COOKIE_NAME), max_age=SESSION_MAX_AGE)
        if session is None or session.get("auth_type") != method:
            return None
        uid, sid = self.resolve_user_id(session), self.resolve_session_id(session)
        return self._step_up_store.begin(uid, sid, OAUTH_STATE_MAX_AGE)

    def is_step_up_pending(self, uid: str, sid: str, challenge: str) -> bool:
        return self._step_up_store.is_pending(uid, sid, challenge)

    def revoke_step_up(self, request: Request) -> None:
        """Thu hồi riêng Step-up; logout không yêu cầu tra cứu tài khoản."""
        uid = getattr(request.state, "auth_user_id", "")
        if uid:
            self._step_up_store.revoke(uid, getattr(request.state, "auth_session_id", ""))
            return
        session = self.signer.decode(request.cookies.get(SESSION_COOKIE_NAME), max_age=SESSION_MAX_AGE)
        if session is not None:
            self._step_up_store.revoke(self.resolve_user_id(session), self.resolve_session_id(session))

    @staticmethod
    def is_secure_request(request: Request) -> bool:
        """Xác định request đang chạy qua HTTPS (chỉ tin `X-Forwarded-Proto` từ reverse proxy tin cậy)."""
        public_url = (os.getenv("DASHBOARD_PUBLIC_URL") or "").strip().lower()
        if public_url.startswith("https://"):
            return True
        if (request.url.scheme or "").lower() == "https":
            return True
        peer_host = request.client.host if request.client else None
        if is_trusted_proxy_ip(peer_host):
            forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
            if forwarded_proto == "https":
                return True
            try:
                cf_visitor = json.loads(request.headers.get("cf-visitor") or "{}")
            except (TypeError, ValueError):
                cf_visitor = {}
            if isinstance(cf_visitor, dict) and str(cf_visitor.get("scheme") or "").lower() == "https":
                return True
        return False

    @classmethod
    def is_secure_cookie_request(cls, request: Request) -> bool:
        """Giữ Secure trên HTTPS/tunnel; cho phép cấu hình cục bộ qua SESSION_COOKIE_SECURE."""
        if cls.is_secure_request(request):
            return True
        setting = (os.getenv("SESSION_COOKIE_SECURE") or "auto").strip().lower()
        if setting in {"1", "true", "yes", "on"}:
            return True
        # Explicit `false` is only meaningful on loopback HTTP; it cannot downgrade
        # a request that was identified as HTTPS above.
        if setting in {"0", "false", "no", "off"}:
            peer_host = request.client.host if request.client else ""
            host = (request.headers.get("host") or "").split(":", 1)[0].strip("[]").lower()
            if is_trusted_proxy_ip(peer_host) or host in {"127.0.0.1", "localhost", "::1"}:
                return False
        return False

    def issue_csrf_token(self, request: Request, response: Response) -> str:
        """Ký token CSRF theo cookie phiên hiện tại, hoặc theo cookie trình duyệt trước khi đăng nhập."""
        raw_session = request.cookies.get(SESSION_COOKIE_NAME)
        session = self.signer.decode(raw_session, max_age=SESSION_MAX_AGE)
        if session is not None and raw_session:
            payload = {
                "kind": "session",
                "sid": self.resolve_session_id(session),
                "binding": hashlib.sha256(raw_session.encode("utf-8")).hexdigest(),
            }
        else:
            browser_payload = self.csrf_signer.decode(
                request.cookies.get(CSRF_COOKIE_NAME), max_age=CSRF_TOKEN_MAX_AGE,
            )
            nonce = str(browser_payload.get("nonce") or "") if browser_payload else ""
            if not nonce:
                nonce = secrets.token_urlsafe(32)
                response.set_cookie(
                    key=CSRF_COOKIE_NAME,
                    value=self.csrf_signer.encode({"nonce": nonce}),
                    max_age=CSRF_TOKEN_MAX_AGE,
                    path="/",
                    httponly=True,
                    samesite="lax",
                    secure=self.is_secure_cookie_request(request),
                )
            payload = {"kind": "anonymous", "binding": nonce}
        return self.csrf_signer.encode(payload)

    def is_csrf_token_valid(self, request: Request) -> bool:
        """Validate the custom header and bind it to this browser's active session."""
        token = self.csrf_signer.decode(
            request.headers.get("x-csrf-token"), max_age=CSRF_TOKEN_MAX_AGE,
        )
        if token is None:
            return False

        raw_session = request.cookies.get(SESSION_COOKIE_NAME)
        session = self.signer.decode(raw_session, max_age=SESSION_MAX_AGE)
        if session is not None and raw_session:
            expected_binding = hashlib.sha256(raw_session.encode("utf-8")).hexdigest()
            return (
                token.get("kind") == "session"
                and token.get("sid", "") == self.resolve_session_id(session)
                and hmac.compare_digest(str(token.get("binding") or ""), expected_binding)
            )

        browser_payload = self.csrf_signer.decode(
            request.cookies.get(CSRF_COOKIE_NAME), max_age=CSRF_TOKEN_MAX_AGE,
        )
        nonce = str(browser_payload.get("nonce") or "") if browser_payload else ""
        return (
            token.get("kind") == "anonymous"
            and bool(nonce)
            and hmac.compare_digest(str(token.get("binding") or ""), nonce)
        )

    @staticmethod
    def public_user_payload(session_data: dict[str, Any]) -> dict[str, Any]:
        """Lọc dữ liệu phiên trước khi trả về `/api/me` hoặc `/auth/login`, đảm bảo không lộ trường nội bộ/hash."""
        allowed_keys = (
            "auth_type",
            "username",
            "display_name",
            "discord_id",
            "avatar_url",
            "role",
            "is_admin",
            "login_at",
        )
        out = {k: session_data[k] for k in allowed_keys if k in session_data}
        if "avatar_url" in out:
            out["avatar_url"] = sanitize_https_url(str(out.get("avatar_url") or ""))
        return out

    @staticmethod
    def actor_label(user: dict[str, Any]) -> tuple[str, str]:
        """Tạo nhãn người thao tác và loại xác thực phục vụ Audit Log."""
        if user.get("auth_type") == "discord":
            display = user.get("display_name") or user.get("username")
            return f"{display} (discord:{user.get('discord_id')})", "discord"
        return str(user.get("username") or "dashboard"), "password"

    @staticmethod
    def actor_meta(user: dict[str, Any]) -> dict[str, str]:
        """Trích xuất siêu dữ liệu hiển thị (avatar, tên hiển thị, Discord ID) của người thao tác."""
        if user.get("auth_type") == "discord":
            return {
                "actor_display_name": str(user.get("display_name") or user.get("username") or "Discord User"),
                "actor_discord_id": str(user.get("discord_id") or ""),
                "actor_avatar_url": sanitize_https_url(str(user.get("avatar_url") or "")),
            }
        return {
            "actor_display_name": str(user.get("display_name") or user.get("username") or "dashboard"),
            "actor_discord_id": "",
            "actor_avatar_url": "",
        }

    def set_session_cookie(self, response: Response, request: Request, session_data: dict[str, Any]) -> None:
        """Gắn cookie phiên đã ký bảo mật (HttpOnly, SameSite=Lax, Secure khi HTTPS) vào HTTP response."""
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=self.signer.encode({**session_data, "_session_epoch": self._session_epoch}),
            max_age=SESSION_MAX_AGE,
            path="/",
            httponly=True,
            samesite="lax",
            secure=self.is_secure_cookie_request(request),
        )
        response.delete_cookie(
            key=CSRF_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=self.is_secure_cookie_request(request),
        )

    def clear_session_cookie(self, response: Response, request: Optional[Request] = None) -> None:
        """Xóa cookie phiên đăng nhập khỏi trình duyệt với đúng thuộc tính path/samesite/httponly."""
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=self.is_secure_cookie_request(request) if request is not None else False,
        )

    def complete_step_up(
        self,
        response: Response,
        request: Request,
        *,
        user_id: str,
        session_id: str,
        challenge: str,
        method: str,
        now: int | None = None,
    ) -> bool:
        cooldown = self.get_step_up_cooldown_seconds()
        grant = self._step_up_store.complete(user_id, session_id, challenge, cooldown)
        if grant is None:
            return False
        self._set_step_up_cookie(response, request, user_id, session_id, grant, method, cooldown, now=now)
        return True

    def _set_step_up_cookie(
        self,
        response: Response,
        request: Request,
        user_id: str,
        session_id: str,
        grant: str,
        method: str,
        cooldown: int,
        *,
        now: Optional[int] = None,
    ) -> None:
        ts = int(time.time()) if now is None else int(now)
        payload = {
            "uid": user_id,
            "sid": session_id,
            "grant": grant,
            "last_active_at": ts,
            "method": method,
        }
        response.set_cookie(
            key=STEP_UP_COOKIE_NAME,
            value=self.stepup_signer.encode(payload),
            max_age=cooldown,
            path="/",
            httponly=True,
            samesite="lax",
            secure=self.is_secure_cookie_request(request),
        )
        response.headers["X-Step-Up-Expires-In"] = str(cooldown)

    def clear_step_up_cookie(self, response: Response, request: Optional[Request] = None) -> None:
        """Xóa ngay cookie Step-up Auth khỏi trình duyệt."""
        response.delete_cookie(
            key=STEP_UP_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=self.is_secure_cookie_request(request) if request is not None else False,
        )

    def inspect_step_up(
        self,
        request: Request,
        *,
        user_id: str,
        session_id: str,
    ) -> tuple[bool, int, Optional[dict[str, Any]]]:
        """Kiểm tra cookie đã ký, UID/SID, idle và grant hiện hành; không gia hạn."""
        if not user_id or not session_id:
            return False, 0, None
        raw_cookie = request.cookies.get(STEP_UP_COOKIE_NAME)
        if not raw_cookie:
            return False, 0, None
        payload = self.stepup_signer.decode(raw_cookie, max_age=SESSION_MAX_AGE)
        if not isinstance(payload, dict):
            return False, 0, None
        if payload.get("uid") != user_id or payload.get("sid") != session_id:
            return False, 0, None
        grant = payload.get("grant")
        if not isinstance(grant, str) or not grant:
            return False, 0, None
        server_remaining = self._step_up_store.remaining(user_id, session_id, grant)
        if server_remaining is None:
            return False, 0, None
        raw_ts = payload.get("last_active_at")
        if not isinstance(raw_ts, (int, float)) or not math.isfinite(raw_ts):
            return False, 0, None
        cooldown = float(self.get_step_up_cooldown_seconds())
        now = time.time()
        elapsed = now - float(raw_ts)
        if elapsed < -5.0 or elapsed >= cooldown:
            return False, 0, None
        remaining = int(min(server_remaining, cooldown - max(0.0, elapsed)))
        return True, remaining, payload

    async def get_current_user(self, request: Request) -> Optional[dict[str, Any]]:
        """Giải mã phiên hiện tại và xác thực lại trạng thái tài khoản/quyền trực tiếp (thu hồi tức thì khi xóa hoặc đổi mật khẩu)."""
        session_data = self.signer.decode(request.cookies.get(SESSION_COOKIE_NAME), max_age=SESSION_MAX_AGE)
        if not session_data:
            return None
        self._prune_revoked_sessions()
        raw = request.cookies.get(SESSION_COOKIE_NAME) or ""
        if (session_data.get("_session_epoch", "") != self._session_epoch
                or hashlib.sha256(raw.encode()).hexdigest() in self._revoked_sessions):
            return None

        auth_type = session_data.get("auth_type")
        if auth_type == "discord":
            uid = str(session_data.get("discord_id") or "").strip()
            if not uid.isascii() or not uid.isdigit():
                return None
            denial = self._blacklist_repo.access_denial_fast(uid) if self._blacklist_repo is not None else None
            if denial is not None:
                await self.record_access_denial(request, session_data, denial)
                return None
            allowed, is_admin = await self._permissions.can_access_dashboard(uid)
            denial = self._blacklist_repo.access_denial_fast(uid) if self._blacklist_repo is not None else None
            if not allowed or denial is not None:
                await self.record_access_denial(request, session_data, denial or "not_authorized")
                return None
            session_data["is_admin"] = is_admin
            session_data["role"] = "admin" if is_admin else "operator"
            request.state.auth_user_id = self.resolve_user_id(session_data)
            request.state.auth_session_id = self.resolve_session_id(session_data)
            return self.public_user_payload(session_data)

        if auth_type == "password":
            uname = str(session_data.get("username") or "").strip().lower()
            if not uname:
                return None
            if self._users is not None:
                user_doc = await self._users.find_by_username(uname)
                if not user_doc:
                    return None
                expected_ver = str(user_doc.get("session_version") or "")
                cookie_ver = str(session_data.get("session_version") or "")
                if expected_ver and (not cookie_ver or not hmac.compare_digest(cookie_ver, expected_ver)):
                    return None
                role = str(user_doc.get("role") or "operator")
                session_data["role"] = role
                session_data["is_admin"] = role == "admin"
            request.state.auth_user_id = self.resolve_user_id(session_data)
            request.state.auth_session_id = self.resolve_session_id(session_data)
            return self.public_user_payload(session_data)

        return None

    async def require_user(self, request: Request) -> dict[str, Any]:
        """Dependency bắt buộc người dùng đã đăng nhập hợp lệ (401 nếu chưa đăng nhập)."""
        user = await self.get_current_user(request)
        if not user:
            if getattr(request.state, "access_denied", False):
                raise AccessDeniedError()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Chưa đăng nhập hoặc phiên đã hết hạn.",
            )
        return user

    def make_require_admin(self):
        """Tạo dependency bắt buộc quyền Admin (403 nếu tài khoản chỉ có quyền Operator)."""
        async def _require_admin(request: Request, user: dict[str, Any] = Depends(self.require_user)) -> dict[str, Any]:
            if not user.get("is_admin"):
                await self.record_access_denial(request, user, "not_authorized")
                raise AccessDeniedError()
            return user

        return _require_admin

    @property
    def require_admin(self):
        """Thuộc tính trả về dependency kiểm tra quyền Admin dùng trong `Depends(...)`."""
        if not hasattr(self, "_require_admin_dep"):
            self._require_admin_dep = self.make_require_admin()
        return self._require_admin_dep

    def _require_valid_step_up(self, request: Request, response: Response, *, renew: bool) -> None:
        user_id = str(getattr(request.state, "auth_user_id", "") or "")
        session_id = str(getattr(request.state, "auth_session_id", "") or "")
        valid, _remaining, payload = self.inspect_step_up(request, user_id=user_id, session_id=session_id)
        if not valid or payload is None:
            raise StepUpRequiredError()
        if renew:
            grant = payload["grant"]
            cooldown = self.get_step_up_cooldown_seconds()
            if not self._step_up_store.renew(user_id, session_id, grant, cooldown):
                raise StepUpRequiredError()
            self._set_step_up_cookie(
                response, request, user_id, session_id, grant, str(payload.get("method") or "password"), cooldown,
            )

    def make_require_step_up_auth(self):
        """Tạo dependency bắt buộc Step-up Auth và gia hạn trên hoạt động nhạy cảm."""
        async def _require_step_up_auth(
            request: Request,
            response: Response,
            user: dict[str, Any] = Depends(self.require_user),
        ) -> dict[str, Any]:
            self._require_valid_step_up(request, response, renew=True)
            return user

        return _require_step_up_auth

    @property
    def require_step_up_auth(self):
        """Thuộc tính trả về dependency bắt buộc Step-up Auth cho mọi thao tác đọc/ghi nhạy cảm."""
        if not hasattr(self, "_require_step_up_dep"):
            self._require_step_up_dep = self.make_require_step_up_auth()
        return self._require_step_up_dep

    def make_require_admin_step_up(self):
        """Tạo dependency kết hợp quyền Admin + Step-up Auth cho mọi thao tác ghi/xóa mục Phân quyền & Admin."""
        async def _require_admin_step_up(
            user: dict[str, Any] = Depends(self.require_admin),
            _step_up: dict[str, Any] = Depends(self.require_step_up_auth),
        ) -> dict[str, Any]:
            return user

        return _require_admin_step_up

    @property
    def require_admin_step_up(self):
        """Thuộc tính trả về dependency bắt buộc Admin + Step-up Auth."""
        if not hasattr(self, "_require_admin_step_up_dep"):
            self._require_admin_step_up_dep = self.make_require_admin_step_up()
        return self._require_admin_step_up_dep

    def require_section_unlocked(self, section: str, *, renew: bool = True):
        """Giữ quyền theo `locked_sections`; các route polling chỉ xác minh với renew=False."""
        async def _dep(
            request: Request,
            response: Response,
            user: dict[str, Any] = Depends(self.require_user),
        ) -> dict[str, Any]:
            if self.is_section_locked(section):
                self._require_valid_step_up(request, response, renew=renew)
            return user

        return _dep

    def require_admin_section_unlocked(self, section: str):
        """Dependency bắt buộc Admin + kiểm tra Step-up động theo `locked_sections`."""
        section_dep = self.require_section_unlocked(section)

        async def _dep(
            admin: dict[str, Any] = Depends(self.require_admin),
            _unlocked: dict[str, Any] = Depends(section_dep),
        ) -> dict[str, Any]:
            return admin

        return _dep

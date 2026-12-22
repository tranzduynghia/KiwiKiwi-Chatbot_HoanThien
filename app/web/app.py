"""Factory khởi tạo ứng dụng FastAPI, gắn tài nguyên tĩnh và lắp ghép router các tính năng."""
from __future__ import annotations

from contextlib import asynccontextmanager
import ipaddress
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.bot.presence import apply_bot_presence, stop_presence_rotation
from app.core.security import (
    ConfigSecretError,
    apply_no_store_noindex_headers,
    has_valid_tunnel_secret_header,
    is_loopback_ip,
    is_prefetch_request,
    is_temp_draft_path,
    is_trusted_proxy_ip,
)
from app.features.audit.router import create_audit_router
from app.features.auth.dependencies import AccessDeniedError, STEP_UP_DETAIL, StepUpRequiredError
from app.features.auth.router import create_auth_router
from app.features.config.router import create_config_router
from app.features.weather.dashboard_router import create_weather_advisory_router
from app.features.legal.router import create_legal_router
from app.features.models.router import create_models_router
from app.features.monitoring.router import create_monitoring_router
from app.features.permissions.router import create_permissions_router
from app.features.sessions.router import create_sessions_router
from app.web.pages import ASSET_VERSION, create_pages_router
from app.web.static_assets import create_sanitized_static_router

log = logging.getLogger("gemini-bot.web")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = PROJECT_ROOT / "templates"  # Source fixtures retained; runtime routes serve static SPA shells.
STATIC_DIR = PROJECT_ROOT / "static"

MAX_REQUEST_BODY_BYTES = 256 * 1024  # 256 KB chống tấn công tràn RAM trên container 488MB
CF_RAY_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")

DASHBOARD_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' https://cdn.discordapp.com https://media.discordapp.net data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def _has_valid_cloudflare_headers(request: Request) -> bool:
    """Xác thực đồng thời header cạnh Cloudflare (`Cf-Ray` AND `CF-Connecting-IP`) và tùy chọn header bí mật nội bộ."""
    cf_ray = (request.headers.get("cf-ray") or "").strip()
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()

    ray_valid = bool(cf_ray and CF_RAY_RE.fullmatch(cf_ray))
    ip_valid = False
    if cf_ip:
        try:
            ipaddress.ip_address(cf_ip)
            ip_valid = True
        except ValueError:
            ip_valid = False

    if not (ray_valid and ip_valid):
        return False

    # Tùy chọn tăng cường: kiểm tra thêm header bí mật do Cloudflare Transform Rule / Origin Rule chèn
    secret_header_name = (os.getenv("CLOUDFLARE_TUNNEL_SECRET_HEADER") or "").strip()
    secret_header_value = (os.getenv("CLOUDFLARE_TUNNEL_SECRET_VALUE") or "").strip()
    if secret_header_name and secret_header_value:
        return has_valid_tunnel_secret_header(request.headers)

    return True


def _allowed_csrf_hosts(request: Request) -> set[str]:
    """Tập hợp các host hợp lệ cho kiểm tra CSRF (Host, X-Forwarded-Host từ proxy tin cậy, và DASHBOARD_PUBLIC_URL)."""
    hosts: set[str] = set()
    req_host = (request.headers.get("host") or request.url.netloc or "").strip().lower()
    if req_host:
        hosts.add(req_host)
    peer_host = request.client.host if request.client else None
    if is_trusted_proxy_ip(peer_host):
        forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip().lower()
        if forwarded_host:
            hosts.add(forwarded_host)
    public_url = (os.getenv("DASHBOARD_PUBLIC_URL") or "").strip()
    if public_url:
        parsed_pub = urlparse(public_url)
        pub_host = (parsed_pub.netloc or "").strip().lower()
        if pub_host:
            hosts.add(pub_host)
    return hosts


def _is_csrf_valid(request: Request) -> bool:
    """Kiểm tra CSRF tập trung cho mọi phương thức thay đổi trạng thái (chặn Origin: null, cross-site và lệch Host)."""
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        return False

    allowed_hosts = _allowed_csrf_hosts(request)
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            return False
        parsed_origin = urlparse(origin)
        origin_host = (parsed_origin.netloc or "").strip().lower()
        if not origin_host or not allowed_hosts or origin_host not in allowed_hosts:
            return False
        return True

    referer = (request.headers.get("referer") or "").strip()
    if referer:
        parsed_referer = urlparse(referer)
        referer_host = (parsed_referer.netloc or "").strip().lower()
        if not referer_host or not allowed_hosts or referer_host not in allowed_hosts:
            return False

    return True


def create_dashboard_app(container: Any, get_bot: Callable[[], Any]) -> FastAPI:
    """Lắp ghép FastAPI app từ container phụ thuộc và gắn toàn bộ router của từng tính năng."""

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        yield
        stop_presence_rotation(get_bot())
        if getattr(container, "cloudflare_tunnel", None) is not None:
            await container.cloudflare_tunnel.stop()
        if getattr(container, "warp_proxy", None) is not None:
            await container.warp_proxy.shutdown()

    app = FastAPI(
        title="KiwiKiwi Bot Dashboard",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    if getattr(container, "config_repo", None) is not None and hasattr(container.auth_deps, "set_config_repo"):
        container.auth_deps.set_config_repo(container.config_repo)
    init_cfg = getattr(getattr(container, "config_repo", None), "current_config", None) or {}
    init_tunnel = init_cfg.get("tunnel") if isinstance(init_cfg.get("tunnel"), dict) else {}
    init_tunnel_only = (
        bool(init_cfg.get("tunnel_only_inbound", False))
        if "tunnel_only_inbound" in init_cfg
        else bool(init_tunnel.get("tunnel_only_inbound", False))
    )
    if init_tunnel_only and not (
        (os.getenv("CLOUDFLARE_TUNNEL_SECRET_HEADER") or "").strip()
        and (os.getenv("CLOUDFLARE_TUNNEL_SECRET_VALUE") or "").strip()
    ):
        log.warning(
            "tunnel_only_inbound đang bật nhưng chưa cấu hình CLOUDFLARE_TUNNEL_SECRET_HEADER/VALUE — "
            "khuyến nghị cấu hình header bí mật khi chạy sau reverse proxy."
        )

    def _error_code_for_status(status_code: int) -> str:
        mapping = {
            400: "INVALID_INPUT",
            401: "UNAUTHORIZED",
            403: "FORBIDDEN",
            404: "NOT_FOUND",
            413: "PAYLOAD_TOO_LARGE",
            422: "INVALID_INPUT",
            429: "RATE_LIMITED",
        }
        return mapping.get(int(status_code), "SERVER_ERROR" if int(status_code) >= 500 else "REQUEST_ERROR")

    @app.exception_handler(AccessDeniedError)
    async def access_denied_exception_handler(request: Request, _exc: AccessDeniedError):
        return container.auth_deps.access_denied_response(
            request, api=request.url.path.startswith(("/api/", "/auth/")),
        )

    @app.exception_handler(StepUpRequiredError)
    async def step_up_required_exception_handler(request: Request, _exc: StepUpRequiredError):
        """Trả HTTP 403 chuẩn tối giản (`{"ok": false, "code": "LOCKED", "locked": true}`) và xóa cookie kiwikiwi_stepup."""
        resp = JSONResponse({"ok": False, "code": "LOCKED", "locked": True}, status_code=403)
        container.auth_deps.clear_step_up_cookie(resp, request)
        return resp

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, _exc: RequestValidationError):
        """Chuẩn hóa lỗi 422 của Pydantic/FastAPI thành `{"ok": false, "code": "INVALID_INPUT"}` (chống lộ schema nội bộ)."""
        if request.url.path.startswith("/api/") or request.url.path.startswith("/auth/"):
            return JSONResponse({"ok": False, "code": "INVALID_INPUT"}, status_code=422)
        return PlainTextResponse("Yêu cầu không hợp lệ.", status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        """Chuẩn hóa mọi lỗi HTTP trên `/api/*` & `/auth/*` về khuôn tối giản `{"ok": false, "code": "..."}`."""
        status_code = int(getattr(exc, "status_code", 500) or 500)
        if request.url.path.startswith("/api/") or request.url.path.startswith("/auth/"):
            code = _error_code_for_status(status_code)
            payload: dict[str, Any] = {"ok": False, "code": code}
            return JSONResponse(payload, status_code=status_code)
        return PlainTextResponse("Không thể xử lý yêu cầu.", status_code=status_code)

    @app.exception_handler(ConfigSecretError)
    async def config_secret_exception_handler(request: Request, _exc: ConfigSecretError):
        """Không trả dữ liệu cấu hình hoặc chi tiết khóa khi crypto từ chối lưu."""
        if request.url.path.startswith("/api/"):
            return JSONResponse({"ok": False, "code": "SERVER_ERROR"}, status_code=503)
        return PlainTextResponse("Tạm thời không thể xử lý yêu cầu.", status_code=503)

    @app.exception_handler(Exception)
    async def safe_unhandled_exception_handler(request: Request, exc: Exception):
        """Ngăn rò rỉ traceback hoặc thông tin nhạy cảm khi phát sinh lỗi 500 không mong muốn."""
        log.exception("Lỗi nội bộ chưa được bắt trên %s %s", request.method, request.url.path)
        if request.url.path.startswith("/api/") or request.url.path.startswith("/auth/"):
            return JSONResponse({"ok": False, "code": "SERVER_ERROR"}, status_code=500)
        return PlainTextResponse("Đã xảy ra lỗi nội bộ máy chủ.", status_code=500)

    async def _security_and_tunnel_response(request: Request, call_next):
        """Thực thi biên tin cậy Cloudflare Tunnel, tùy chọn proxy_headers động, giới hạn payload và HTTP Security Headers."""
        current_config = container.config_repo.current_config
        tunnel_cfg = current_config.get("tunnel") if isinstance(current_config.get("tunnel"), dict) else {}
        raw_peer_host = request.client.host if request.client else None
        peer_trusted = is_trusted_proxy_ip(raw_peer_host)

        # 0) Chặn ngay lập tức mọi request prefetch/prerender tới trang nháp `/temp` và API `/temp`
        if is_temp_draft_path(request.url.path) and is_prefetch_request(request.headers):
            if request.url.path.startswith("/api/"):
                return JSONResponse({"ok": False, "code": "LOCKED", "locked": True}, status_code=403)
            return PlainTextResponse("Prefetch/prerender bị chặn đối với trang nháp /temp.", status_code=403)

        # 1) Kiểm tra biên tin cậy Cloudflare Tunnel (`tunnel_only_inbound`), luôn giữ mở `/health`
        if request.url.path != "/health":
            tunnel_only_inbound = (
                bool(current_config.get("tunnel_only_inbound", False))
                if "tunnel_only_inbound" in current_config
                else bool(tunnel_cfg.get("tunnel_only_inbound", False))
            )
            if tunnel_only_inbound:
                has_valid_cf = _has_valid_cloudflare_headers(request)
                if not (peer_trusted and has_valid_cf):
                    detail = "Truy cập trực tiếp bị chặn: chỉ cho phép truy cập thông qua Cloudflare Tunnel."
                    if request.url.path.startswith("/api/"):
                        return JSONResponse({"detail": detail}, status_code=403)
                    return PlainTextResponse(detail, status_code=403)

        # Logout phải kiểm tra host proxy bằng peer gốc, không phải IP người dùng
        # được chép vào scope bên dưới. Không miễn CSRF cho POST /auth/logout.
        logout_csrf_valid = (
            _is_csrf_valid(request) and container.auth_deps.is_csrf_token_valid(request)
            if request.method == "POST" and request.url.path == "/auth/logout"
            else None
        )

        # 1b) Áp dụng động `proxy_headers` (chỉ tin CF-Connecting-IP từ loopback hoặc khớp tunnel secret header)
        proxy_headers_enabled = (
            bool(current_config.get("proxy_headers", False))
            if "proxy_headers" in current_config
            else bool(tunnel_cfg.get("proxy_headers", False))
        )
        if proxy_headers_enabled and peer_trusted:
            forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
            if forwarded_proto in ("http", "https"):
                request.scope["scheme"] = forwarded_proto
                if hasattr(request, "_url"):
                    delattr(request, "_url")
            trust_cf_ip = is_loopback_ip(raw_peer_host) or has_valid_tunnel_secret_header(request.headers)
            forwarded_ip = (
                ((request.headers.get("cf-connecting-ip") or "").strip() if trust_cf_ip else "")
                or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
            )
            if forwarded_ip:
                try:
                    ipaddress.ip_address(forwarded_ip)
                    request.scope["client"] = (forwarded_ip, 0)
                except ValueError:
                    pass

        # 1c) Kiểm tra CSRF tập trung cho toàn bộ phương thức thay đổi trạng thái (kể cả /auth/logout)
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            csrf_valid = (
                logout_csrf_valid
                if logout_csrf_valid is not None
                else _is_csrf_valid(request) and container.auth_deps.is_csrf_token_valid(request)
            )
            if not csrf_valid:
                if request.url.path.startswith("/api/") or request.url.path.startswith("/auth/"):
                    return JSONResponse({"ok": False, "code": "FORBIDDEN"}, status_code=403)
                return PlainTextResponse("Origin không hợp lệ (bảo vệ CSRF).", status_code=403)

        # 2) Giới hạn kích thước thân request (chống DoS OOM trên container 488MB)
        if request.method in ("POST", "PUT", "PATCH"):
            content_length = request.headers.get("content-length")
            if content_length:
                try:
                    if int(content_length) > MAX_REQUEST_BODY_BYTES:
                        return JSONResponse(
                            {"detail": "Kích thước dữ liệu vượt quá giới hạn cho phép (256 KB)."},
                            status_code=413,
                        )
                except ValueError:
                    return JSONResponse({"detail": "Header Content-Length không hợp lệ."}, status_code=400)
            chunks = []
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_REQUEST_BODY_BYTES:
                    return JSONResponse(
                        {"ok": False, "code": "PAYLOAD_TOO_LARGE"}, status_code=413
                    )
                chunks.append(chunk)
            request._body = b"".join(chunks)

        response = await call_next(request)

        # 3) Gắn các tiêu đề bảo mật HTTP chuẩn
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        # Form POST đăng xuất từ HTML cần giữ nguồn cùng origin để vượt CSRF.
        # no-referrer có thể khiến trình duyệt gửi Origin: null khi submit form.
        # same-origin vẫn không tiết lộ Referer cho website bên ngoài.
        is_html = response.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "text/html"
        response.headers.setdefault("Referrer-Policy", "same-origin" if is_html else "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault("Content-Security-Policy", DASHBOARD_CSP)
        if container.auth_deps.is_secure_request(request):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

        if request.url.path.startswith(("/api/", "/auth/")):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
        elif request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        return response

    @app.middleware("http")
    async def security_and_tunnel_middleware(request: Request, call_next):
        response = await _security_and_tunnel_response(request, call_next)
        if is_temp_draft_path(request.url.path):
            return apply_no_store_noindex_headers(response)
        return response

    if STATIC_DIR.exists():
        app.include_router(create_sanitized_static_router(STATIC_DIR, asset_version=ASSET_VERSION))

    app.include_router(
        create_pages_router(
            auth_deps=container.auth_deps,
            oauth_service=container.oauth_service,
            sync_coordinator=container.sync_coordinator,
            get_bot=get_bot,
            usage_stats=container.usage_stats,
            tunnel_origin_url=container.cloudflare_tunnel.origin_url,
            get_tunnel_running=lambda: bool(container.cloudflare_tunnel.is_running),
            get_bot_status=lambda: (
                container.maintenance_gate.bot_status
                if getattr(container, "maintenance_gate", None) is not None
                else str(container.config_repo.presence_cfg().get("status", "online"))
            ),
            legal_service=getattr(container, "legal_service", None),
            blacklist_repo=getattr(container, "blacklist_repo", None),
        )
    )
    app.include_router(
        create_monitoring_router(
            monitoring_service=container.monitoring_service,
            get_bot=get_bot,
            auth_deps=container.auth_deps,
            memory_watchdog=container.memory_watchdog,
            lifecycle_controller=getattr(container, "lifecycle_controller", None),
        )
    )
    app.include_router(
        create_auth_router(
            auth_service=container.auth_service,
            oauth_service=container.oauth_service,
            permission_service=container.permission_service,
            sync_coordinator=container.sync_coordinator,
            auth_deps=container.auth_deps,
            login_history_repo=getattr(container, "login_history_repo", None),
            blacklist_repo=getattr(container, "blacklist_repo", None),
        )
    )
    if getattr(container, "legal_service", None) is not None:
        app.include_router(
            create_legal_router(
                legal_service=container.legal_service,
                auth_deps=container.auth_deps,
            )
        )
    has_warp = getattr(container, "warp_proxy", None) is not None
    app.include_router(
        create_config_router(
            config_service=container.config_service,
            sync_coordinator=container.sync_coordinator,
            get_models_snapshot=container.model_registry.build_snapshot,
            auth_deps=container.auth_deps,
            maintenance_gate=getattr(container, "maintenance_gate", None),
            weather_config_repo=getattr(container, "weather_config_repo", None),
            weather_service=getattr(container, "weather_service", None),
            apply_presence_fn=lambda presence_cfg: apply_bot_presence(
                get_bot(),
                presence_cfg,
                rotate_interval=float(
                    ((container.config_repo.current_config.get("security") or {}).get("presence_interval_sec", 20))
                ),
            ),
            apply_tunnel_fn=container.cloudflare_tunnel.apply_config,
            schedule_tunnel_fn=container.cloudflare_tunnel.schedule_apply_config,
            apply_warp_fn=(
                (lambda enabled, port=None: container.warp_proxy.set_enabled(enabled, force_probe=True, bootstrap=True, port=port))
                if has_warp
                else None
            ),
            start_warp_fn=(
                (lambda port=None: container.warp_proxy.start_and_connect(port=port, force_reconnect=False))
                if has_warp
                else None
            ),
            update_warp_fn=(
                (lambda port=None: container.warp_proxy.start_and_connect(port=port, force_reconnect=True))
                if has_warp
                else None
            ),
            stop_warp_fn=(
                container.warp_proxy.stop_and_disconnect
                if has_warp
                else None
            ),
            trace_warp_fn=(
                container.warp_proxy.verify_warp_trace
                if has_warp
                else None
            ),
            get_tunnel_status_fn=container.cloudflare_tunnel.status_snapshot,
        )
    )
    weather_advisory_rule_repo = getattr(container, "weather_advisory_rule_repo", None)
    if weather_advisory_rule_repo is not None:
        app.include_router(
            create_weather_advisory_router(
                repository=weather_advisory_rule_repo,
                audit_service=getattr(container, "audit_service", None),
                auth_deps=container.auth_deps,
            )
        )
    app.include_router(
        create_models_router(
            model_registry=container.model_registry,
            model_cooldowns=container.model_cooldowns,
            config_service=container.config_service,
            sync_coordinator=container.sync_coordinator,
            auth_deps=container.auth_deps,
        )
    )
    app.include_router(
        create_permissions_router(
            permission_service=container.permission_service,
            sync_coordinator=container.sync_coordinator,
            auth_deps=container.auth_deps,
            blacklist_service=getattr(container, "blacklist_service", None),
        )
    )
    app.include_router(
        create_sessions_router(
            session_repo=container.session_repo,
            get_bot=get_bot,
            auth_deps=container.auth_deps,
            user_lookup=container.user_lookup,
        )
    )
    app.include_router(
        create_audit_router(
            audit_service=container.audit_service,
            auth_deps=container.auth_deps,
            get_bot=get_bot,
            user_lookup=container.user_lookup,
        )
    )
    return app

"""
Composition Root của ứng dụng: khởi tạo toàn bộ kho dữ liệu, dịch vụ tính năng,
kết nối phụ thuộc theo hướng tiêm phụ thuộc (Dependency Injection) và chạy bot.
"""
from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx
import psutil
from google import genai
from google.genai import types

from app.bot.client import AskBot
from app.bot.lifecycle import LifecycleController
from app.bot.maintenance_gate import MaintenanceGate
from app.bot.tos_gate import TosConsentGate
from app.core.cloudflare_tunnel import CloudflareTunnelService
from app.core.concurrency import DynamicSemaphore, UserLockManager
from app.core.database import MongoDatabaseManager
from app.core.logging import configure_logging
from app.core.gemini_routing import GeminiRoutingService
from app.core.memory_watchdog import DEFAULT_RESERVE_BYTES, MemoryWatchdog
from app.core.security import SessionTokenSigner
from app.core.settings import AppSettings
from app.core.sync import WriteBehindSyncCoordinator
from app.core.warp_proxy import WarpProxyService
from app.features.audit.repository import AuditRepository
from app.features.audit.service import AuditService
from app.features.auth.dependencies import AuthDependencies
from app.features.auth.login_history import AdminLoginHistoryRepository
from app.features.auth.oauth import DiscordOAuthService
from app.features.auth.repository import UserRepository
from app.features.auth.service import AuthService
from app.features.chat.cooldown import UserCooldownTracker
from app.features.chat.gemini_service import GeminiChatService
from app.features.config.atlas_watcher import AtlasConfigWatcher
from app.features.config.repository import ConfigRepository
from app.features.config.service import ConfigService
from app.features.legal.repository import LegalDocumentRepository, TosAcceptanceRepository
from app.features.legal.service import LegalService
from app.features.models.cooldown import ModelCooldownTracker
from app.features.models.registry import ModelRegistry
from app.features.monitoring.service import MonitoringService
from app.features.monitoring.stats import UsageStats
from app.features.permissions.blacklist import BlacklistRepository, BlacklistService
from app.features.permissions.repository import PermissionRepository
from app.features.permissions.service import PermissionService
from app.features.sessions.discord_lookup import DiscordUserLookupService
from app.features.sessions.repository import SessionRepository
from app.features.weather.repository import WeatherConfigRepository
from app.features.weather.gemini_advisor import GeminiWeatherAdvisor
from app.features.weather.rules_repository import WeatherAdvisoryRuleRepository
from app.features.weather.service import WeatherService
from app.features.world_time.geography import Geography
from app.features.world_time.service import TimeService


class _GeminiAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """Apply phase-specific limits even when google-genai supplies one request timeout."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.extensions["timeout"] = {
            "connect": 4.0,
            "read": 20.0,
            "write": 10.0,
            "pool": 3.0,
        }
        return await super().handle_async_request(request)


@dataclass
class AppContainer:
    """Tập hợp toàn bộ đối tượng runtime được khởi tạo và chia sẻ giữa Discord Bot và Web Dashboard."""

    settings: AppSettings
    db_manager: MongoDatabaseManager
    sync_coordinator: WriteBehindSyncCoordinator
    user_locks: UserLockManager
    gemini_semaphore: DynamicSemaphore
    gemini_client: Any
    gemini_router: GeminiRoutingService
    weather_advisor: GeminiWeatherAdvisor
    weather_http_client: httpx.AsyncClient
    weather_service: WeatherService
    weather_config_repo: WeatherConfigRepository
    weather_advisory_rule_repo: WeatherAdvisoryRuleRepository

    audit_repo: AuditRepository
    audit_service: AuditService
    config_repo: ConfigRepository
    config_service: ConfigService
    atlas_config_watcher: AtlasConfigWatcher
    maintenance_gate: MaintenanceGate
    lifecycle_controller: LifecycleController
    legal_doc_repo: LegalDocumentRepository
    tos_acceptance_repo: TosAcceptanceRepository
    legal_service: LegalService
    tos_gate: TosConsentGate
    login_history_repo: AdminLoginHistoryRepository
    permission_repo: PermissionRepository
    permission_service: PermissionService
    blacklist_repo: BlacklistRepository
    blacklist_service: BlacklistService
    user_repo: UserRepository
    auth_service: AuthService
    oauth_service: DiscordOAuthService
    auth_deps: AuthDependencies
    model_cooldowns: ModelCooldownTracker
    model_registry: ModelRegistry
    session_repo: SessionRepository
    user_lookup: DiscordUserLookupService
    user_cooldowns: UserCooldownTracker
    gemini_service: GeminiChatService
    usage_stats: UsageStats
    memory_watchdog: MemoryWatchdog
    cloudflare_tunnel: CloudflareTunnelService
    warp_proxy: WarpProxyService
    monitoring_service: MonitoringService
    client_drain_tasks: set[asyncio.Task] = field(default_factory=set)

    async def close_drained_clients(self) -> None:
        """Hủy mọi tác vụ chờ drain `genai.Client` cũ và đóng ngay khi shutdown."""
        for task in list(self.client_drain_tasks):
            if not task.done():
                task.cancel()
        if self.client_drain_tasks:
            await asyncio.gather(*list(self.client_drain_tasks), return_exceptions=True)
        self.client_drain_tasks.clear()


def build_gemini_http_options(
    settings: AppSettings,
    *,
    proxy_url: Optional[str] = None,
) -> Optional[types.HttpOptions]:
    """Create pooled HTTP options for Gemini, with bounded timeouts and no hidden SDK retries."""
    kwargs: dict[str, Any] = {}
    if settings.gemini_base_url:
        kwargs["base_url"] = settings.gemini_base_url
        headers: dict[str, str] = {}
        if settings.cf_aig_token:
            headers["cf-aig-authorization"] = f"Bearer {settings.cf_aig_token}"
        hostname = (urlsplit(settings.gemini_base_url).hostname or "").lower()
        if hostname == "gateway.ai.cloudflare.com":
            # Prevent Gateway-side retries from multiplying the app's bounded retry policy.
            headers["cf-aig-max-attempts"] = "1"
        if headers:
            kwargs["headers"] = headers
    if settings.gemini_api_version:
        kwargs["api_version"] = settings.gemini_api_version
    effective_proxy = (
        settings.outbound_proxy_url
        if proxy_url is None
        else (proxy_url or "").strip()
    )
    # Keep a small pool warm between /ask calls. A short idle expiry avoids
    # reusing sockets that have gone stale in the WARP/NAT path.
    limits = httpx.Limits(
        max_connections=40,
        max_keepalive_connections=20,
        keepalive_expiry=15.0,
    )
    timeout = httpx.Timeout(30.0, connect=4.0, read=20.0, write=10.0, pool=3.0)
    async_transport = _GeminiAsyncHTTPTransport(
        proxy=effective_proxy or None,
        limits=limits,
        retries=0,
    )
    kwargs["timeout"] = 30_000
    kwargs["retry_options"] = types.HttpRetryOptions(attempts=1)
    kwargs["client_args"] = {
        "proxy": effective_proxy or None,
        "limits": limits,
        "timeout": timeout,
        "trust_env": False,
    }
    kwargs["async_client_args"] = {
        "proxy": effective_proxy or None,
        "limits": limits,
        "timeout": timeout,
        "trust_env": False,
        "transport": async_transport,
    }
    return types.HttpOptions(**kwargs)


def _create_gemini_client(settings: AppSettings, proxy_url: str = "") -> Any:
    """Khởi tạo `genai.Client` qua AI Gateway nếu cấu hình, nếu không dùng proxy WARP/Direct."""
    effective_proxy = "" if settings.gemini_base_url else proxy_url
    http_options = build_gemini_http_options(settings, proxy_url=effective_proxy)
    return genai.Client(api_key=settings.gemini_api_key, http_options=http_options)


def _direct_gemini_settings(settings: AppSettings) -> AppSettings:
    """Build a direct Google API transport config with no Gateway/WARP credentials."""
    from dataclasses import replace

    return replace(settings, gemini_base_url="", cf_aig_token="", outbound_proxy_url="")


def _direct_fallback_configured(settings: AppSettings) -> bool:
    """Only create Direct when an HTTPS primary Gateway and API key are configured."""
    if (
        not 8 <= len(settings.gemini_api_key) <= 256
        or not settings.gemini_api_key.isprintable()
        or not settings.gemini_base_url
    ):
        return False
    try:
        parsed = urlsplit(settings.gemini_base_url)
        return bool(
            parsed.scheme.casefold() == "https"
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and parsed.hostname.casefold() != "generativelanguage.googleapis.com"
        )
    except ValueError:
        return False


def build_container(
    settings: AppSettings,
    *,
    gemini_client: Any = None,
    gemini_client_factory: Optional[Any] = None,
    direct_gemini_client: Any = None,
    direct_gemini_client_factory: Optional[Any] = None,
    start_time: Optional[float] = None,
    reserve_buffer_bytes: int = DEFAULT_RESERVE_BYTES,
    cloudflare_tunnel: Optional[CloudflareTunnelService] = None,
    warp_proxy: Optional[WarpProxyService] = None,
) -> AppContainer:
    """Khởi tạo và lắp ghép toàn bộ thành phần ứng dụng mà không dùng biến toàn cục cấp module."""
    explicit_proxy = bool(settings.outbound_proxy_url)
    warp_service = warp_proxy or WarpProxyService(
        proxy_url=settings.outbound_proxy_url,
        warp_port=settings.warp_proxy_port,
        enabled=settings.warp_outbound_enabled,
        explicit_proxy_url=explicit_proxy,
    )
    if warp_proxy is None:
        warp_service.probe_initial_sync()

    initial_proxy_url = warp_service.effective_proxy_url()
    managed_gemini_factory = gemini_client_factory
    if gemini_client is None and managed_gemini_factory is None:
        managed_gemini_factory = lambda proxy: _create_gemini_client(settings, proxy_url=proxy or "")

    if gemini_client is None:
        gemini_client = managed_gemini_factory(initial_proxy_url or None)

    if direct_gemini_client is None and direct_gemini_client_factory is not None:
        direct_gemini_client = direct_gemini_client_factory()
    elif direct_gemini_client is None and _direct_fallback_configured(settings):
        # This client uses the default Google endpoint, the same API key, TLS
        # verification, and no WARP/explicit proxy or Gateway headers.
        direct_gemini_client = _create_gemini_client(_direct_gemini_settings(settings), proxy_url="")

    gemini_router = GeminiRoutingService(
        gemini_client,
        direct_gemini_client,
        gateway_url=settings.gemini_base_url,
    )

    db_manager = MongoDatabaseManager(uri=settings.mongodb_uri, db_name=settings.mongodb_db)
    weather_http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(10.0, connect=3.0, read=8.0, write=5.0, pool=2.0),
        limits=httpx.Limits(
            max_connections=8,
            max_keepalive_connections=4,
            keepalive_expiry=15.0,
        ),
        follow_redirects=False,
    )
    weather_service = WeatherService(
        weather_http_client,
        request_timeout_seconds=8.0,
        max_concurrent_requests=4,
        max_admitted_requests=12,
    )
    sync_coordinator = WriteBehindSyncCoordinator()
    user_locks = UserLockManager()

    # Khởi tạo các kho dữ liệu có cơ chế Write-Behind Sync Buffer
    config_repo = ConfigRepository(cache_ttl=settings.cache_ttl_seconds, atlas_configured=db_manager.enabled)
    permission_repo = PermissionRepository(cache_ttl=settings.cache_ttl_seconds)
    audit_repo = AuditRepository()
    audit_service = AuditService(audit_repo, sync_coordinator)

    async def _audit_initial_admin(username: str) -> None:
        await audit_service.record(
            actor="system (.env)",
            actor_type="system",
            action="user_create",
            section="dashboard_users",
            summary=f"Tự động khởi tạo tài khoản admin đầu tiên '{username}'",
            changes=[
                {"field": "username", "before": None, "after": username},
                {"field": "role", "before": None, "after": "admin"},
            ],
            flush=False,
        )

    user_repo = UserRepository(on_initial_admin_created=_audit_initial_admin, atlas_configured=db_manager.enabled)

    # Thứ tự xả đồng bộ: bot_config -> discord_permissions -> dashboard_users -> audit_logs
    sync_coordinator.register(config_repo)
    sync_coordinator.register(permission_repo)
    sync_coordinator.register(user_repo)
    sync_coordinator.register(audit_repo)

    # Khởi tạo các dịch vụ nghiệp vụ cho từng tính năng
    config_service = ConfigService(config_repo, audit_service, sync_coordinator)
    weather_config_repo = WeatherConfigRepository(
        db_manager,
        config_service,
        location_resolver=weather_service.resolve_location_id,
    )
    weather_advisory_rule_repo = WeatherAdvisoryRuleRepository(db_manager)
    permission_service = PermissionService(permission_repo, audit_service, sync_coordinator)
    auth_service = AuthService(user_repo, permission_service, audit_service, sync_coordinator)
    oauth_service = DiscordOAuthService()
    token_signer = SessionTokenSigner(secret_key=settings.session_secret)
    login_history_repo = AdminLoginHistoryRepository()
    auth_deps = AuthDependencies(
        signer=token_signer, permission_service=permission_service, user_repo=user_repo,
        login_history_repo=login_history_repo,
    )

    # Điều phối concurrency động theo cấu hình `ask.max_concurrent`
    gemini_semaphore = DynamicSemaphore(lambda: config_repo.ask_cfg().get("max_concurrent", 2))
    config_service.on_update(lambda _cfg: gemini_semaphore.notify_limit_changed())

    # Danh sách đen Discord ID (`discord_blacklist`) kèm bộ đệm RAM O(1) ưu tiên chặn cao nhất
    blacklist_repo = BlacklistRepository(atlas_configured=db_manager.enabled)
    auth_deps.set_blacklist_repo(blacklist_repo)

    # Cổng bảo trì chế độ Không làm phiền (DND) & Danh sách đen đồng bộ nóng RAM <-> MongoDB Atlas
    maintenance_gate = MaintenanceGate(
        config_repo=config_repo,
        audit_service=audit_service,
        permission_service=permission_service,
        blacklist_repo=blacklist_repo,
        admin_discord_id=settings.admin_discord_id,
    )
    blacklist_service = BlacklistService(
        blacklist_repo=blacklist_repo,
        permission_service=permission_service,
        maintenance_gate=maintenance_gate,
        audit_service=audit_service,
    )
    config_service.on_update(lambda cfg: maintenance_gate.sync_from_config(cfg.get("presence") if isinstance(cfg, dict) else None))

    # Hệ thống Pháp lý / ToS CMS (đọc theo yêu cầu từ MongoDB), Cổng đồng thuận có phiên bản và Lịch sử đăng nhập Admin
    legal_doc_repo = LegalDocumentRepository()
    tos_acceptance_repo = TosAcceptanceRepository()
    legal_service = LegalService(
        config_repo=config_repo,
        config_service=config_service,
        document_repo=legal_doc_repo,
        acceptance_repo=tos_acceptance_repo,
        audit_service=audit_service,
    )
    tos_gate = TosConsentGate(legal_service, maintenance_gate=maintenance_gate)

    # Model Gemini, phiên chat, dịch vụ hỏi đáp và giám sát
    model_cooldowns = ModelCooldownTracker()
    model_registry = ModelRegistry(gemini_client, config_repo, model_cooldowns)
    weather_advisor = GeminiWeatherAdvisor(
        gemini_router,
        model_registry.default_text,
        rule_repository=weather_advisory_rule_repo,
    )
    session_repo = SessionRepository(db_manager, config_repo, user_locks)
    usage_stats = UsageStats()
    lifecycle_controller = LifecycleController(
        audit_service=audit_service,
        sync_coordinator=sync_coordinator,
        session_repo=session_repo,
        usage_stats=usage_stats,
    )
    user_lookup = DiscordUserLookupService()
    user_cooldowns = UserCooldownTracker()

    async def _on_gemini_proxy_error(exc: Exception) -> bool:
        if not warp_service.is_active:
            return False
        return await warp_service.fallback_to_direct(f"{type(exc).__name__}: {exc}")

    gemini_service = GeminiChatService(
        gemini_router.client,
        config_repo,
        model_cooldowns,
        weather_service=weather_service,
        weather_config_repo=weather_config_repo,
        weather_advisor=weather_advisor,
        time_service=TimeService(
            Geography(weather_service.search_location, lambda query: weather_service.search_location(query, language="vi")),
            weather_http_client,
        ),
        on_proxy_error=_on_gemini_proxy_error,
        routing_service=gemini_router,
    )

    async def _sync_before_memory_purge() -> dict[str, int]:
        """Bước 2 Watchdog: đẩy lượt chat chờ (`bulk_write`), bộ đếm metrics và hàng đợi Write-Behind lên Atlas."""
        counts: dict[str, int] = {}
        synced_sessions = await session_repo.flush_pending_bulk()
        if synced_sessions:
            counts["sessions"] = synced_sessions
        synced_metrics = await usage_stats.flush_pending()
        if synced_metrics:
            counts["metrics"] = synced_metrics
        sync_counts = await sync_coordinator.flush_pending_with_counts()
        for key, val in sync_counts.items():
            counts[key] = counts.get(key, 0) + val
        return counts

    def _purge_non_essential_caches() -> dict[str, int]:
        """Bước 3 Watchdog: xóa các cache không thiết yếu trong RAM, giữ nguyên cấu hình bot & phân quyền."""
        return {
            "session_cache": session_repo.purge_cache(),
            "discord_user_cache": user_lookup.clear_cache(),
            "user_cooldowns": user_cooldowns.purge_stale(),
            "model_cooldowns": model_cooldowns.purge_expired(),
            "dnd_throttles": maintenance_gate.purge_stale_throttles(),
        }

    async def _record_memory_watchdog_audit(event: dict[str, Any]) -> None:
        """Bước 4 Watchdog: ghi Audit Log xác nhận số bản ghi đã đồng bộ an toàn trước khi dọn RAM."""
        synced_total = int(event.get("synced_total", 0))
        purged_total = int(event.get("purged_total", 0))
        timed_out = bool(event.get("sync_timed_out", False))
        is_simulated = bool(event.get("simulated", False))
        triggered_by = event.get("triggered_by") if isinstance(event.get("triggered_by"), dict) else {}

        prefix = "[Mô phỏng Test Watchdog] " if is_simulated else ""
        summary = (
            f"{prefix}Giải cứu bộ nhớ khẩn cấp: đồng bộ an toàn {synced_total} bản ghi lên MongoDB Atlas"
            + (" (quá hạn 5s)" if timed_out else "")
            + f", dọn {purged_total} mục cache và cấp phát lại vùng đệm dự phòng"
        )
        changes = [
            {
                "field": "memory.simulated",
                "before": False,
                "after": is_simulated,
            },
            {
                "field": "memory.rss_mb",
                "before": f"{event.get('peak_rss_mb')} MB",
                "after": f"{event.get('recovered_rss_mb')} MB",
            },
            {
                "field": "memory.synced_records",
                "before": "Đang chờ trong RAM",
                "after": f"{synced_total} bản ghi ({event.get('synced_details') or {}})",
            },
            {
                "field": "memory.purged_cache_entries",
                "before": f"{purged_total} mục cache tạm",
                "after": f"Đã dọn sạch (GC: {event.get('gc_collected', 0)} đối tượng)",
            },
            {
                "field": "memory.reserve_buffer",
                "before": "Đã giải phóng khẩn cấp",
                "after": "Đã cấp phát lại sẵn sàng (< 400 MB)",
            },
        ]
        if timed_out and event.get("sync_error"):
            changes.append({
                "field": "memory.sync_timeout",
                "before": "5.0s",
                "after": str(event.get("sync_error")),
            })
        await audit_service.record(
            actor=str(triggered_by.get("actor") or "system (memory-watchdog)"),
            actor_type=str(triggered_by.get("actor_type") or "system"),
            actor_meta=triggered_by.get("actor_meta"),
            action="memory_watchdog_simulation" if is_simulated else "memory_emergency_cleanup",
            section="system",
            summary=summary,
            changes=changes,
            flush=True,
        )

    memory_watchdog = MemoryWatchdog(
        reserve_bytes=reserve_buffer_bytes,
        sync_before_purge=_sync_before_memory_purge,
        purge_caches=_purge_non_essential_caches,
        record_audit_event=_record_memory_watchdog_audit,
    )

    tunnel_service = cloudflare_tunnel or CloudflareTunnelService(
        local_port=settings.port,
        outbound_proxy_url=settings.outbound_proxy_url,
        warp_proxy=warp_service,
    )
    if cloudflare_tunnel is not None:
        tunnel_service.attach_warp_proxy(warp_service)

    atlas_config_watcher = AtlasConfigWatcher(
        config_repo=config_repo,
        config_service=config_service,
        audit_service=audit_service,
        cloudflare_tunnel=tunnel_service,
        warp_proxy=warp_service,
        maintenance_gate=maintenance_gate,
        blacklist_repo=blacklist_repo,
    )
    config_service.set_external_sync_hook(atlas_config_watcher.poll_once)
    config_service.on_update(atlas_config_watcher.sync_snapshot)
    legal_service.set_atlas_watcher(atlas_config_watcher)

    monitoring_service = MonitoringService(
        config_repo=config_repo,
        model_registry=model_registry,
        model_cooldowns=model_cooldowns,
        session_repo=session_repo,
        db_manager=db_manager,
        sync_coordinator=sync_coordinator,
        usage_stats=usage_stats,
        memory_watchdog=memory_watchdog,
        cloudflare_tunnel=tunnel_service,
        warp_proxy=warp_service,
        maintenance_gate=maintenance_gate,
        start_time=start_time if start_time is not None else time.time(),
    )

    container = AppContainer(
        settings=settings,
        db_manager=db_manager,
        sync_coordinator=sync_coordinator,
        user_locks=user_locks,
        gemini_semaphore=gemini_semaphore,
        gemini_client=gemini_client,
        gemini_router=gemini_router,
        weather_advisor=weather_advisor,
        weather_http_client=weather_http_client,
        weather_service=weather_service,
        weather_config_repo=weather_config_repo,
        weather_advisory_rule_repo=weather_advisory_rule_repo,
        audit_repo=audit_repo,
        audit_service=audit_service,
        config_repo=config_repo,
        config_service=config_service,
        atlas_config_watcher=atlas_config_watcher,
        maintenance_gate=maintenance_gate,
        lifecycle_controller=lifecycle_controller,
        legal_doc_repo=legal_doc_repo,
        tos_acceptance_repo=tos_acceptance_repo,
        legal_service=legal_service,
        tos_gate=tos_gate,
        login_history_repo=login_history_repo,
        permission_repo=permission_repo,
        permission_service=permission_service,
        blacklist_repo=blacklist_repo,
        blacklist_service=blacklist_service,
        user_repo=user_repo,
        auth_service=auth_service,
        oauth_service=oauth_service,
        auth_deps=auth_deps,
        model_cooldowns=model_cooldowns,
        model_registry=model_registry,
        session_repo=session_repo,
        user_lookup=user_lookup,
        user_cooldowns=user_cooldowns,
        gemini_service=gemini_service,
        usage_stats=usage_stats,
        memory_watchdog=memory_watchdog,
        cloudflare_tunnel=tunnel_service,
        warp_proxy=warp_service,
        monitoring_service=monitoring_service,
    )

    if managed_gemini_factory is not None:
        async def _close_client_safely(client_obj: Any) -> None:
            try:
                aio_obj = getattr(client_obj, "aio", None)
                aclose = getattr(aio_obj, "aclose", None)
                if callable(aclose):
                    await aclose()
            except Exception:
                pass
            try:
                close_fn = getattr(client_obj, "close", None)
                if callable(close_fn):
                    close_fn()
            except Exception:
                pass

        async def _drain_and_close_client(client_obj: Any, delay_seconds: float = 30.0) -> None:
            try:
                await asyncio.sleep(delay_seconds)
            except asyncio.CancelledError:
                pass
            finally:
                await _close_client_safely(client_obj)

        async def _swap_gemini_client_route(new_proxy: Optional[str]) -> None:
            old_client = container.gemini_client
            new_client = managed_gemini_factory(new_proxy)
            container.gemini_client = new_client
            gemini_router.set_gateway_client(new_client)
            gemini_service.set_client(new_client)
            model_registry.set_client(new_client)
            if old_client is not None and old_client is not new_client:
                try:
                    task = asyncio.create_task(_drain_and_close_client(old_client))
                    container.client_drain_tasks.add(task)
                    task.add_done_callback(lambda t: container.client_drain_tasks.discard(t))
                except RuntimeError:
                    await _close_client_safely(old_client)

        warp_service.register_route_hook(_swap_gemini_client_route)

    return container


def run_bot() -> None:
    """Đọc biến môi trường, khởi tạo container và chạy tiến trình bot Discord + Web Dashboard."""
    configure_logging()
    settings = AppSettings.from_env()
    if not settings.discord_token or not settings.gemini_api_key:
        sys.exit("Thiếu biến môi trường DISCORD_TOKEN hoặc GEMINI_API_KEY")

    # Làm nóng bộ đo CPU của psutil để lần đọc đầu tiên chính xác hơn
    psutil.Process().cpu_percent(None)

    container = build_container(settings)
    bot = AskBot(container)
    bot.run(settings.discord_token, log_handler=None)

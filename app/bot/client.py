"""Discord Client chính (`AskBot`) tích hợp Web Dashboard Uvicorn và các tác vụ đồng bộ nền."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

import discord
import psutil
import pymongo
import uvicorn
from aiohttp_socks import ProxyTimeoutError
from discord import app_commands
from google import genai

from app.bot.error_handler import register_error_handler
from app.bot.presence import apply_bot_presence, stop_presence_rotation
from app.core.settings import BOT_VERSION
from app.core.utils import format_bytes
from app.features.chat.commands import register_chat_commands
from app.features.monitoring.commands import register_monitoring_commands
from app.features.sessions.commands import register_session_commands
from app.web.app import create_dashboard_app

log = logging.getLogger("gemini-bot")

DISCORD_CONNECTOR_LIMIT = 100
DISCORD_CONNECTOR_DRAIN_SECONDS = 15.0


def _build_discord_proxy_kwargs(proxy_url: Optional[str]) -> dict[str, Any]:
    """Chuyển URL proxy thành tham số `discord.Client` với pool kết nối dùng lại."""
    raw = (proxy_url or "").strip()
    has_running_loop = True
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        has_running_loop = False

    if not raw:
        # AskBot.login() creates the bounded Direct connector on the active loop,
        # immediately before discord.py creates its HTTP session.
        return {}

    lowered = raw.lower()
    if lowered.startswith(("socks5h://", "socks5://", "socks4a://", "socks4://")):
        if not has_running_loop:
            # `AskBot.__init__` có thể được gọi trước `asyncio.run()`; connector sẽ được gắn ngay trong `setup_hook()`.
            return {}
        try:
            from aiohttp_socks import ProxyConnector

            rdns = lowered.startswith(("socks5h://", "socks4a://"))
            normalized = raw
            if lowered.startswith("socks5h://"):
                normalized = "socks5://" + raw[len("socks5h://"):]
            elif lowered.startswith("socks4a://"):
                normalized = "socks4://" + raw[len("socks4a://"):]
            connector = ProxyConnector.from_url(
                normalized,
                rdns=rdns,
                limit=DISCORD_CONNECTOR_LIMIT,
                force_close=False,
                keepalive_timeout=15.0,
                enable_cleanup_closed=True,
            )
            return {"connector": connector, "proxy": None}
        except Exception as exc:
            log.warning("Không tạo được SOCKS5h ProxyConnector cho Discord (%s) — tạm dùng Direct.", exc)
            import aiohttp

            return {
                "connector": aiohttp.TCPConnector(
                    limit=DISCORD_CONNECTOR_LIMIT,
                    keepalive_timeout=15.0,
                    enable_cleanup_closed=True,
                ),
                "proxy": None,
                "_proxy_failed": True,
            }
    result: dict[str, Any] = {"proxy": raw}
    if has_running_loop:
        import aiohttp

        result["connector"] = aiohttp.TCPConnector(
            limit=100,
            keepalive_timeout=15.0,
            enable_cleanup_closed=True,
        )
    return result


class DndCommandTree(app_commands.CommandTree):
    """Cây lệnh Discord gắn cổng kiểm soát toàn cục (`interaction_check`) cho DND bảo trì và đồng thuận ToS có phiên bản."""

    def __init__(self, client: discord.Client, *, maintenance_gate: Any = None, tos_gate: Any = None):
        super().__init__(client)
        self._maintenance_gate = maintenance_gate
        self._tos_gate = tos_gate

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Kiểm tra khóa bảo trì DND trước, sau đó kiểm tra phiên bản đồng thuận ToS trước khi gọi Gemini."""
        if self._maintenance_gate is not None:
            allowed_dnd = await self._maintenance_gate.check_interaction(interaction)
            if not allowed_dnd:
                return False
        if self._tos_gate is not None:
            if not await self._tos_gate.check_interaction(interaction):
                return False
        try:
            interaction.extras["gates_passed"] = True
        except Exception:
            pass
        return True


class AskBot(discord.Client):
    """Tiến trình bot Discord kiêm máy chủ Web Dashboard FastAPI chạy chung vòng lặp asyncio."""

    def __init__(self, container: Any):
        warp_proxy = getattr(container, "warp_proxy", None)
        if warp_proxy is not None:
            proxy_url = warp_proxy.effective_proxy_url() or None
        else:
            proxy_url = (getattr(container.settings, "outbound_proxy_url", "") or "").strip() or None
        self._active_outbound_proxy: Optional[str] = proxy_url
        super().__init__(intents=discord.Intents.default(), **_build_discord_proxy_kwargs(proxy_url))
        self.container = container
        self.tree = DndCommandTree(
            self,
            maintenance_gate=getattr(container, "maintenance_gate", None),
            tos_gate=getattr(container, "tos_gate", None),
        )
        self.ready_at: Optional[float] = None
        self._cleaned_guild_cmds = False
        self._web_server: Optional[uvicorn.Server] = None
        self._web_task: Optional[asyncio.Task] = None
        self._memory_watchdog_task: Optional[asyncio.Task] = None
        self._atlas_config_watcher_task: Optional[asyncio.Task] = None
        self._warp_recovery_task: Optional[asyncio.Task] = None
        self._discord_login_used_direct_fallback = False
        self._discord_connector_lock = asyncio.Lock()
        self._discord_connector_drain_tasks: set[asyncio.Task] = set()
        self.container.memory_watchdog.attach_bot(self)
        self.container.atlas_config_watcher.attach_presence_hook(
            lambda presence_cfg: apply_bot_presence(self, presence_cfg)
        )
        if warp_proxy is not None:
            warp_proxy.register_route_hook(self._apply_discord_proxy)
        self._register_commands()

    async def _apply_discord_proxy(self, new_proxy: Optional[str]) -> None:
        """Thay tuyến Discord trong cả HTTPClient lẫn session aiohttp đang hoạt động."""
        http_client = getattr(self, "http", None)
        if http_client is None:
            self._active_outbound_proxy = new_proxy or None
            return

        async with self._discord_connector_lock:
            kwargs = _build_discord_proxy_kwargs(new_proxy)
            new_connector = kwargs.get("connector")
            if new_connector is None:
                # This method is called on the running event loop, so even Direct
                # mode must use a bounded connector instead of aiohttp's limit=0.
                import aiohttp

                new_connector = aiohttp.TCPConnector(
                    limit=DISCORD_CONNECTOR_LIMIT,
                    keepalive_timeout=15.0,
                    enable_cleanup_closed=True,
                )

            session = getattr(http_client, "_HTTPClient__session", None)
            session_active = session is not None and not getattr(session, "closed", True)
            old_connector = (
                getattr(session, "connector", None)
                if session_active
                else getattr(http_client, "connector", None)
            )

            try:
                # discord.py creates its ClientSession inside HTTPClient.static_login.
                # Updating only HTTPClient.connector after login does not affect that
                # session; replace its connector too so the route actually changes.
                if session_active:
                    session._connector = new_connector
                http_client.connector = new_connector
                http_client.proxy = kwargs.get("proxy")
                http_client.proxy_auth = kwargs.get("proxy_auth")
            except Exception:
                await self._close_connector(new_connector)
                raise

            self._active_outbound_proxy = (
                None if kwargs.get("_proxy_failed") else (new_proxy or None)
            )
            if old_connector is not None and old_connector is not new_connector:
                await self._retire_discord_connector(old_connector)

    @staticmethod
    async def _close_connector(connector: Any) -> None:
        close = getattr(connector, "close", None)
        if callable(close):
            try:
                result = close()
                if hasattr(result, "__await__"):
                    await result
            except Exception as exc:
                log.debug("Không đóng được connector Discord cũ (%s).", type(exc).__name__)

    async def _drain_and_close_discord_connector(self, connector: Any) -> None:
        """Cho request đang chạy tối đa 15 giây hoàn tất, sau đó đóng pool đã thay tuyến."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DISCORD_CONNECTOR_DRAIN_SECONDS
        try:
            while getattr(connector, "_acquired", None) and loop.time() < deadline:
                await asyncio.sleep(0.1)
        finally:
            await self._close_connector(connector)

    async def _retire_discord_connector(self, connector: Any) -> None:
        """Đóng connector rỗng ngay; nếu còn request thì drain trong task được theo dõi."""
        if not getattr(connector, "_acquired", None):
            await self._close_connector(connector)
            return

        task = asyncio.create_task(self._drain_and_close_discord_connector(connector))
        self._discord_connector_drain_tasks.add(task)
        task.add_done_callback(self._discord_connector_drain_tasks.discard)

    async def _close_retired_discord_connectors(self) -> None:
        """Đảm bảo mọi connector cũ được đóng khi Bot kết thúc, không để task/socket mồ côi."""
        tasks = tuple(self._discord_connector_drain_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._discord_connector_drain_tasks.clear()

    async def login(self, token: str) -> None:
        """Thử lại một lần qua Direct nếu WARP timeout trong lúc xác thực Discord."""
        await self._apply_discord_proxy(self._active_outbound_proxy)
        attempted_proxy = self._active_outbound_proxy
        started_at = time.monotonic()
        try:
            await super().login(token)
            return
        except ProxyTimeoutError:
            warp_proxy = getattr(self.container, "warp_proxy", None)
            log.warning(
                "Discord: SOCKS timeout sau %.1f giây (proxy_active=%s, warp_route_current=%s, application_loaded=%s).",
                time.monotonic() - started_at,
                bool(attempted_proxy),
                bool(attempted_proxy and warp_proxy is not None and attempted_proxy == warp_proxy.effective_proxy_url()),
                self.application is not None,
            )
            # Khi application đã có, setup_hook có thể đã chạy một phần.
            if self.application is not None or not attempted_proxy or warp_proxy is None:
                raise
            if attempted_proxy != warp_proxy.effective_proxy_url():
                raise

        # static_login luôn tạo session mới; đóng session lỗi trước khi đổi connector.
        await self.http.close()
        await warp_proxy.fallback_to_direct("Discord: SOCKS timeout khi xác thực ban đầu")
        if self._active_outbound_proxy is not None:
            await self._apply_discord_proxy(None)
        self._discord_login_used_direct_fallback = True
        await super().login(token)
        log.info("Discord: đăng nhập thành công qua Direct sau khi WARP timeout.")

    def register_all_commands(self) -> None:
        """Đăng ký toàn bộ slash commands (đọc động từ module hiện hành để hỗ trợ Hot-Reload) và trình bắt lỗi chung."""
        import importlib

        c = self.container
        chat_mod = importlib.import_module("app.features.chat.commands")
        sessions_mod = importlib.import_module("app.features.sessions.commands")
        monitoring_mod = importlib.import_module("app.features.monitoring.commands")
        config_mod = importlib.import_module("app.features.config.commands")
        weather_mod = importlib.import_module("app.features.weather.commands")

        chat_mod.register_chat_commands(
            self.tree,
            config_repo=c.config_repo,
            model_registry=c.model_registry,
            model_cooldowns=c.model_cooldowns,
            gemini_service=c.gemini_service,
            session_repo=c.session_repo,
            usage_stats=c.usage_stats,
            user_cooldowns=c.user_cooldowns,
            user_locks=c.user_locks,
            gemini_semaphore=c.gemini_semaphore,
            maintenance_gate=getattr(c, "maintenance_gate", None),
            lifecycle_controller=getattr(c, "lifecycle_controller", None),
            tos_gate=getattr(c, "tos_gate", None),
        )
        sessions_mod.register_session_commands(
            self.tree,
            session_repo=c.session_repo,
            config_repo=c.config_repo,
            user_locks=c.user_locks,
        )
        monitoring_mod.register_monitoring_commands(
            self.tree,
            bot=self,
            monitoring_service=c.monitoring_service,
            permission_service=c.permission_service,
            config_repo=c.config_repo,
            model_registry=c.model_registry,
            session_repo=c.session_repo,
            db_manager=c.db_manager,
            usage_stats=c.usage_stats,
        )
        weather_mod.register_weather_commands(
            self.tree,
            weather_service=c.weather_service,
            weather_config_repo=c.weather_config_repo,
            lifecycle_controller=getattr(c, "lifecycle_controller", None),
            maintenance_gate=getattr(c, "maintenance_gate", None),
            tos_gate=getattr(c, "tos_gate", None),
            weather_advisor=getattr(c, "weather_advisor", None),
        )
        if getattr(c, "lifecycle_controller", None) is not None:
            config_mod.register_config_commands(
                self.tree,
                bot=self,
                permission_service=c.permission_service,
                lifecycle_controller=c.lifecycle_controller,
                maintenance_gate=getattr(c, "maintenance_gate", None),
            )
        register_error_handler(self.tree)

    def _register_commands(self) -> None:
        """Bí danh tương thích gọi `register_all_commands` khi khởi tạo `AskBot`."""
        self.register_all_commands()

    async def setup_hook(self) -> None:
        """Khởi động Web Dashboard sớm, kết nối MongoDB Atlas, áp dụng Cloudflare WARP/Tunnel, tải model và đồng bộ slash commands."""
        settings = self.container.settings
        await self.start_web()  # Mở cổng sớm để nền tảng host (Northflank/Render) nhận diện service
        await self.init_database()  # Kết nối MongoDB + nạp cấu hình động trước khi sync & chạy

        tunnel_cfg = self.container.config_repo.tunnel_cfg()
        if getattr(self.container, "warp_proxy", None) is not None:
            warp_enabled = bool(tunnel_cfg.get("warp_outbound_enabled", settings.warp_outbound_enabled))
            if warp_enabled and not self._discord_login_used_direct_fallback:
                # Khởi động/xác minh WARP nền không chặn quá trình đăng nhập Discord Gateway
                self.loop.create_task(self.container.warp_proxy.start_and_connect())
            elif not warp_enabled:
                await self.container.warp_proxy.set_enabled(False, force_probe=False)
        if tunnel_cfg.get("cf_tunnel_enabled"):
            await self.container.cloudflare_tunnel.apply_config(tunnel_cfg)

        await self.container.model_registry.refresh()

        self.loop.create_task(self.model_refresher())
        self.loop.create_task(self.session_sweeper())
        self.loop.create_task(self.config_sync_worker())
        self._atlas_config_watcher_task = self.loop.create_task(
            self.container.atlas_config_watcher.run_forever(self.is_closed)
        )
        self._memory_watchdog_task = self.loop.create_task(
            self.container.memory_watchdog.run_forever(self.is_closed)
        )
        if getattr(self.container, "warp_proxy", None) is not None and hasattr(self.container.warp_proxy, "run_recovery_loop"):
            self._warp_recovery_task = self.loop.create_task(
                self.container.warp_proxy.run_recovery_loop(self.is_closed, interval_seconds=60.0)
            )

        synced: list[app_commands.AppCommand] = []
        try:
            if settings.guild_id:
                guild = discord.Object(id=int(settings.guild_id))
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                scope = f"CHỈ server có ID {settings.guild_id} (đang đặt GUILD_ID)"
            else:
                synced = await self.tree.sync()
                scope = "TOÀN CỤC (mọi server, có thể mất vài phút để Discord cập nhật)"
        except discord.HTTPException as exc:
            if getattr(exc, "code", None) == 50240:
                scope = "BỎ QUA (Discord Entry Point command 50240)"
                log.warning(
                    "Bỏ qua đồng bộ slash commands toàn cục do Discord Entry Point command (50240): %s",
                    exc,
                )
            else:
                raise

        warp_proxy = getattr(self.container, "warp_proxy", None)
        outbound_label = (
            f"Cloudflare WARP ({warp_proxy.safe_proxy_url})"
            if warp_proxy is not None and warp_proxy.is_active
            else ("proxy" if settings.outbound_proxy_url else "direct")
        )
        log.info("Đã đồng bộ slash commands: %s — phạm vi: %s", ", ".join("/" + cmd.name for cmd in synced), scope)
        log.info(
            "Phiên bản %s · google-genai %s (API %s) · discord.py %s · pymongo %s · RAM tiến trình: %s · Outbound: %s",
            BOT_VERSION,
            getattr(genai, "__version__", "?"),
            settings.gemini_api_version or "mặc định SDK",
            discord.__version__,
            pymongo.version,
            format_bytes(psutil.Process().memory_info().rss),
            outbound_label,
        )

    async def start_web(self) -> None:
        """Khởi chạy máy chủ Uvicorn nhúng phục vụ Web Dashboard và endpoint `/health`."""
        web_app = create_dashboard_app(self.container, get_bot=lambda: self)
        uv_cfg = uvicorn.Config(
            web_app,
            host="0.0.0.0",
            port=self.container.settings.port,
            log_level="warning",
            access_log=False,
            proxy_headers=False,
        )
        server = uvicorn.Server(uv_cfg)
        # Để discord.py quản lý tín hiệu dừng tiến trình (SIGINT/SIGTERM)
        server.install_signal_handlers = lambda: None
        self._web_server = server
        self._web_task = self.loop.create_task(server.serve())
        log.info("Web Dashboard + /health chạy tại cổng %d", self.container.settings.port)

    async def init_database(self) -> None:
        """Kết nối MongoDB Atlas, gắn database vào toàn bộ kho dữ liệu và quét phiên hết hạn."""
        db = await self.container.db_manager.connect()
        if db is None:
            return
        self.container.usage_stats.attach_db(db)
        await self.container.usage_stats.restore_from_db()
        await self.container.session_repo.attach_db(db)
        await self.container.sync_coordinator.attach_db(db)
        if getattr(self.container, "legal_doc_repo", None) is not None:
            await self.container.legal_doc_repo.attach_db(db)
        if getattr(self.container, "tos_acceptance_repo", None) is not None:
            await self.container.tos_acceptance_repo.attach_db(db)
        if getattr(self.container, "weather_config_repo", None) is not None:
            await self.container.weather_config_repo.attach_db(db)
        if getattr(self.container, "weather_advisory_rule_repo", None) is not None:
            await self.container.weather_advisory_rule_repo.attach_db(db)
        if getattr(self.container, "login_history_repo", None) is not None:
            await self.container.login_history_repo.attach_db(db)
        if getattr(self.container, "blacklist_repo", None) is not None:
            await self.container.blacklist_repo.attach_db(db)
        if getattr(self.container, "maintenance_gate", None) is not None:
            self.container.maintenance_gate.sync_from_config()
        await self.container.session_repo.archive_expired()

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Chặn các tương tác nút bấm / modal từ tài khoản bị blacklist (ưu tiên cao nhất) hoặc khi đang bật chế độ bảo trì DND."""
        gate = getattr(self.container, "maintenance_gate", None)
        if gate is None:
            return
        try:
            if getattr(interaction, "extras", None) and interaction.extras.get("gates_passed"):
                return
        except Exception:
            pass
        resp = getattr(interaction, "response", None)
        if resp is not None and resp.is_done():
            return
        itype = getattr(interaction, "type", None)
        if itype in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            await gate.check_interaction(interaction)

    async def on_message(self, message: discord.Message) -> None:
        """Chặn nhắc tên bot, trả lời tin nhắn bot hoặc nhắn tin trực tiếp theo thứ tự ưu tiên: Blacklist -> DND -> ToS."""
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return

        is_dm = getattr(message, "guild", None) is None
        bot_user = getattr(self, "user", None)
        bot_id = getattr(bot_user, "id", None)
        mentions = getattr(message, "mentions", None) or []
        is_mentioned = bool(bot_id and any(getattr(m, "id", None) == bot_id for m in mentions))

        is_reply_to_bot = False
        ref = getattr(message, "reference", None)
        resolved = getattr(ref, "resolved", None) if ref is not None else None
        if resolved is not None and bot_id and getattr(getattr(resolved, "author", None), "id", None) == bot_id:
            is_reply_to_bot = True

        if not (is_dm or is_mentioned or is_reply_to_bot):
            return

        gate = getattr(self.container, "maintenance_gate", None)
        if gate is not None:
            allowed_gate = await gate.check_message(message)
            if not allowed_gate:
                return

        tos_gate = getattr(self.container, "tos_gate", None)
        if tos_gate is not None:
            await tos_gate.check_message(message)

    async def model_refresher(self) -> None:
        """Refresh the live model catalog at the configured interval, capped by its 30-minute TTL."""
        while not self.is_closed():
            hours = max(0.25, float(self.container.config_repo.models_cfg().get("model_refresh_hours", 6.0)))
            interval = min(hours * 3600, self.container.model_registry.catalog_ttl_seconds)
            await asyncio.sleep(interval)
            await self.container.model_registry.refresh()

    async def config_sync_worker(self) -> None:
        """Kiểm tra MongoDB Atlas mỗi 5 giây: tự kết nối lại nếu đứt và xả bộ đệm RAM lên Atlas."""
        last_stats_flush = time.monotonic()
        while not self.is_closed():
            await asyncio.sleep(5)
            try:
                if self.container.db_manager.enabled and not self.container.sync_coordinator.connected:
                    await self.init_database()
                if self.container.sync_coordinator.connected and self.container.sync_coordinator.pending_count > 0:
                    await self.container.sync_coordinator.flush_pending()
                if self.container.session_repo.ok and self.container.session_repo.pending_turn_count > 0:
                    await self.container.session_repo.flush_pending_bulk()
                now = time.monotonic()
                if now - last_stats_flush >= 60.0 and self.container.usage_stats.dirty:
                    await self.container.usage_stats.flush_pending()
                    last_stats_flush = now
            except Exception as exc:
                log.warning("Lỗi vòng lặp đồng bộ bộ đệm RAM -> MongoDB Atlas: %s", exc)

    async def session_sweeper(self) -> None:
        """Tác vụ nền định kỳ quét và lưu trữ vĩnh viễn các phiên chat đã quá hạn nghỉ."""
        while not self.is_closed():
            mins = max(1.0, float(self.container.config_repo.session_cfg().get("sweep_minutes", 5.0)))
            await asyncio.sleep(mins * 60)
            await self.container.session_repo.archive_expired()

    async def cleanup_guild_commands(self) -> None:
        """Dọn sạch các slash command cũ gắn riêng từng server khi chuyển sang chế độ đồng bộ toàn cục."""
        if self.container.settings.guild_id:
            return
        for guild in list(self.guilds):
            try:
                if await self.tree.fetch_commands(guild=guild):
                    self.tree.clear_commands(guild=guild)
                    await self.tree.sync(guild=guild)
                    log.info("Đã xoá lệnh riêng còn sót ở server %s (%d)", guild.name, guild.id)
            except discord.HTTPException as exc:
                log.warning("Không dọn được lệnh riêng ở server %s: %s", guild.id, exc)
            await asyncio.sleep(1)

    async def on_ready(self) -> None:
        """Ghi nhận thời điểm sẵn sàng, lưu avatar bot vào `bot_metrics`, khôi phục Presence và dọn lệnh riêng."""
        if not self._cleaned_guild_cmds:
            self._cleaned_guild_cmds = True
            self.loop.create_task(self.cleanup_guild_commands())
        self.ready_at = self.ready_at or time.time()

        # Lưu ảnh đại diện và tên hiển thị thực tế của bot vào MongoDB để trang /login hiển thị ngay cả lúc khởi động
        if self.user is not None:
            avatar_asset = getattr(self.user, "display_avatar", None)
            avatar_url = ""
            if avatar_asset is not None:
                with_size = getattr(avatar_asset, "with_size", None)
                sized = with_size(128) if callable(with_size) else avatar_asset
                avatar_url = str(getattr(sized, "url", "") or getattr(avatar_asset, "url", "") or "")
            bot_name = str(
                getattr(self.user, "display_name", "")
                or getattr(self.user, "name", "")
                or "KiwiKiwi"
            )
            await self.container.usage_stats.save_bot_branding(avatar_url, bot_name)

        presence_cfg = self.container.config_repo.presence_cfg()
        if getattr(self.container, "maintenance_gate", None) is not None:
            self.container.maintenance_gate.sync_from_config(presence_cfg)
        await apply_bot_presence(self, presence_cfg)
        log.info("Đăng nhập: %s (%d server)", self.user, len(self.guilds))

    async def close(self) -> None:
        """Dừng Cloudflare Tunnel, AtlasConfigWatcher, MemoryWatchdog, tác vụ luân phiên Presence, Web Dashboard, MongoDB Atlas và đóng client Discord."""
        stop_presence_rotation(self)
        for bg_task in (self._atlas_config_watcher_task, self._memory_watchdog_task, self._warp_recovery_task):
            if bg_task is not None and not bg_task.done():
                bg_task.cancel()
        teardown_coros = [self.container.cloudflare_tunnel.stop()]
        if getattr(self.container, "warp_proxy", None) is not None:
            teardown_coros.append(self.container.warp_proxy.shutdown())
        weather_client = getattr(self.container, "weather_http_client", None)
        if weather_client is not None and not getattr(weather_client, "is_closed", True):
            teardown_coros.append(weather_client.aclose())
        if hasattr(self.container, "close_drained_clients"):
            teardown_coros.append(self.container.close_drained_clients())
        gemini_router = getattr(self.container, "gemini_router", None)
        if gemini_router is not None:
            teardown_coros.append(gemini_router.close())
        await asyncio.gather(*teardown_coros, return_exceptions=True)
        if self._web_server is not None:
            self._web_server.should_exit = True
        if self._web_task is not None:
            try:
                await asyncio.wait_for(self._web_task, timeout=5)
            except Exception:
                pass
        await self.container.config_service.flush_background_updates()
        if self.container.sync_coordinator.connected and self.container.sync_coordinator.pending_count:
            await self.container.sync_coordinator.flush_pending()
        await self.container.db_manager.close()
        try:
            await super().close()
        finally:
            await self._close_retired_discord_connectors()

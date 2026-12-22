"""Kiểm thử hồi quy toàn diện cho các lỗi Bảo mật và Logic/Concurrency đã vá."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.bot.lifecycle import LifecycleController
from app.bot.tos_gate import TosConsentView
from app.core.memory_watchdog import MemoryWatchdog
from app.core.security import is_loopback_ip
from app.core.sync import WriteBehindSyncCoordinator
from app.core.utils import chunk_text
from app.features.auth.oauth import DiscordOAuthService
from app.features.auth.repository import UserRepository
from app.features.chat.attachments import read_attachment
from app.features.legal.sanitizer import sanitize_href
from app.features.monitoring.stats import UsageStats
from app.features.permissions.repository import PermissionRepository
from app.features.sessions.history import history_to_contents
from app.web.app import create_dashboard_app


def _csrf_headers(client: TestClient) -> dict[str, str]:
    response = client.get("/api/csrf-token")
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def _login(client: TestClient, username: str, password: str = "AdminPass123!") -> None:
    response = client.post(
        "/auth/login",
        json={"username": username, "password": password},
        headers=_csrf_headers(client),
    )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_csrf_middleware_blocks_null_cross_site_and_mismatched_origin(app_container, fake_db, fake_bot):
    """[SEC-06] Middleware CSRF chặn Origin: null, Sec-Fetch-Site: cross-site và Origin/Referer lệch Host trên cả /api/* và /auth/logout."""
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.auth_service.create_user("admin", "AdminPass123!", role="admin")
    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(web_app) as client:
        _login(client, "admin")

        # 1) Origin: null trên /auth/logout và /api/config/presence bị chặn 403
        assert client.post(
            "/auth/logout", headers={**_csrf_headers(client), "Origin": "null"},
        ).status_code == 403
        assert (
            client.put(
                "/api/config/presence",
                json={"status": "online", "activity_type": "none", "activity_text": ""},
                headers={**_csrf_headers(client), "Origin": "null"},
            ).status_code
            == 403
        )

        # 2) Origin lệch Host bị chặn 403
        assert client.post(
            "/auth/logout", headers={**_csrf_headers(client), "Origin": "https://evil.example"},
        ).status_code == 403

        # 3) Sec-Fetch-Site: cross-site bị chặn 403
        assert client.post(
            "/auth/logout", headers={**_csrf_headers(client), "Sec-Fetch-Site": "cross-site"},
        ).status_code == 403

        # 4) Referer lệch Host bị chặn 403
        assert client.post(
            "/auth/logout", headers={
                **_csrf_headers(client), "Referer": "https://evil.example/form.html",
            },
        ).status_code == 403

        # 5) Origin khớp Host (testserver) được phép
        assert (
            client.post(
                "/auth/logout", headers={**_csrf_headers(client), "Origin": "http://testserver"},
                follow_redirects=False,
            ).status_code
            == 303
        )


@pytest.mark.asyncio
async def test_sec02_proxy_trusts_cf_ip_only_from_loopback_or_secret(
    app_container, fake_db, fake_bot, monkeypatch
):
    """[SEC-02] Chỉ tin CF-Connecting-IP từ loopback hoặc khớp CLOUDFLARE_TUNNEL_SECRET_HEADER/VALUE."""
    await app_container.sync_coordinator.attach_db(fake_db)
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "10.0.0.0/8")
    monkeypatch.delenv("CLOUDFLARE_TUNNEL_SECRET_HEADER", raising=False)
    monkeypatch.delenv("CLOUDFLARE_TUNNEL_SECRET_VALUE", raising=False)

    cfg = await app_container.config_service.get_config(force=True)
    cfg["tunnel"]["tunnel_only_inbound"] = True
    cfg["tunnel"]["proxy_headers"] = True
    app_container.config_repo.apply_external_config(cfg)

    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)
    paas_transport = httpx.ASGITransport(app=web_app, client=("10.1.2.3", 12345))
    async with httpx.AsyncClient(transport=paas_transport, base_url="http://example.com") as paas_client:
        # Thiếu Cf-Ray -> chặn 403 dù giả mạo CF-Connecting-IP từ proxy PaaS
        res = await paas_client.get("/login", headers={"CF-Connecting-IP": "198.51.100.42"})
        assert res.status_code == 403

    assert is_loopback_ip("127.0.0.1") is True
    assert is_loopback_ip("10.1.2.3") is False


def test_sec07_oauth_host_fallback_blocks_untrusted_host(monkeypatch):
    """[SEC-07] DiscordOAuthService.resolve_config chỉ fallback về localhost/127.0.0.1/testserver khi thiếu public URL."""
    monkeypatch.delenv("DISCORD_REDIRECT_URI", raising=False)
    monkeypatch.delenv("DASHBOARD_PUBLIC_URL", raising=False)
    svc = DiscordOAuthService()

    fake_req = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.10"),
        headers={"host": "evil.attacker.com"},
        url=SimpleNamespace(scheme="https", netloc="evil.attacker.com"),
    )
    _, _, redirect_uri = svc.resolve_config(fake_req)  # type: ignore[arg-type]
    assert redirect_uri == "https://localhost/auth/discord/callback"


@pytest.mark.asyncio
async def test_sec10_static_extension_allowlist_and_sec11_delete_blacklist_stepup(
    app_container, fake_db, fake_bot
):
    """[SEC-10] Chặn đuôi tệp tĩnh ngoài allowlist & [SEC-11] DELETE blacklist luôn đòi Step-up kể cả khi mở khóa perms."""
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.auth_service.create_user("admin", "AdminPass123!", role="admin")
    cfg = await app_container.config_service.get_config(force=True)
    cfg["security"]["locked_sections"] = []
    app_container.config_repo.apply_external_config(cfg)

    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)
    with TestClient(web_app) as client:
        # .map hoặc .bak không nằm trong allowlist -> 404
        assert client.get("/static/js/dashboard.js.map").status_code == 404

        _login(client, "admin")
        # Không có cookie Step-up -> DELETE blacklist vẫn phải trả 403 LOCKED
        del_res = client.delete(
            "/api/permissions/blacklist/999999999999999999", headers=_csrf_headers(client),
        )
        assert del_res.status_code == 403
        assert del_res.json()["code"] == "LOCKED"


@pytest.mark.asyncio
async def test_rbac_hardening_operator_cannot_disable_dnd_or_read_admin_users_and_no_hardcoded_admin(
    app_container, fake_db, fake_bot, monkeypatch
):
    """Operator không thể tắt DND do Admin bật, không xem được login-history/users, và PermissionRepository không seed ID cứng."""
    monkeypatch.delenv("INITIAL_ADMIN_DISCORD_IDS", raising=False)
    monkeypatch.delenv("STATUS_ALLOWED_IDS", raising=False)
    fresh_perm_repo = PermissionRepository()
    assert fresh_perm_repo.get_cached("1240503090185109536") is None

    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.auth_service.create_user("admin", "AdminPass123!", role="admin")
    await app_container.auth_service.create_user("operator1", "OperPass123!", role="operator")
    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(web_app) as admin_client, TestClient(web_app) as op_client:
        _login(admin_client, "admin")
        assert (
            admin_client.put(
                "/api/config/presence",
                json={"status": "dnd", "activity_type": "none", "activity_text": ""},
                headers=_csrf_headers(admin_client),
            ).status_code
            == 200
        )

        _login(op_client, "operator1", "OperPass123!")
        # Operator không thể đổi từ DND -> online
        assert (
            op_client.put(
                "/api/config/presence",
                json={"status": "online", "activity_type": "none", "activity_text": ""},
                headers=_csrf_headers(op_client),
            ).status_code
            == 403
        )
        # Operator bị chặn 403 trên login-history & permissions/users kể cả sau step-up
        assert op_client.post(
            "/api/auth/step-up/password", json={"password": "OperPass123!"},
            headers=_csrf_headers(op_client),
        ).status_code == 200
        assert op_client.get("/api/auth/login-history").status_code == 403
        assert op_client.get("/api/permissions/users").status_code == 403


@pytest.mark.asyncio
async def test_sec13_attachment_magic_bytes_and_sanitizer_backslash_href():
    """[SEC-13] read_attachment kiểm tra magic bytes & sanitize_href chặn /\\."""
    from app.core.errors import UserError

    fake_png_spoof = SimpleNamespace(
        size=32,
        content_type="image/png",
        filename="evil.png",
        read=AsyncMock(return_value=b"<html><script>alert(1)</script></html>"),
    )
    with pytest.raises(UserError):
        await read_attachment(fake_png_spoof, 10.0)  # type: ignore[arg-type]

    valid_png = SimpleNamespace(
        size=16,
        content_type="image/png",
        filename="ok.png",
        read=AsyncMock(return_value=b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
    )
    part = await read_attachment(valid_png, 10.0)  # type: ignore[arg-type]
    assert part is not None
    assert sanitize_href("/\\evil.com") == ""
    assert sanitize_href("/terms") == "/terms"


@pytest.mark.asyncio
async def test_config_service_concurrent_updates_do_not_lose_changes(app_container, fake_db):
    """ConfigService.update_config() dùng lock tuần tự để 2 cập nhật song song không ghi đè mất dữ liệu của nhau."""
    await app_container.sync_coordinator.attach_db(fake_db)
    await asyncio.gather(
        app_container.config_service.update_config({"system_prompt": "New Prompt"}, updated_by="a1"),
        app_container.config_service.update_config({"ask": {"user_cooldown": 12.0}}, updated_by="a2"),
    )
    cfg = await app_container.config_service.get_config(force=False)
    assert cfg["system_prompt"] == "New Prompt"
    assert cfg["ask"]["user_cooldown"] == 12.0


@pytest.mark.asyncio
async def test_user_and_perm_repo_flush_keeps_concurrent_stage(fake_db):
    """UserRepository & PermissionRepository không xóa pending mới ghi trong lúc đang await MongoDB."""
    user_repo = UserRepository()
    await user_repo.attach_db(fake_db)
    user_repo.stage_upsert({"username": "u1", "password_hash": "h1", "role": "operator"})

    entered, release = asyncio.Event(), asyncio.Event()
    orig_replace = user_repo.collection.replace_one

    async def delayed_replace(*args, **kwargs):
        entered.set()
        await release.wait()
        return await orig_replace(*args, **kwargs)

    user_repo.collection.replace_one = delayed_replace
    task = asyncio.create_task(user_repo.flush_pending())
    await entered.wait()
    user_repo.stage_upsert({"username": "u1", "password_hash": "h2", "role": "admin"})
    release.set()
    await task
    assert user_repo.pending_count == 1
    assert user_repo._cache["u1"]["role"] == "admin"


@pytest.mark.asyncio
async def test_logic05_sync_coordinator_isolates_repo_errors():
    """[LOGIC-05] Lỗi ở repo đầu tiên không chặn việc flush các repo tiếp theo."""
    coord = WriteBehindSyncCoordinator()
    coord.db = object()

    class BrokenRepo:
        sync_key = "config"
        pending_count = 1
        async def attach_db(self, db): ...
        async def flush_pending(self):
            raise RuntimeError("Atlas timeout")

    class HealthyRepo:
        sync_key = "audits"
        pending_count = 1
        flushed = False
        async def attach_db(self, db): ...
        async def flush_pending(self):
            self.flushed = True
            return 1

    healthy = HealthyRepo()
    coord.register(BrokenRepo())
    coord.register(healthy)
    counts = await coord.flush_pending_with_counts()
    assert healthy.flushed is True
    assert counts == {"audits": 1}
    assert "config" in (coord.last_flush_error or "")


@pytest.mark.asyncio
async def test_gemini_deadline_abort_does_not_penalize_all_models(app_container):
    """Hết tổng deadline không được đánh dấu cooldown oan cho các model còn lại."""
    with pytest.raises(asyncio.TimeoutError):
        await app_container.gemini_service.call_with_fallback(
            ["gemini-2.5-flash-lite", "gemini-2.5-flash"],
            [],
            system=None,
            thinking_level=None,
            web_search=False,
            deadline=time.monotonic() + 5.0,
        )
    assert app_container.model_cooldowns.cooldown_left("gemini-2.5-flash-lite") == 0
    assert app_container.model_cooldowns.cooldown_left("gemini-2.5-flash") == 0


def test_logic08_history_to_contents_and_chunk_text():
    """[LOGIC-08] history_to_contents luôn kết thúc bằng model & chunk_text luôn <= 2000 ký tự."""
    doc = {
        "messages": [
            {"role": "model", "text": "orphan"},
            {"role": "user", "text": "u1"},
            {"role": "user", "text": "u2"},
            {"role": "model", "text": "m1"},
            {"role": "user", "text": "dangling-user"},
        ]
    }
    contents = history_to_contents(doc)
    assert [c.role for c in contents] == ["user", "model"]
    assert contents[0].parts[0].text == "u1\n\nu2"

    code_text = "```python\n" + ("x" * 2500) + "\n```"
    chunks = chunk_text(code_text, limit=1998)
    assert len(chunks) >= 2
    assert all(len(c) <= 2000 for c in chunks)


@pytest.mark.asyncio
async def test_logic07_usage_stats_dirty_guard_and_restore(fake_db):
    """[LOGIC-07] UsageStats không xóa _dirty nếu total tăng trong lúc await, và khôi phục được counter sau restart."""
    stats = UsageStats()
    stats.attach_db(fake_db)
    stats.record("gemini-4-hydrogen", True, ["chat"])

    orig_update = stats.collection.update_one
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_update(*args, **kwargs):
        entered.set()
        await release.wait()
        return await orig_update(*args, **kwargs)

    stats.collection.update_one = slow_update
    task = asyncio.create_task(stats.flush_pending())
    await entered.wait()
    stats.record("gemini-4-hydrogen", True, ["chat"])
    release.set()
    await task
    assert stats.dirty is True

    stats.collection.update_one = orig_update
    await stats.flush_pending()
    assert stats.dirty is False

    restored = UsageStats()
    restored.attach_db(fake_db)
    assert await restored.restore_from_db() is True
    assert restored.total == 2


@pytest.mark.asyncio
async def test_logic09_watchdog_repurge_and_logic10_tos_double_click(app_container):
    """[LOGIC-09] Watchdog dọn lại khi RSS tăng sau 30s & [LOGIC-10] TosConsentView chống double-click + chặn blacklist."""
    now_t = [100.0]
    rss_bytes = [470 * 1024 * 1024]
    wd = MemoryWatchdog(
        reserve_bytes=1024,
        read_rss_bytes=lambda: rss_bytes[0],
        monotonic_fn=lambda: now_t[0],
        repurge_cooldown=30.0,
    )
    await wd.check_once()
    assert wd.state == "released_waiting_recovery"
    assert wd._emergency_count == 1

    now_t[0] = 110.0
    await wd.check_once()
    assert wd._emergency_count == 1

    now_t[0] = 135.0
    await wd.check_once()
    assert wd._emergency_count == 2

    # [LOGIC-10] TosConsentView chống double-click
    calls = 0

    class FakeLegal:
        active_tos_version = "v1.0"
        async def accept_current_tos(self, **_kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)

    view = TosConsentView(
        legal_service=FakeLegal(),  # type: ignore[arg-type]
        expected_user_id=123,
        active_version="v1.0",
    )
    inter1 = SimpleNamespace(
        user=SimpleNamespace(id=123, display_name="U"),
        response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
    )
    inter2 = SimpleNamespace(
        user=SimpleNamespace(id=123, display_name="U"),
        response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
    )
    await asyncio.gather(
        view.accept_button.callback(inter1),  # type: ignore[arg-type]
        view.accept_button.callback(inter2),  # type: ignore[arg-type]
    )
    assert calls == 1


@pytest.mark.asyncio
async def test_logic06_lifecycle_reload_keeps_commands_on_import_error():
    """[LOGIC-06] reload_command_modules không xóa cây lệnh nếu importlib.reload thất bại."""
    import importlib

    class FakeAudit:
        async def record(self, **_kwargs): ...

    ctrl = LifecycleController(audit_service=FakeAudit())  # type: ignore[arg-type]
    cleared = []
    fake_bot = SimpleNamespace(
        tree=SimpleNamespace(clear_commands=lambda **_kw: cleared.append(True)),
        container=SimpleNamespace(settings=SimpleNamespace(guild_id="")),
    )
    orig_reload = importlib.reload
    try:
        def boom(_mod):
            raise SyntaxError("broken module")
        importlib.reload = boom
        with pytest.raises(SyntaxError):
            await ctrl.reload_command_modules(fake_bot, actor="admin")
        assert cleared == []
    finally:
        importlib.reload = orig_reload


def test_sec05_static_tailwind_css_and_tightened_csp():
    """[SEC-05] 4 template dùng /static/css/tailwind.css cục bộ và CSP chỉ cho phép script-src 'self'."""
    from pathlib import Path
    from app.web.app import DASHBOARD_CSP

    assert "https://cdn.tailwindcss.com" not in DASHBOARD_CSP
    assert "script-src 'self';" in DASHBOARD_CSP

    root = Path(__file__).resolve().parents[1]
    css_file = root / "static" / "css" / "tailwind.css"
    assert css_file.is_file() and css_file.stat().st_size > 1000

    for rel in (
        "templates/dashboard.html",
        "templates/login.html",
        "templates/legal_page.html",
        "templates/temp_draft.html",
    ):
        html_src = (root / rel).read_text(encoding="utf-8")
        assert "cdn.tailwindcss.com" not in html_src
        assert "/static/css/tailwind.css" in html_src


@pytest.mark.asyncio
async def test_sec08_aead_encrypts_cf_tunnel_token_at_rest_and_reads_legacy_plaintext(
    app_container, fake_db, monkeypatch
):
    """[SEC-08] cf_tunnel_token được mã hóa AES-256-GCM (enc:v1:) khi lưu vào MongoDB và vẫn giải mã được plaintext cũ."""
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", "test-aead-encryption-key-32-chars-min")
    await app_container.sync_coordinator.attach_db(fake_db)

    secret_token = "eyJ-super-secret-tunnel-token-for-aead-test"
    await app_container.config_service.update_config(
        {"tunnel": {"cf_tunnel_enabled": True, "cf_tunnel_mode": "named", "cf_tunnel_token": secret_token}},
        updated_by="admin",
    )

    # Trong RAM giữ token đã giải mã để cloudflared dùng trực tiếp
    assert app_container.config_repo.tunnel_cfg()["cf_tunnel_token"] == secret_token

    # Trong MongoDB phải lưu ở dạng mã hóa enc:v1: (không chứa plaintext)
    raw_db_doc = await fake_db["bot_config"].find_one({"_id": "global"})
    assert raw_db_doc is not None
    stored_token = raw_db_doc["tunnel"]["cf_tunnel_token"]
    assert stored_token.startswith("enc:v1:")
    assert secret_token not in stored_token

    # Nạp lại từ DB vào repository mới -> giải mã về đúng plaintext
    from app.features.config.repository import ConfigRepository

    fresh_repo = ConfigRepository()
    await fresh_repo.attach_db(fake_db)
    assert fresh_repo.tunnel_cfg()["cf_tunnel_token"] == secret_token

    # Tương thích ngược với bản ghi plaintext cũ trong DB
    raw_db_doc["tunnel"]["cf_tunnel_token"] = "eyJ-legacy-plaintext-token"
    await fake_db["bot_config"].replace_one({"_id": "global"}, raw_db_doc, upsert=True)
    legacy_repo = ConfigRepository()
    await legacy_repo.attach_db(fake_db)
    assert legacy_repo.tunnel_cfg()["cf_tunnel_token"] == "eyJ-legacy-plaintext-token"


def test_sec09_nh3_sanitizer_blocks_mxss_and_pages_has_no_comment_regex():
    """[SEC-09] sanitize_legal_html dùng nh3 (HTML5) chặn mXSS/SVG/comment và pages.py không còn _strip_html_comments."""
    import app.web.pages as pages_mod
    from app.features.legal.sanitizer import sanitize_legal_html

    assert not hasattr(pages_mod, "_strip_html_comments")

    mxss_payload = (
        '<!-- comment --><svg><style><img src=x onerror=alert(1)></style></svg>'
        '<p style="color: #10b981; background: url(evil)">An toàn</p>'
        '<a href="https://kiwikiwi.dpdns.org/legal">Link</a>'
        '<a href="/\\evil.com">Bad</a>'
    )
    cleaned = sanitize_legal_html(mxss_payload)
    assert "<!--" not in cleaned
    assert "<svg" not in cleaned.lower()
    assert "onerror" not in cleaned.lower()
    assert "alert(" not in cleaned
    assert "url(evil)" not in cleaned
    assert "color: #10b981" in cleaned
    assert 'rel="noopener noreferrer"' in cleaned
    assert "/\\evil.com" not in cleaned


def test_sec12_dockerfile_pinned_supply_chain_and_sha256():
    """[SEC-12] Dockerfile bỏ --upgrade-strategy eager, pin cloudflared và verify SHA-256 cho wgcf + wireproxy."""
    from pathlib import Path

    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert "--upgrade-strategy eager" not in dockerfile
    assert "cloudflared:latest" not in dockerfile
    assert "sha256sum -c -" in dockerfile
    assert "WGCF_SHA256_AMD64=" in dockerfile
    assert "WIREPROXY_SHA256_AMD64=" in dockerfile

"""Kiểm thử toàn diện tích hợp Cloudflare Tunnel (cloudflared), khóa Inbound, Outbound Proxy và cgroup Watchdog."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.bot.client import AskBot
from app.core.cloudflare_tunnel import CloudflareTunnelService
from app.core.memory_watchdog import read_container_memory_bytes
from app.core.settings import AppSettings
from app.main import build_container, build_gemini_http_options
from app.web.app import create_dashboard_app


class FakeStreamReader:
    """Mô phỏng `asyncio.StreamReader` trả về từng dòng stderr của tiến trình `cloudflared`."""

    def __init__(self, lines: list[bytes]):
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        for line in lines:
            self._queue.put_nowait(line)
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._queue.put_nowait(b"")

    async def readline(self) -> bytes:
        return await self._queue.get()


class FakeSubprocess:
    """Mô phỏng tiến trình con bất đồng bộ `cloudflared` hỗ trợ `terminate`, `kill`, `wait` và `stderr`."""

    def __init__(self, pid: int, stderr_lines: list[bytes]):
        self.pid = pid
        self.returncode: int | None = None
        self.stderr = FakeStreamReader(stderr_lines)
        self.terminated = False
        self._wait_event = asyncio.Event()

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0
        self.stderr.close()
        self._wait_event.set()

    def kill(self) -> None:
        self.terminated = True
        self.returncode = -9
        self.stderr.close()
        self._wait_event.set()

    async def wait(self) -> int:
        await self._wait_event.wait()
        return self.returncode if self.returncode is not None else 0


def test_dockerfile_bundles_official_cloudflared_binary():
    """Xác minh Dockerfile sao chép binary cloudflared chính thức từ phiên bản cloudflare/cloudflared đã pin."""
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY --from=cloudflare/cloudflared:2026.11.2 /usr/local/bin/cloudflared /usr/local/bin/cloudflared" in dockerfile


def test_memory_watchdog_reads_cgroup_container_memory(tmp_path, monkeypatch):
    """MemoryWatchdog ưu tiên đọc tổng RAM container từ cgroup (gồm Python + cloudflared) trước khi fallback RSS."""
    fake_cgroup = tmp_path / "memory.current"
    fake_cgroup.write_text("412000000\n", encoding="utf-8")
    monkeypatch.setattr("app.core.memory_watchdog.CGROUP_MEMORY_PATHS", (str(fake_cgroup),))
    assert read_container_memory_bytes() == 412_000_000

    # Khi không có cgroup file -> tự fallback sang psutil Process RSS (> 0)
    monkeypatch.setattr("app.core.memory_watchdog.CGROUP_MEMORY_PATHS", (str(tmp_path / "missing"),))
    assert read_container_memory_bytes() > 0


@pytest.mark.asyncio
async def test_cloudflare_tunnel_service_named_quick_and_missing_binary():
    """Kiểm tra Named Tunnel CLI, Quick Tunnel bắt URL trycloudflare.com từ stderr, tắt an toàn và thiếu binary."""
    spawned_commands: list[tuple[str, ...]] = []
    spawned_envs: list[dict[str, str]] = []
    created_procs: list[FakeSubprocess] = []

    async def fake_spawn(*cmd, **kwargs):
        spawned_commands.append(cmd)
        spawned_envs.append(dict(kwargs.get("env") or {}))
        stderr_lines = (
            [
                b"INF Starting Quick Tunnel...\n",
                b"INF Your quick Tunnel has been created! Visit it at: https://kiwi-fast-demo.trycloudflare.com\n",
            ]
            if "--url" in cmd
            else [b"INF Registered tunnel connection\n"]
        )
        proc = FakeSubprocess(pid=4200 + len(created_procs), stderr_lines=stderr_lines)
        created_procs.append(proc)
        return proc

    service = CloudflareTunnelService(
        local_port=10000,
        outbound_proxy_url="http://127.0.0.1:40000",
        spawn_subprocess=fake_spawn,
        quick_url_wait_seconds=1.0,
    )

    # 1) Named Tunnel Mode (token cấp qua biến môi trường TUNNEL_TOKEN, không lộ trên argv)
    named_status = await service.apply_config({
        "cf_tunnel_enabled": True,
        "cf_tunnel_mode": "named",
        "cf_tunnel_token": "eyJ-test-token-123",
        "tunnel_only_inbound": False,
    })
    assert named_status["running"] is True
    assert named_status["mode"] == "named"
    assert named_status["pid"] == 4200
    assert named_status["outbound_mode"] == "proxy"
    assert spawned_commands[-1] == (
        "cloudflared",
        "tunnel",
        "--no-autoupdate",
        "--edge-ip-version",
        "auto",
        "run",
    )
    assert "--token" not in spawned_commands[-1]
    assert spawned_envs[-1]["TUNNEL_TOKEN"] == "eyJ-test-token-123"

    # 2) Hot-reload sang Quick Tunnel Mode -> tự tắt tiến trình cũ và bắt URL trycloudflare.com
    quick_status = await service.apply_config({
        "cf_tunnel_enabled": True,
        "cf_tunnel_mode": "quick",
        "cf_tunnel_token": "",
        "tunnel_only_inbound": False,
    })
    assert created_procs[0].terminated is True
    assert quick_status["running"] is True
    assert quick_status["mode"] == "quick"
    assert quick_status["public_url"] == "https://kiwi-fast-demo.trycloudflare.com"
    assert spawned_commands[-1] == (
        "cloudflared",
        "tunnel",
        "--no-autoupdate",
        "--url",
        "http://127.0.0.1:10000",
    )

    # 3) Dừng an toàn
    stopped = await service.stop()
    assert created_procs[1].terminated is True
    assert stopped["running"] is False
    assert stopped["public_url"] == ""

    # 4) Xử lý thiếu binary không làm crash ứng dụng
    async def missing_spawn(*_cmd, **_kwargs):
        raise FileNotFoundError("cloudflared")

    missing_service = CloudflareTunnelService(spawn_subprocess=missing_spawn)
    err_status = await missing_service.apply_config({
        "cf_tunnel_enabled": True,
        "cf_tunnel_mode": "quick",
        "cf_tunnel_token": "",
        "tunnel_only_inbound": False,
    })
    assert err_status["running"] is False
    assert err_status["last_error"] is not None
    assert "cloudflared" in err_status["last_error"]


def test_outbound_proxy_url_propagates_to_gemini_and_discord_bot(fake_gemini):
    """OUTBOUND_PROXY_URL được truyền vào Gemini HttpOptions và discord.Client mà vẫn giữ MongoDB trực tiếp."""
    settings = AppSettings(
        discord_token="test-token",
        gemini_api_key="test-key",
        session_secret="test-secret",
        outbound_proxy_url="http://127.0.0.1:40000",
    )
    http_opts = build_gemini_http_options(settings)
    assert http_opts is not None
    assert http_opts.client_args["proxy"] == "http://127.0.0.1:40000"
    assert http_opts.client_args["limits"].max_keepalive_connections > 0
    assert http_opts.async_client_args["proxy"] == "http://127.0.0.1:40000"
    assert http_opts.async_client_args["limits"].max_keepalive_connections > 0
    assert http_opts.async_client_args["transport"] is not None

    container = build_container(settings, gemini_client=fake_gemini, reserve_buffer_bytes=16 * 1024)
    bot = AskBot(container)
    assert bot.http.proxy == "http://127.0.0.1:40000"
    assert container.cloudflare_tunnel.status_snapshot()["outbound_mode"] == "proxy"


def test_gemini_ai_gateway_http_options_include_optional_cloudflare_token():
    settings = AppSettings(
        discord_token="test-token",
        gemini_api_key="test-key",
        gemini_base_url="https://gateway.ai.cloudflare.com/v1/account/default/google-ai-studio",
        cf_aig_token="gateway-secret",
        outbound_proxy_url="socks5h://127.0.0.1:40000",
    )
    options = build_gemini_http_options(settings, proxy_url="")
    assert options.base_url == settings.gemini_base_url
    assert options.headers == {
        "cf-aig-authorization": "Bearer gateway-secret",
        "cf-aig-max-attempts": "1",
    }
    assert options.async_client_args["proxy"] is None
    assert options.retry_options.attempts == 1

    no_token = AppSettings(
        discord_token="test-token",
        gemini_api_key="test-key",
        gemini_base_url=settings.gemini_base_url,
    )
    no_token_options = build_gemini_http_options(no_token, proxy_url="")
    assert no_token_options.base_url == settings.gemini_base_url
    assert no_token_options.headers == {"cf-aig-max-attempts": "1"}


@pytest.mark.asyncio
async def test_tunnel_api_hot_reload_token_masking_audit_and_inbound_lock(fake_db, fake_gemini, fake_bot, monkeypatch):
    """Kiểm thử API PUT /api/config/tunnel, ẩn token, ghi Audit Log và middleware chặn truy cập trực tiếp."""
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", "tunnel-api-fixture-config-key")
    spawned: list[tuple[str, ...]] = []

    async def fake_spawn(*cmd, **_kwargs):
        spawned.append(cmd)
        lines = (
            [b"INF https://hot-reload-check.trycloudflare.com\n"]
            if "--url" in cmd
            else [b"INF Connected to Cloudflare Edge\n"]
        )
        return FakeSubprocess(pid=5100 + len(spawned), stderr_lines=lines)

    settings = AppSettings(
        discord_token="test-token",
        gemini_api_key="test-key",
        session_secret="test-secret-for-tunnel-tests",
        port=10000,
    )
    tunnel_service = CloudflareTunnelService(
        local_port=10000,
        spawn_subprocess=fake_spawn,
        quick_url_wait_seconds=1.0,
    )
    container = build_container(
        settings,
        gemini_client=fake_gemini,
        reserve_buffer_bytes=16 * 1024,
        cloudflare_tunnel=tunnel_service,
    )
    await container.sync_coordinator.attach_db(fake_db)
    await container.session_repo.attach_db(fake_db)
    await container.model_registry.refresh()
    await container.auth_service.create_user("admin", "AdminPass123!", role="admin")
    await container.auth_service.create_user("operator1", "OperPass123!", role="operator")

    web_app = create_dashboard_app(container, get_bot=lambda: fake_bot)
    with TestClient(web_app) as client:
        # Operator bị chặn 403 khi chỉnh Tunnel
        client.post("/auth/login", json={"username": "operator1", "password": "OperPass123!"})
        assert client.put(
            "/api/config/tunnel",
            json={"cf_tunnel_enabled": True, "cf_tunnel_mode": "quick", "tunnel_only_inbound": False},
        ).status_code == 403

        # Admin đăng nhập và kiểm tra giao diện thẻ Cloudflare Tunnel (2 nút xếp dọc + trạng thái tắt ban đầu + không rò comment HTML)
        client.post("/auth/login", json={"username": "admin", "password": "AdminPass123!"})
        dash = client.get("/dashboard")
        assert dash.status_code == 200
        assert 'id="cf-tunnel-mode"' in dash.text
        assert 'id="cf-tunnel-token"' in dash.text
        assert 'id="btn-toggle-tunnel"' in dash.text
        assert 'data-tunnel-active="false"' in dash.text
        assert "bg-emerald-600" in dash.text
        assert 'id="btn-save-tunnel"' in dash.text
        assert "Bật Tunnel" in dash.text
        assert "Cập nhật Tunnel" in dash.text
        assert "Origin nội bộ:" not in dash.text
        assert "<!--" not in dash.text

        # Bật Named Tunnel -> lưu token trong MongoDB nhưng ẩn trong API response & Audit Log
        secret_token = "eyJ-super-secret-cf-token-xyz"
        named_res = client.put(
            "/api/config/tunnel",
            json={
                "cf_tunnel_enabled": True,
                "cf_tunnel_mode": "named",
                "cf_tunnel_token": secret_token,
                "tunnel_only_inbound": False,
            },
        )
        assert named_res.status_code == 200
        named_json = named_res.json()
        assert "cf_tunnel_token" not in named_json["config"]["tunnel"]
        assert named_json["config"]["tunnel"]["has_cf_tunnel_token"] is True
        assert named_json["config"]["tunnel"]["cf_tunnel_has_token"] is True
        assert named_json["cloudflare_tunnel"]["running"] is True
        assert container.config_repo.tunnel_cfg()["cf_tunnel_token"] == secret_token

        # Sau khi Tunnel chạy, trạng thái hiện trên dashboard được lấy từ JSON API.
        dash_running = client.get("/dashboard")
        assert dash_running.status_code == 200
        assert 'id="btn-toggle-tunnel"' in dash_running.text
        assert client.get("/api/tunnel/status").json()["running"] is True

        # Kiểm tra /api/status xuất đầy đủ telemetry cloudflare_tunnel
        st_res = client.get("/api/status")
        assert st_res.status_code == 200
        assert st_res.json()["cloudflare_tunnel"]["running"] is True
        assert st_res.json()["cloudflare_tunnel"]["mode"] == "named"

        # Hot-reload sang Quick Tunnel + bật khóa Chỉ nhận truy cập qua Cloudflare Tunnel
        lock_res = client.put(
            "/api/config/tunnel",
            json={
                "cf_tunnel_enabled": True,
                "cf_tunnel_mode": "quick",
                "tunnel_only_inbound": True,
            },
        )
        assert lock_res.status_code == 200
        assert lock_res.json()["cloudflare_tunnel"]["public_url"] == "https://hot-reload-check.trycloudflare.com"

        # Truy cập trực tiếp KHÔNG có header Cloudflare -> bị chặn 403
        assert client.get("/api/status").status_code == 403
        assert client.get("/dashboard").status_code == 403

        # Endpoint /health luôn mở cho health check nội bộ của Northflank
        assert client.get("/health").status_code == 200

        # Truy cập qua Cloudflare Edge phải có đồng thời cả Cf-Ray VÀ CF-Connecting-IP -> gửi lẻ bị chặn 403
        assert client.get("/api/status", headers={"Cf-Ray": "89ab123456-SIN"}).status_code == 403
        assert client.get("/api/status", headers={"CF-Connecting-IP": "203.0.113.10"}).status_code == 403
        assert (
            client.get(
                "/api/status",
                headers={"Cf-Ray": "89ab123456-SIN", "CF-Connecting-IP": "203.0.113.10"},
            ).status_code
            == 200
        )

        # Kiểm tra Audit Log đã ghi lại thay đổi section="tunnel" mà KHÔNG lộ token nguyên bản
        audit_res = client.get(
            "/api/audit-logs?section=tunnel",
            headers={"Cf-Ray": "89ab123456-SIN", "CF-Connecting-IP": "203.0.113.10"},
        )
        assert audit_res.status_code == 200
        audit_items = audit_res.json()["items"]
        assert len(audit_items) >= 2
        assert secret_token not in str(audit_items)


@pytest.mark.asyncio
async def test_tunnel_boot_preconfiguration_from_env_vars(fake_db, fake_gemini, monkeypatch):
    """Kiểm tra nạp sẵn Cloudflare Tunnel từ env (CF_TUNNEL_TOKEN / CLOUDFLARE_TUNNEL_TOKEN, CF_TUNNEL_MODE, CF_TUNNEL_ONLY, TRUST_PROXY_HEADERS)."""
    from app.core.settings import build_default_config

    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", "tunnel-boot-fixture-config-key")
    from app.features.config.repository import ConfigRepository

    # 1) Dùng CF_TUNNEL_TOKEN + CF_TUNNEL_MODE=named + CF_TUNNEL_ONLY=true + TRUST_PROXY_HEADERS=true
    monkeypatch.setenv("CF_TUNNEL_TOKEN", "eyJ-env-primary-token-123456")
    monkeypatch.delenv("CLOUDFLARE_TUNNEL_TOKEN", raising=False)
    monkeypatch.setenv("CF_TUNNEL_MODE", "named")
    monkeypatch.setenv("CF_TUNNEL_ONLY", "true")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")

    cfg_default = build_default_config()
    assert cfg_default["tunnel"] == {
        "cf_tunnel_enabled": True,
        "cf_tunnel_mode": "named",
        "cf_tunnel_token": "eyJ-env-primary-token-123456",
        "tunnel_only_inbound": True,
        "proxy_headers": True,
        "warp_outbound_enabled": True,
    }

    # 2) Khi MongoDB đã có `bot_config` nhưng chưa lưu token -> attach_db tự nạp từ CLOUDFLARE_TUNNEL_TOKEN
    monkeypatch.delenv("CF_TUNNEL_TOKEN", raising=False)
    monkeypatch.setenv("CLOUDFLARE_TUNNEL_TOKEN", "eyJ-env-alias-token-789012")
    await fake_db["bot_config"].replace_one(
        {"_id": "global"},
        {
            "_id": "global",
            "tunnel": {
                "cf_tunnel_enabled": False,
                "cf_tunnel_mode": "named",
                "cf_tunnel_token": "",
                "tunnel_only_inbound": False,
                "proxy_headers": False,
            },
        },
        upsert=True,
    )
    repo = ConfigRepository()
    await repo.attach_db(fake_db)
    assert repo.tunnel_cfg()["cf_tunnel_token"] == "eyJ-env-alias-token-789012"
    assert repo.tunnel_cfg()["cf_tunnel_enabled"] is True
    assert repo.tunnel_cfg()["tunnel_only_inbound"] is True
    assert repo.tunnel_cfg()["proxy_headers"] is True

    # 3) Khi MongoDB ĐÃ có token đã lưu -> KHÔNG bị biến môi trường ghi đè
    monkeypatch.setenv("CF_TUNNEL_TOKEN", "eyJ-env-should-not-overwrite")
    await fake_db["bot_config"].replace_one(
        {"_id": "global"},
        {
            "_id": "global",
            "tunnel": {
                "cf_tunnel_enabled": False,
                "cf_tunnel_mode": "named",
                "cf_tunnel_token": "eyJ-db-saved-token-wins",
                "tunnel_only_inbound": False,
                "proxy_headers": False,
            },
        },
        upsert=True,
    )
    repo2 = ConfigRepository()
    await repo2.attach_db(fake_db)
    assert repo2.tunnel_cfg()["cf_tunnel_token"] == "eyJ-db-saved-token-wins"
    assert repo2.tunnel_cfg()["cf_tunnel_enabled"] is False


@pytest.mark.asyncio
async def test_tunnel_deferred_update_202_real_verification_and_error_state(fake_db, fake_gemini, fake_bot, monkeypatch):
    """POST /api/tunnel/update trả HTTP 202 (restarting), trì hoãn khởi chạy cloudflared, và GET /api/tunnel/status phản ánh đúng connected/error."""
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", "tunnel-deferred-fixture-config-key")
    import time

    spawned_calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
    scenario = {"mode": "ok"}

    async def fake_spawn(*cmd, **kwargs):
        env = dict(kwargs.get("env") or {})
        spawned_calls.append((cmd, env))
        if scenario["mode"] == "ok":
            return FakeSubprocess(
                pid=7200 + len(spawned_calls),
                stderr_lines=[b"INF Registered tunnel connection connIndex=0 location=SIN\n"],
            )
        proc = FakeSubprocess(
            pid=7300 + len(spawned_calls),
            stderr_lines=[b"ERR Unauthorized tunnel token eyJ-SECRET-SHOULD-NOT-LEAK-999\n"],
        )
        proc.returncode = 1
        proc.stderr.close()
        proc._wait_event.set()
        return proc

    settings = AppSettings(
        discord_token="test-token",
        gemini_api_key="test-key",
        session_secret="test-secret-deferred-tunnel-202-0123456789",
    )
    tunnel_service = CloudflareTunnelService(
        local_port=10000,
        spawn_subprocess=fake_spawn,
        restart_delay_seconds=0.15,
        edge_connect_wait_seconds=1.5,
    )
    container = build_container(
        settings,
        gemini_client=fake_gemini,
        reserve_buffer_bytes=16 * 1024,
        cloudflare_tunnel=tunnel_service,
    )
    await container.sync_coordinator.attach_db(fake_db)
    await container.session_repo.attach_db(fake_db)
    await container.auth_service.create_user("admin", "AdminPass123!", role="admin")
    await container.auth_service.create_user("operator1", "OperPass123!", role="operator")

    web_app = create_dashboard_app(container, get_bot=lambda: fake_bot)
    with TestClient(web_app) as client:
        # 1) RBAC: chưa đăng nhập -> 401; operator -> 403 trên POST /api/tunnel/update
        assert client.post("/api/tunnel/update", json={"cf_tunnel_enabled": True, "cf_tunnel_mode": "quick"}).status_code == 401
        assert client.get("/api/tunnel/status").status_code == 401

        client.post("/auth/login", json={"username": "operator1", "password": "OperPass123!"})
        assert client.post("/api/tunnel/update", json={"cf_tunnel_enabled": True, "cf_tunnel_mode": "quick"}).status_code == 403
        assert client.get("/api/tunnel/status").status_code == 200

        # 2) Admin: POST /api/tunnel/update -> HTTP 202 Accepted ngay lập tức với status="restarting", chưa spawn cloudflared ngay
        client.post("/auth/login", json={"username": "admin", "password": "AdminPass123!"})
        secret_token = "eyJhIjoiZGVmZXJyZWQtdGVzdCIsInQiOiJ0dW5uZWwiLCJzIjoic2VjcmV0In0="
        res_202 = client.post(
            "/api/tunnel/update",
            json={
                "cf_tunnel_enabled": True,
                "cf_tunnel_mode": "named",
                "cf_tunnel_token": secret_token,
                "tunnel_only_inbound": False,
                "proxy_headers": True,
            },
        )
        assert res_202.status_code == 202
        body_202 = res_202.json()
        assert body_202["ok"] is True
        assert body_202["status"] == "restarting"
        assert body_202["cloudflare_tunnel"]["status"] == "restarting"
        assert secret_token not in res_202.text
        assert body_202["config"]["tunnel"]["has_cf_tunnel_token"] is True

        # 3) Poll GET /api/tunnel/status cho tới khi chuyển thật sang connected
        final_ok = None
        for _ in range(25):
            st = client.get("/api/tunnel/status").json()
            if st["status"] != "restarting":
                final_ok = st
                break
            time.sleep(0.05)
        assert final_ok is not None
        assert final_ok["status"] == "connected"
        assert final_ok["running"] is True
        assert final_ok["edge_connected"] is True
        assert secret_token not in str(final_ok)

        # Kiểm tra TUNNEL_TOKEN chỉ truyền qua env, tuyệt đối không xuất hiện trong CLI argv
        assert len(spawned_calls) == 1
        cmd_ok, env_ok = spawned_calls[0]
        assert secret_token not in " ".join(cmd_ok)
        assert env_ok.get("TUNNEL_TOKEN") == secret_token

        # Kiểm tra Audit Log đã ghi lại thao tác cập nhật
        audit_items = client.get("/api/audit-logs?section=tunnel").json()["items"]
        assert len(audit_items) >= 1

        # 4) Khi cloudflared thoát lỗi sớm -> GET /api/tunnel/status trả status="error" kèm thông điệp đã che bí mật
        scenario["mode"] = "fail"
        res_fail = client.post(
            "/api/tunnel/update",
            json={
                "cf_tunnel_enabled": True,
                "cf_tunnel_mode": "named",
                "tunnel_only_inbound": False,
                "proxy_headers": True,
            },
        )
        assert res_fail.status_code == 202

        final_err = None
        for _ in range(25):
            st = client.get("/api/tunnel/status").json()
            if st["status"] != "restarting":
                final_err = st
                break
            time.sleep(0.05)
        assert final_err is not None
        assert final_err["status"] == "error"
        assert final_err["last_error"] is not None
        assert "eyJ-SECRET-SHOULD-NOT-LEAK-999" not in final_err["last_error"]

        # 5) Dashboard HTML có nút spinner xác minh và 0 HTML comments
        dash_html = client.get("/dashboard").text
        assert 'id="btn-save-tunnel-spinner"' in dash_html
        assert 'id="btn-save-tunnel-label"' in dash_html
        assert "<!--" not in dash_html


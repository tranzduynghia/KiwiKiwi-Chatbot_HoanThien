"""Hồi quy projection Pha 1C qua router thật, transport nội bộ và dịch vụ mạng giả."""
from __future__ import annotations

import copy
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.features.auth import dependencies as auth_dependencies
from app.features.auth import router as auth_router
from app.features.auth.dependencies import SESSION_COOKIE_NAME, STEP_UP_COOKIE_NAME
from app.features.auth.step_up import StepUpStore
from app.web.app import create_dashboard_app


PASSWORD = "DummyPhase1c123!"
MODEL = "gemini-phase-1c-fixture"
NETWORK_NOTE = "network-fixture-phase-1c"
LOCK = "/api/auth/step-up/lock"
LOCKED = {"ok": False, "code": "LOCKED", "locked": True}
TOKENS = ("dummy-tunnel-token-nested", "dummy-tunnel-token-legacy", "dummy-password-hash")
INTERNAL = ("legal-welcome-fixture", "legal-update-fixture", "legal-label-fixture",
            "legal-internal-fixture", "settings-internal-fixture", "root-internal-fixture")
SECTIONS = {
    "ask": {"ask", "session"},
    "prompt": {"system_prompt", "ocr_instruction", "append_current_date"},
    "models": {"models"},
    "status": {"presence", "tunnel", "warp", "cf_tunnel_mode", "cf_tunnel_enabled",
               "warp_outbound_enabled", "tunnel_only_inbound", "proxy_headers"},
}
TUNNEL_FIELDS = {"cf_tunnel_mode", "cf_tunnel_enabled", "warp_outbound_enabled", "tunnel_only_inbound", "proxy_headers"}
PUBLIC_LEGAL = {"active_tos_version": "fixture-v1", "tos_updated_at": "2026-01-05T00:00:00+00:00"}

MUTATIONS = (
    pytest.param("ask", "PUT", "/api/config/ask", {"ask": {"user_cooldown": 9}, "session": {}}, 200, id="ask"),
    pytest.param("prompt", "PUT", "/api/config/prompt", {
        "system_prompt": "prompt-fixture-updated", "ocr_instruction": "ocr-fixture-updated", "append_current_date": False,
    }, 200, id="prompt"),
    pytest.param("models", "PUT", "/api/config/models", {
        "default_text_model": MODEL, "auto_model_chain": [MODEL], "extra_models": [MODEL],
    }, 200, id="models-put"),
    pytest.param("status", "PUT", "/api/config/presence", {"status": "idle"}, 200, id="presence"),
    pytest.param("status", "PUT", "/api/config/tunnel", {"cf_tunnel_enabled": False}, 200, id="tunnel-put"),
    pytest.param("status", "POST", "/api/tunnel/update", {"cf_tunnel_enabled": False}, 202, id="tunnel-deferred"),
    pytest.param("status", "PUT", "/api/config/warp", {"warp_outbound_enabled": True}, 200, id="warp-put"),
    pytest.param("status", "POST", "/api/warp/start", {}, 200, id="warp-start"),
    pytest.param("status", "POST", "/api/warp/update", {}, 200, id="warp-update"),
    pytest.param("status", "POST", "/api/warp/stop", {}, 200, id="warp-stop"),
)
MUTATION_PARAMS = "section,method,path,payload,success_code"


@pytest.fixture
def phase_1c(app_container, fake_bot, fake_gemini, fake_db, monkeypatch):
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", "phase1c-fixture-config-key")
    now = [1_800_000_000.0]
    clock = SimpleNamespace(time=lambda: now[0])
    monkeypatch.setattr(auth_dependencies, "time", clock)
    monkeypatch.setattr(auth_router, "time", clock)
    auth = app_container.auth_deps
    grants = StepUpStore(clock=clock.time)
    monkeypatch.setattr(auth, "_step_up_store", grants)
    renew = Mock(wraps=grants.renew)
    monkeypatch.setattr(grants, "renew", renew)

    repo = app_container.config_repo
    cfg = copy.deepcopy(repo.current_config)
    cfg.update({
        "system_prompt": "prompt-fixture-original", "ocr_instruction": "ocr-fixture-original",
        "append_current_date": True, "internal_metadata": INTERNAL[-1],
        "updated_at": "2026-01-05T00:00:00+00:00", "updated_by": "fixture-admin",
        "warp": {"diagnostic": NETWORK_NOTE},
        "cf_tunnel_mode": "quick", "cf_tunnel_enabled": False, "cf_tunnel_token": TOKENS[1],
        "warp_outbound_enabled": True, "tunnel_only_inbound": False, "proxy_headers": False,
        "security": {"locked_sections": [], "step_up_cooldown_sec": 60,
                     "presence_interval_sec": 137, "private_metadata": INTERNAL[4]},
        "legal": {**PUBLIC_LEGAL, "discord_tos_welcome_template": INTERNAL[0],
                  "discord_tos_update_template": INTERNAL[1], "discord_tos_button_label": INTERNAL[2],
                  "internal_metadata": INTERNAL[3]},
    })
    cfg["tunnel"].update({"cf_tunnel_token": TOKENS[0], "cf_tunnel_enabled": False, "cf_tunnel_mode": "named"})
    cfg["models"].update({"default_text_model": MODEL, "auto_model_chain": [MODEL], "extra_models": [MODEL]})
    cfg["ask"]["password_hash"] = TOKENS[2]
    cfg["presence"]["status"] = "online"
    repo.apply_external_config(cfg)

    async def find_user(username):
        if username in {"admin", "operator"}:
            return {"username": username, "role": username, "session_version": "v"}
        return None

    async def verify_password(username, password):
        return username in {"admin", "operator"} and password == PASSWORD

    tunnel = app_container.cloudflare_tunnel
    warp = app_container.warp_proxy
    registry = app_container.model_registry
    listed = AsyncMock(wraps=fake_gemini.aio.models.list)
    snapshots = AsyncMock(wraps=registry.build_snapshot)
    monkeypatch.setattr(fake_gemini.aio.models, "list", listed)
    monkeypatch.setattr(registry, "build_snapshot", snapshots)
    telemetry = {"active": True, "diagnostic": NETWORK_NOTE}
    network = {
        "tunnel_apply": AsyncMock(return_value=telemetry),
        "tunnel_deferred": Mock(return_value=telemetry),
        "warp_put": AsyncMock(return_value=telemetry),
        "warp_start_update": AsyncMock(return_value=telemetry),
        "warp_stop": AsyncMock(return_value=telemetry),
    }
    monkeypatch.setattr(tunnel, "apply_config", network["tunnel_apply"])
    monkeypatch.setattr(tunnel, "schedule_apply_config", network["tunnel_deferred"])
    monkeypatch.setattr(tunnel, "status_snapshot", lambda: telemetry)
    monkeypatch.setattr(warp, "set_enabled", network["warp_put"])
    monkeypatch.setattr(warp, "start_and_connect", network["warp_start_update"])
    monkeypatch.setattr(warp, "stop_and_disconnect", network["warp_stop"])
    monkeypatch.setattr(warp, "refresh_status", AsyncMock())
    monkeypatch.setattr(app_container.user_repo, "find_by_username", find_user)
    monkeypatch.setattr(app_container.auth_service, "verify_user_password", verify_password)
    web = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    def client(role=None):
        cookies = {}
        if role:
            cookies[SESSION_COOKIE_NAME] = auth.signer.encode({
                "auth_type": "password", "username": role, "session_version": "v", "session_id": f"sid-{role}",
            })
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="https://dash.test", cookies=cookies)

    def set_locks(*sections):
        repo.current_config["security"]["locked_sections"] = list(sections)

    async def attach_tunnel_storage(path):
        if path in {"/api/config/tunnel", "/api/tunnel/update"}:
            await fake_db["bot_config"].replace_one(
                {"_id": "global"}, repo._encrypt_doc_for_db(repo.current_config), upsert=True,
            )
            await repo.attach_db(fake_db)

    return SimpleNamespace(client=client, repo=repo, set_locks=set_locks, now=now, renew=renew,
                           network=network, listed=listed, snapshots=snapshots, container=app_container, bot=fake_bot,
                           attach_tunnel_storage=attach_tunnel_storage)


async def _grant(client):
    response = await client.post("/api/auth/step-up/password", json={"password": PASSWORD})
    assert response.status_code == 200
    assert STEP_UP_COOKIE_NAME in client.cookies


async def _assert_revoked(client):
    response = await client.get("/api/auth/step-up/status")
    assert response.status_code == 200 and response.json()["unlocked"] is False


def _assert_projection(response, omitted, persisted):
    body = response.json()
    assert set(body["locked_sections_omitted"]) == set(omitted)
    config = body["config"]
    for section, fields in SECTIONS.items():
        visible = set() if section in omitted else fields & persisted.keys()
        assert config.keys() & fields == visible
    assert config["updated_at"] == persisted["updated_at"]
    assert config["updated_by"] == persisted["updated_by"]
    assert config["legal"] == PUBLIC_LEGAL
    assert "security" not in config and "internal_metadata" not in config
    assert all(value not in response.text for value in TOKENS + INTERNAL)
    assert all(key not in config for key in ("cf_tunnel_token", "has_cf_tunnel_token", "cf_tunnel_has_token"))
    if "tunnel" in config:
        assert config["tunnel"]["has_cf_tunnel_token"] is True
        assert config["tunnel"]["cf_tunnel_has_token"] is True
    else:
        assert NETWORK_NOTE not in response.text
    if "models_runtime" in body:
        if "models" in omitted:
            assert body["models_runtime"] == {}
        else:
            assert body["models_runtime"]["auto_chain"][0] == MODEL


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["operator", "admin"])
@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize("granted", [False, True])
async def test_get_projection_and_no_slide(phase_1c, role, locked, granted):
    if locked:
        phase_1c.set_locks(*SECTIONS)
    async with phase_1c.client(role) as client:
        if granted:
            await _grant(client)
            phase_1c.now[0] += 40
        response = await client.get("/api/config")
        assert response.status_code == 200
        omitted = set(SECTIONS) if locked and not granted else set()
        _assert_projection(response, omitted, phase_1c.repo.current_config)
        assert "x-step-up-expires-in" not in response.headers
        assert "set-cookie" not in response.headers
        phase_1c.renew.assert_not_called()
        if omitted:
            phase_1c.snapshots.assert_not_awaited()
        else:
            phase_1c.snapshots.assert_awaited_once()
        phase_1c.listed.assert_not_awaited()


@pytest.mark.asyncio
async def test_settings_hard_gate_does_not_remove_bootstrap(phase_1c):
    phase_1c.set_locks("models", "status")
    async with phase_1c.client() as anon, phase_1c.client("operator") as operator:
        assert (await anon.get("/api/config")).status_code == 401
        assert (await anon.get("/api/dashboard-settings")).status_code == 401
        locked = await operator.get("/api/dashboard-settings")
        assert locked.status_code == 403 and locked.json() == LOCKED
        page = await operator.get("/dashboard")
        assert page.status_code == 200
        assert 'id="dashboard-bootstrap"' not in page.text
        bootstrap = await operator.get("/api/dashboard-bootstrap")
        assert bootstrap.status_code == 200
        data = bootstrap.json()
        assert data["locked_sections"] == ["models", "status"] and data["step_up_timeout_seconds"] == 60
        assert "presence_interval_sec" not in data
        await _grant(operator)
        settings = await operator.get("/api/dashboard-settings")
        assert settings.status_code == 200
        assert settings.json()["presence_interval_sec"] == 137
        assert settings.json()["can_manage"] is False


@pytest.mark.asyncio
async def test_settings_save_returns_only_receipt_if_step_up_revoked(phase_1c, monkeypatch):
    path = "/api/dashboard-settings"
    payload = {"locked_sections": ["models"], "presence_interval_sec": 150}
    service = phase_1c.container.config_service
    save = service.update_config
    async with phase_1c.client("admin") as client, phase_1c.client("admin") as peer:
        locked = await client.put(path, json=payload)
        assert locked.status_code == 403 and locked.json() == LOCKED
        assert phase_1c.repo.current_config["security"]["presence_interval_sec"] == 137
        await _grant(client)
        response = await client.put(path, json=payload)
        assert response.status_code == 200 and response.json()["presence_interval_sec"] == 150

        async def save_then_revoke(*args, **kwargs):
            updated = await save(*args, **kwargs)
            assert (await peer.post(LOCK)).status_code == 200
            return updated

        monkeypatch.setattr(service, "update_config", save_then_revoke)
        response = await client.put(path, json={**payload, "presence_interval_sec": 151})
        assert response.status_code == 200 and response.json()["ok"] is True
        assert set(response.json()) == {"ok", "applied_presence_live", "sync"}
        assert phase_1c.repo.current_config["security"]["presence_interval_sec"] == 151
        await _assert_revoked(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(MUTATION_PARAMS, MUTATIONS)
@pytest.mark.parametrize("granted", [False, True])
async def test_mutations_share_get_projection(phase_1c, section, method, path, payload, success_code, granted):
    requested = set(SECTIONS) if granted else set(SECTIONS) - {section}
    phase_1c.set_locks(*requested)
    await phase_1c.attach_tunnel_storage(path)
    role = "operator" if path.endswith("/presence") else "admin"
    async with phase_1c.client(role) as client:
        if granted:
            await _grant(client)
        response = await client.request(method, path, json=payload)
        assert response.status_code == success_code and response.json()["ok"] is True
        persisted = phase_1c.repo.current_config
        omitted = set() if granted else requested
        _assert_projection(response, omitted, persisted)
        readback = await client.get("/api/config")
        assert readback.status_code == 200
        assert readback.json()["config"] == response.json()["config"]
        body = response.json()
        if section == "models":
            assert body["models_runtime"]["auto_chain"][0] == MODEL
        elif path.endswith("/presence"):
            assert body["bot_status"] == "idle" and body["maintenance_mode"] is False
        elif section == "status":
            assert body["cloudflare_tunnel"]["diagnostic"] == NETWORK_NOTE
            assert TUNNEL_FIELDS <= body["config"]["tunnel"].keys()
            if success_code == 202:
                assert body["status"] == "restarting"
        phase_1c.listed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(MUTATION_PARAMS, MUTATIONS)
async def test_config_mutations_reject_before_changes(phase_1c, section, method, path, payload, success_code):
    phase_1c.set_locks(section)
    before = copy.deepcopy(phase_1c.repo.current_config)
    pending = phase_1c.repo.pending_count
    async with phase_1c.client() as anon, phase_1c.client("admin") as admin, phase_1c.client("operator") as operator:
        assert (await anon.request(method, path, json=payload)).status_code == 401
        locked = await admin.request(method, path, json=payload)
        assert locked.status_code == 403 and locked.json() == LOCKED
        if path.endswith("/presence"):
            operator_response = await operator.request(method, path, json=payload)
            assert operator_response.status_code == 403 and operator_response.json() == LOCKED
        else:
            await _grant(operator)
            operator_response = await operator.request(method, path, json=payload)
            assert operator_response.status_code == 403
            assert operator_response.json() == {"ok": False, "code": "FORBIDDEN"}
        assert phase_1c.repo.current_config == before and phase_1c.repo.pending_count == pending
        assert phase_1c.bot.presence_updates == []
        for hook in phase_1c.network.values():
            hook.assert_not_called()
        phase_1c.listed.assert_not_awaited()
        phase_1c.snapshots.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action,section,other", [("refresh", "models", "status"), ("clear-cooldowns", "status", "models")])
@pytest.mark.parametrize("role", [None, "operator", "admin"])
@pytest.mark.parametrize("locked,granted", [(False, False), (True, False), (True, True)])
async def test_model_actions_gate_target_section_before_effect(phase_1c, action, section, other, role, locked, granted):
    target_locks = (other, section) if locked else (other,)
    phase_1c.set_locks(*target_locks)
    tracker = phase_1c.container.model_cooldowns
    tracker.mark_failure(MODEL, TimeoutError())
    before = copy.deepcopy(phase_1c.repo.current_config)
    async with phase_1c.client(role) as client:
        if granted and role:
            await _grant(client)
        response = await client.post(f"/api/models/{action}")
        if role is None:
            assert response.status_code == 401
        elif locked and not granted:
            assert response.status_code == 403 and response.json() == LOCKED
        else:
            assert response.status_code == 200 and response.json()["ok"] is True
        if response.status_code == 200 and action == "refresh":
            phase_1c.listed.assert_awaited_once()
            phase_1c.snapshots.assert_awaited_once()
            assert response.json()["models"]["auto_chain"][0] == MODEL
        else:
            phase_1c.listed.assert_not_awaited()
            phase_1c.snapshots.assert_not_awaited()
        if response.status_code == 200 and action == "clear-cooldowns":
            assert response.json()["cleared"] == 1 and tracker.cooldown_left(MODEL) == 0
        else:
            assert tracker.cooldown_left(MODEL) > 0
        assert phase_1c.repo.current_config == before


@pytest.mark.asyncio
@pytest.mark.parametrize(MUTATION_PARAMS, MUTATIONS)
async def test_late_config_response_after_revocation(phase_1c, monkeypatch, section, method, path, payload, success_code):
    phase_1c.set_locks(*SECTIONS)
    await phase_1c.attach_tunnel_storage(path)
    service = phase_1c.container.config_service
    save = service.update_config
    async with phase_1c.client("admin") as client, phase_1c.client("admin") as peer:
        await _grant(client)

        async def save_then_revoke(*args, **kwargs):
            updated = await save(*args, **kwargs)
            assert (await peer.post(LOCK)).status_code == 200
            return updated

        monkeypatch.setattr(service, "update_config", save_then_revoke)
        response = await client.request(method, path, json=payload)
        assert response.status_code == success_code and response.json()["ok"] is True
        assert phase_1c.repo.current_config["updated_by"] == "admin"
        _assert_projection(response, set(SECTIONS), phase_1c.repo.current_config)
        body = response.json()
        assert body.get("warp") is None and body.get("cloudflare_tunnel") is None
        assert "bot_status" not in body and "maintenance_mode" not in body
        phase_1c.snapshots.assert_not_awaited()
        await _assert_revoked(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", [("GET", "/api/config"), ("PUT", "/api/config/models"), ("POST", "/api/models/refresh")])
async def test_revocation_during_models_snapshot(phase_1c, method, path):
    phase_1c.set_locks(*SECTIONS)
    registry = phase_1c.container.model_registry
    async with phase_1c.client("admin") as client, phase_1c.client("admin") as peer:
        await _grant(client)

        async def snapshot_then_revoke():
            snapshot = await type(registry).build_snapshot(registry)
            assert (await peer.post(LOCK)).status_code == 200
            return snapshot

        phase_1c.snapshots.side_effect = snapshot_then_revoke
        kwargs = {"json": {"default_text_model": MODEL}} if method == "PUT" else {}
        response = await client.request(method, path, **kwargs)
        assert response.status_code == 200
        assert MODEL not in response.text
        if path == "/api/models/refresh":
            assert response.json() == {"ok": True, "models": {}}
        else:
            _assert_projection(response, set(SECTIONS), phase_1c.repo.current_config)
        await _assert_revoked(client)


@pytest.mark.asyncio
async def test_refresh_skips_snapshot_if_grant_ends_during_provider_call(phase_1c, fake_gemini):
    phase_1c.set_locks("models")
    async with phase_1c.client("operator") as client, phase_1c.client("operator") as peer:
        await _grant(client)

        async def list_then_revoke(**kwargs):
            assert (await peer.post(LOCK)).status_code == 200
            return await fake_gemini._list_models(**kwargs)

        phase_1c.listed.side_effect = list_then_revoke
        response = await client.post("/api/models/refresh")
        assert response.status_code == 200 and response.json() == {"ok": True, "models": {}}
        phase_1c.listed.assert_awaited_once()
        phase_1c.snapshots.assert_not_awaited()
        await _assert_revoked(client)


@pytest.mark.asyncio
async def test_status_hides_model_fallback_details_but_keeps_aggregate(phase_1c, monkeypatch):
    phase_1c.set_locks("models")
    tracker = phase_1c.container.model_cooldowns
    tracker.mark_failure(MODEL, TimeoutError())
    registry = phase_1c.container.model_registry
    monkeypatch.setattr(registry, "last_error", f"refresh fixture for {MODEL}")
    monkeypatch.setattr(registry, "check_health", AsyncMock(return_value=(False, 12.5, f"health fixture for {MODEL}")))
    async with phase_1c.client("operator") as client:
        response = await client.get("/api/status?check_gemini=1")
        assert response.status_code == 200
        assert MODEL not in response.text
        gemini = response.json()["gemini"]
        assert gemini["auto_chain"] == [] and gemini["last_error"] is None
        assert gemini["check"] == {"ok": False, "latency_ms": 12.5, "message": ""}
        assert isinstance(gemini["discovered_count"], int)
        await _grant(client)
        visible = await client.get("/api/status?check_gemini=1")
        assert visible.status_code == 200
        full = visible.json()["gemini"]
        assert full["auto_chain"][0]["id"] == MODEL and full["auto_chain"][0]["cooldown_left"] > 0
        assert MODEL in full["last_error"] and MODEL in full["check"]["message"]
        phase_1c.renew.assert_not_called()

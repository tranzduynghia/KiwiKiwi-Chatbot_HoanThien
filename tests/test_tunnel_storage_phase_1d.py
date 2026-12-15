"""Hồi quy ranh giới storage, audit và Docker Pha 1D với dữ liệu giả."""
from __future__ import annotations

import copy
import io
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core.security import (
    CONFIG_SECRET_ENC_PREFIX,
    STATIC_SECRET_PLACEHOLDER,
    ConfigSecretError,
    decrypt_config_secret,
    encrypt_config_secret,
)
from app.core.sync import WriteBehindSyncCoordinator
from app.features.audit.diff import compute_diff, merge_client_changes
from app.features.audit.repository import AuditRepository
from app.features.audit.service import AuditService
from app.features.auth.dependencies import SESSION_COOKIE_NAME
from app.features.config.atlas_watcher import AtlasConfigWatcher
from app.features.config.repository import ConfigRepository
from app.features.config.response import project_config_response
from app.features.config.service import ConfigService
from app.web.app import create_dashboard_app


TOKEN = "phase1d-fixture-tunnel-token"
OTHER_TOKEN = "phase1d-fixture-legacy-token"
KEY = "phase1d-test-key-not-for-deployments"
WRONG_KEY = "phase1d-different-test-key-not-for-deployments"


@pytest.fixture(autouse=True)
def clean_tunnel_env(monkeypatch):
    for name in ("CONFIG_ENCRYPTION_KEY", "SESSION_SECRET", "CF_TUNNEL_TOKEN", "CLOUDFLARE_TUNNEL_TOKEN",
                 "CF_TUNNEL_ENABLED", "CF_TUNNEL_MODE", "CF_TUNNEL_ONLY", "TRUST_PROXY_HEADERS"):
        monkeypatch.delenv(name, raising=False)


def test_ciphertext_must_authenticate_and_fallback_key_remains_compatible(monkeypatch):
    assert decrypt_config_secret(TOKEN) == TOKEN
    assert encrypt_config_secret("") == ""
    with pytest.raises(ConfigSecretError):
        encrypt_config_secret(TOKEN)

    monkeypatch.setenv("SESSION_SECRET", KEY)
    cipher = encrypt_config_secret(TOKEN)
    assert cipher.startswith(CONFIG_SECRET_ENC_PREFIX) and TOKEN not in cipher
    assert encrypt_config_secret(cipher) == cipher
    assert decrypt_config_secret(cipher) == TOKEN
    for broken in (CONFIG_SECRET_ENC_PREFIX, "enc:v2:"):
        with pytest.raises(ConfigSecretError):
            decrypt_config_secret(broken)
        with pytest.raises(ConfigSecretError):
            encrypt_config_secret(broken)

    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", WRONG_KEY)
    for operation in (encrypt_config_secret, decrypt_config_secret):
        with pytest.raises(ConfigSecretError) as error:
            operation(cipher)
        assert TOKEN not in str(error.value) and cipher not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name,existing", [("CF_TUNNEL_TOKEN", False), ("CLOUDFLARE_TUNNEL_TOKEN", True)])
async def test_seed_requires_key_and_persists_only_ciphertext(monkeypatch, env_name, existing):
    monkeypatch.setenv(env_name, TOKEN)
    remote = {"_id": "global", "tunnel": {"cf_tunnel_token": "", "cf_tunnel_enabled": False}} if existing else None
    collection = SimpleNamespace(find_one=AsyncMock(return_value=remote),
                                 replace_one=AsyncMock(return_value=SimpleNamespace(acknowledged=True)))
    repo = ConfigRepository(atlas_configured=True)
    await repo.attach_db({"bot_config": collection})
    collection.replace_one.assert_not_awaited()
    assert not repo.tunnel_cfg()["cf_tunnel_enabled"] and not repo.tunnel_cfg()["cf_tunnel_token"]

    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", KEY)
    await repo.attach_db({"bot_config": collection})
    collection.replace_one.assert_awaited_once()
    stored = collection.replace_one.await_args.args[1]
    assert stored["tunnel"]["cf_tunnel_token"].startswith(CONFIG_SECRET_ENC_PREFIX)
    assert TOKEN not in repr(stored)
    assert repo.tunnel_cfg()["cf_tunnel_token"] == TOKEN


@pytest.mark.asyncio
async def test_legacy_fields_migrate_only_on_acknowledged_write(monkeypatch):
    legacy = {
        "_id": "global",
        "cf_tunnel_token": TOKEN,
        "tunnel.CLOUDFLARE_TUNNEL_TOKEN": OTHER_TOKEN,
        "tunnel": {"cf_tunnel_token": OTHER_TOKEN, "legacy": [{"token": TOKEN}], "has_cf_tunnel_token": True},
    }
    collection = SimpleNamespace(find_one=AsyncMock(return_value=legacy), replace_one=AsyncMock())
    repo = ConfigRepository()
    await repo.attach_db({"bot_config": collection})
    collection.replace_one.assert_not_awaited()
    original = copy.deepcopy(repo.current_config)
    edit = {**original, "append_current_date": False}
    with pytest.raises(ConfigSecretError):
        repo.stage_config(edit)
    assert repo.pending_count == 0 and repo.current_config == original

    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", KEY)
    repo.stage_config(edit)
    assert repo.pending_count == 1 and repo.tunnel_cfg()["cf_tunnel_token"] == TOKEN
    assert TOKEN not in repr(repo._pending_config) and OTHER_TOKEN not in repr(repo._pending_config)
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", WRONG_KEY)
    with pytest.raises(ConfigSecretError):
        await repo.flush_pending()
    assert repo.pending_count == 1
    collection.replace_one.assert_not_awaited()

    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", KEY)
    collection.replace_one.return_value = SimpleNamespace(acknowledged=False)
    with pytest.raises(RuntimeError, match="không xác nhận"):
        await repo.flush_pending()
    assert repo.pending_count == 1
    collection.replace_one.return_value = SimpleNamespace(acknowledged=True)
    assert await repo.flush_pending() == 1 and repo.pending_count == 0
    saved = collection.replace_one.await_args.args[1]
    assert TOKEN not in repr(saved) and OTHER_TOKEN not in repr(saved)
    assert decrypt_config_secret(saved["cf_tunnel_token"]) == TOKEN
    assert decrypt_config_secret(saved["tunnel.CLOUDFLARE_TUNNEL_TOKEN"]) == OTHER_TOKEN
    assert decrypt_config_secret(saved["tunnel"]["cf_tunnel_token"]) == OTHER_TOKEN
    assert decrypt_config_secret(saved["tunnel"]["legacy"][0]["token"]) == TOKEN
    assert saved["tunnel"]["has_cf_tunnel_token"] is True


@pytest.mark.asyncio
async def test_unreadable_remote_is_not_seeded_or_overwritten_by_offline_pending(monkeypatch, caplog):
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", KEY)
    stored = {"_id": "global", "cf_tunnel_token": encrypt_config_secret(TOKEN)}
    monkeypatch.delenv("CONFIG_ENCRYPTION_KEY")
    monkeypatch.setenv("CLOUDFLARE_TUNNEL_TOKEN", OTHER_TOKEN)
    collection = SimpleNamespace(find_one=AsyncMock(return_value=stored), replace_one=AsyncMock())
    repo = ConfigRepository()
    repo.stage_config({"_id": "global", "append_current_date": False})
    await repo.attach_db({"bot_config": collection})
    with pytest.raises(ConfigSecretError):
        await repo.flush_pending()
    assert repo.pending_count == 1
    collection.replace_one.assert_not_awaited()
    assert stored["cf_tunnel_token"] not in caplog.text and OTHER_TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_key_failure_during_flush_is_not_reported_as_saved(monkeypatch, caplog):
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", KEY)
    collection = SimpleNamespace(find_one=AsyncMock(return_value={"_id": "global"}), replace_one=AsyncMock())
    repo = ConfigRepository()
    sync = WriteBehindSyncCoordinator()
    sync.register(repo)
    await sync.attach_db({"bot_config": collection})
    service = ConfigService(repo, AuditService(AuditRepository(), sync), sync)
    callback = Mock()
    service.on_update(callback)
    flush = sync.flush_pending

    async def flush_with_changed_key():
        monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", WRONG_KEY)
        return await flush()

    monkeypatch.setattr(sync, "flush_pending", flush_with_changed_key)
    with pytest.raises(ConfigSecretError):
        await service.update_config({"tunnel": {"cf_tunnel_token": TOKEN}}, record_audit=False)
    collection.replace_one.assert_not_awaited()
    callback.assert_not_called()
    assert repo.pending_count == 1 and sync.last_flush_at is None
    assert TOKEN not in (sync.last_flush_error or "") and TOKEN not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("method,url,success", [("PUT", "/api/config/tunnel", 200), ("POST", "/api/tunnel/update", 202)])
async def test_api_crypto_failure_does_not_stop_active_tunnel_or_stage(
    app_container, fake_bot, fake_db, monkeypatch, caplog, method, url, success,
):
    await app_container.sync_coordinator.attach_db(fake_db)
    auth = app_container.auth_deps
    monkeypatch.setattr(app_container.user_repo, "find_by_username", AsyncMock(
        return_value={"username": "admin", "role": "admin", "session_version": "v"},
    ))
    cookie = auth.signer.encode({"auth_type": "password", "username": "admin", "session_version": "v", "session_id": "phase1d"})
    apply = AsyncMock(return_value={"running": True})
    schedule = Mock(return_value={"running": True})
    monkeypatch.setattr(app_container.cloudflare_tunnel, "apply_config", apply)
    monkeypatch.setattr(app_container.cloudflare_tunnel, "schedule_apply_config", schedule)
    app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)
    coll = fake_db["bot_config"]
    repo = app_container.config_repo
    collection_write = AsyncMock(wraps=coll.replace_one)
    monkeypatch.setattr(coll, "replace_one", collection_write)
    enabled = {"cf_tunnel_enabled": True, "cf_tunnel_mode": "named", "cf_tunnel_token": TOKEN}
    wrote_audit = Mock(wraps=app_container.audit_repo.enqueue)
    monkeypatch.setattr(app_container.audit_repo, "enqueue", wrote_audit)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://dash.test",
                                 cookies={SESSION_COOKIE_NAME: cookie}) as client:
        invalid = await client.request(method, url, json={**enabled, "cf_tunnel_token": "short"})
        assert invalid.status_code == 400 and invalid.json() == {"ok": False, "code": "INVALID_INPUT"}
        unavailable = await client.request(method, url, json=enabled)
        assert unavailable.status_code == 503 and unavailable.json() == {"ok": False, "code": "SERVER_ERROR"}
        assert repo.pending_count == 0
        collection_write.assert_not_awaited()
        wrote_audit.assert_not_called()
        apply.assert_not_awaited()
        schedule.assert_not_called()

        monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", KEY)
        initial = copy.deepcopy(repo.current_config)
        for failure in (ConnectionError("fixture"), SimpleNamespace(acknowledged=False)):
            with monkeypatch.context() as patch:
                replace = (AsyncMock(side_effect=failure) if isinstance(failure, Exception)
                           else AsyncMock(return_value=failure))
                patch.setattr(coll, "replace_one", replace)
                unavailable = await client.request(method, url, json=enabled)
                assert unavailable.status_code == 503
                replace.assert_awaited_once()
                assert repo.current_config == initial and repo.pending_count == 0
                wrote_audit.assert_not_called()
                apply.assert_not_awaited()
                schedule.assert_not_called()

        # Diff client không được dùng để audit route lưu token, dù tên field không bị masker che.
        response = await client.request(method, url, json={
            **enabled, "changes": {"note": {"old": "", "new": TOKEN}},
        })
        assert response.status_code == success and TOKEN not in response.text
        assert response.json()["config"]["tunnel"]["has_cf_tunnel_token"] is True
        assert collection_write.await_count == 1 and wrote_audit.call_count == 1
        assert TOKEN not in repr(wrote_audit.call_args.args[0])
        assert (apply.await_count, schedule.call_count) == ((1, 0) if success == 200 else (0, 1))

        active = copy.deepcopy(repo.current_config)
        stored = await coll.find_one({"_id": "global"})
        assert stored["tunnel"]["cf_tunnel_token"].startswith(CONFIG_SECRET_ENC_PREFIX)
        monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", WRONG_KEY)
        unavailable = await client.request(method, url, json={"cf_tunnel_enabled": False, "clear_token": True})
        assert unavailable.status_code == 503 and TOKEN not in unavailable.text
        assert repo.current_config == active and repo.pending_count == 0
        assert collection_write.await_count == 1 and wrote_audit.call_count == 1
        assert (apply.await_count, schedule.call_count) == ((1, 0) if success == 200 else (0, 1))
        assert await coll.find_one({"_id": "global"}) == stored
    assert TOKEN not in caplog.text and stored["tunnel"]["cf_tunnel_token"] not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("during_ack", ["newer_stage", "key_rotation"])
async def test_confirmed_tunnel_write_does_not_publish_on_interleaving(fake_db, monkeypatch, during_ack):
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", KEY)
    repo = ConfigRepository(atlas_configured=True)
    await repo.attach_db(fake_db)
    before = copy.deepcopy(repo.current_config)
    candidate = copy.deepcopy(before)
    candidate["tunnel"].update(cf_tunnel_enabled=True, cf_tunnel_token=TOKEN)
    newer = {**before, "append_current_date": False}
    coll = fake_db["bot_config"]
    original_replace = coll.replace_one

    async def replace_during_ack(*args, **kwargs):
        if during_ack == "newer_stage":
            repo.stage_config(newer)
        else:
            monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", WRONG_KEY)
        return await original_replace(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(coll, "replace_one", replace_during_ack)
        with pytest.raises(ConfigSecretError):
            await repo.commit_tunnel_config(candidate)
    assert not repo.tunnel_cfg()["cf_tunnel_enabled"]
    if during_ack == "newer_stage":
        assert repo.current_config == newer and repo.pending_count == 1
        assert await repo.flush_pending() == 1
        assert await coll.find_one({"_id": "global"}) == newer
    else:
        assert repo.current_config == before and repo.pending_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_tunnel", [
    TOKEN,
    {"cf_tunnel_enabled": "false"},
    {"cf_tunnel_mode": "unknown"},
    {"cf_tunnel_enabled": False, "cf_tunnel_token": "short"},
    {"cf_tunnel_enabled": True, "cf_tunnel_mode": "named"},
])
async def test_boot_and_watcher_reject_malformed_tunnel_and_keep_last_good(fake_db, monkeypatch, bad_tunnel):
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", KEY)
    coll = fake_db["bot_config"]
    await coll.replace_one({"_id": "global"}, {"_id": "global", "tunnel": {
        "cf_tunnel_enabled": True, "cf_tunnel_token": encrypt_config_secret(TOKEN),
    }}, upsert=True)
    repo = ConfigRepository(atlas_configured=True)
    await repo.attach_db(fake_db)
    last_good = copy.deepcopy(repo.current_config)
    assert repo.tunnel_cfg()["cf_tunnel_enabled"] and repo.tunnel_cfg()["cf_tunnel_token"] == TOKEN
    tunnel = SimpleNamespace(apply_config=AsyncMock(), set_tunnel_only_inbound=Mock())
    audit = SimpleNamespace(record=AsyncMock())
    watcher = AtlasConfigWatcher(
        config_repo=repo, config_service=SimpleNamespace(notify_callbacks=Mock()),
        audit_service=audit, cloudflare_tunnel=tunnel,
    )
    await coll.replace_one({"_id": "global"}, {"_id": "global", "tunnel": bad_tunnel}, upsert=True)
    report = await watcher.poll_once()
    assert not report["changed"] and report["error"]
    assert repo.current_config == last_good
    tunnel.apply_config.assert_not_awaited()
    tunnel.set_tunnel_only_inbound.assert_not_called()
    audit.record.assert_not_awaited()

    monkeypatch.setenv("CF_TUNNEL_TOKEN", OTHER_TOKEN)
    boot = ConfigRepository(atlas_configured=True)
    await boot.attach_db(fake_db)
    assert not boot.tunnel_cfg()["cf_tunnel_enabled"] and not boot.tunnel_cfg()["cf_tunnel_token"]


@pytest.mark.parametrize("branch", [TOKEN, [TOKEN], {"cf_tunnel_enabled": TOKEN, "legacy": [TOKEN]}])
def test_config_tunnel_projection_does_not_return_raw_branch(branch):
    request = SimpleNamespace(state=SimpleNamespace())
    auth = SimpleNamespace(inspect_step_up=lambda *_args, **_kwargs: (False, 0, None),
                           is_section_locked=lambda _section: False)
    projected = project_config_response({"tunnel": branch, "proxy_headers": TOKEN}, request, auth)["config"]
    assert TOKEN not in repr(projected)
    assert "proxy_headers" not in projected
    assert ("tunnel" in projected) == isinstance(branch, dict)


@pytest.mark.asyncio
async def test_audit_scrubs_both_sides_before_enqueue_and_atlas():
    before = {"cf_tunnel_token": TOKEN, "cf_tunnel_enabled": True, "has_cf_tunnel_token": True,
              "legacy": [{"CLOUDFLARE_TUNNEL_TOKEN": OTHER_TOKEN, "mode": "named"}]}
    after = [TOKEN, {"token": OTHER_TOKEN, "cf_tunnel_has_token": False, "proxy_headers": False}]
    changes = compute_diff({"tunnel": before}, {"tunnel": after})
    changes = merge_client_changes(changes, {"legacy.edit": {"old": {"tunnel": before}, "new": {"tunnel": after}}})
    assert TOKEN not in repr(changes) and OTHER_TOKEN not in repr(changes)

    repo = AuditRepository()
    repo.collection = SimpleNamespace(insert_one=AsyncMock())
    repo.enqueue = Mock(wraps=repo.enqueue)
    service = AuditService(repo, WriteBehindSyncCoordinator())
    doc = await service.record(actor="fixture", actor_type="test", section="tunnel", action="update_config",
                               summary="Fixture", changes=[*changes, {"field": "config.tunnel", "before": before,
                                                                    "after": after}], flush=False)
    repo.enqueue.assert_called_once_with(doc)
    assert doc["changes"][0]["before"] == {"cf_tunnel_enabled": True, "has_cf_tunnel_token": True,
                                           "legacy": [{"mode": "named"}]}
    assert doc["changes"][0]["after"] == [STATIC_SECRET_PLACEHOLDER, {"cf_tunnel_has_token": False, "proxy_headers": False}]
    assert doc["changes"][2]["before"] == doc["changes"][0]["before"]
    assert doc["changes"][2]["after"] == doc["changes"][0]["after"]
    assert await repo.flush_pending() == 1
    for observed in (doc, repo.enqueue.call_args.args[0], repo.collection.insert_one.await_args.args[0]):
        assert TOKEN not in repr(observed) and OTHER_TOKEN not in repr(observed)


def test_docker_wgcf_license_exec_boundary_without_spawning(monkeypatch, capsys):
    entrypoint = (Path(__file__).resolve().parents[1] / "docker-entrypoint.sh").read_text(encoding="utf-8")
    assert 'exec -c /usr/bin/timeout "${WGCF_TIMEOUT}" /usr/local/bin/wgcf "$@" </dev/null' in entrypoint
    assert '( exec -c /usr/local/bin/wireproxy -c "${WARP_STATE_DIR}/wireproxy.conf" ) >/dev/null 2>&1 </dev/null &' in entrypoint
    assert 'printf \'%s\' "${license_key}" | run_wgcf update' in entrypoint
    assert 'run_wgcf register --accept-tos' in entrypoint and 'run_wgcf generate' in entrypoint
    assert 'run_clean() ( exec -c "$@" )' in entrypoint
    assert 'run_clean /usr/local/bin/python3 -I -S - "$1"' in entrypoint
    assert 'run_clean /usr/local/bin/python3 -I -S - "${WARP_STATE_DIR}/wgcf-profile.conf"' in entrypoint
    assert entrypoint.rstrip().endswith('exec "$@"')
    bridge = re.search(r"exec -c /usr/bin/timeout .*? /usr/local/bin/python3 -I -S -c '([^']+)'", entrypoint)
    assert bridge is not None
    license_key = "fixture-license-not-for-deployments"
    for name in ("DISCORD_TOKEN", "GEMINI_API_KEY", "MONGODB_URI", "SESSION_SECRET", "CF_TUNNEL_TOKEN", "WGCF_LICENSE_KEY"):
        monkeypatch.setenv(name, "ambient-fixture-not-for-child")
    monkeypatch.setattr(sys, "stdin", io.StringIO(license_key))
    fake_spawn = Mock()
    monkeypatch.setattr(os, "execve", fake_spawn)
    exec(compile(bridge[1], "wgcf-update-bridge", "exec"), {})
    fake_spawn.assert_called_once_with("/usr/local/bin/wgcf", ["wgcf", "update"], {"WGCF_LICENSE_KEY": license_key})
    assert capsys.readouterr() == ("", "")

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.features.auth import service as auth_module
from app.cli import init_admin as cli
from app.features.auth.repository import CredentialStorageUnavailable, PasswordChangeConflict, UserRepository


@pytest_asyncio.fixture
async def account_state(fake_db, monkeypatch):
    fixed_now = datetime(2026, 1, 2, tzinfo=timezone.utc)

    class FixedClock:
        @staticmethod
        def now(tz):
            return fixed_now.astimezone(tz)

    monkeypatch.setattr(auth_module, "datetime", FixedClock)
    monkeypatch.delenv("INITIAL_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("INITIAL_ADMIN_PASSWORD", raising=False)
    original = {
        "_id": "account-one",
        "username": "fixture_user",
        "password_hash": "fixture-legacy-hash",
        "role": "operator",
        "created_at": fixed_now.isoformat(),
    }
    collection = fake_db["dashboard_users"]
    await collection.insert_one(original)
    repo = UserRepository()
    await repo.attach_db(fake_db)
    service = auth_module.AuthService(repo, None, None, SimpleNamespace(flush_pending=repo.flush_pending))
    return service, repo, collection, original


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["login", "legacy_migration", "step_up"])
async def test_verification_discarded_when_credential_state_changes(account_state, monkeypatch, mode):
    service, repo, collection, original = account_state
    committed = {"password_hash": "fixture-committed-hash", "session_version": "fixture-new-version"}

    async def verify_snapshot(_password, encoded):
        assert encoded == original["password_hash"]
        await collection.update_one({"_id": original["_id"]}, {"$set": committed})
        return True, mode == "legacy_migration"

    async def rehash_snapshot(_password):
        return "fixture-migrated-hash"

    monkeypatch.setattr(auth_module, "verify_password_with_migration_async", verify_snapshot)
    monkeypatch.setattr(auth_module, "hash_password_async", rehash_snapshot)
    if mode == "step_up":
        assert not await service.verify_user_password(original["username"], "fixture-password")
    else:
        assert await service.authenticate_password(original["username"], "fixture-password") is None
    assert await collection.find_one({"_id": original["_id"]}) == {**original, **committed}
    assert await repo.find_by_username(original["username"]) == {**original, **committed}
    assert repo.pending_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("recreate", [False, True])
async def test_reset_does_not_replace_newer_local_mutation(account_state, monkeypatch, recreate):
    service, repo, collection, original = account_state
    uname = original["username"]
    replacement = {**original, "password_hash": "fixture-new-account", "session_version": "fixture-new-version"}
    replacement.pop("_id")

    async def finish_reset_hash(_password):
        repo.stage_delete(uname)
        if recreate:
            repo.stage_upsert(replacement)
        return "fixture-hashed-reset"

    monkeypatch.setattr(auth_module, "hash_password_async", finish_reset_hash)
    with pytest.raises(PasswordChangeConflict):
        await service.change_password(uname, "fixture-password")
    assert repo.pending_count == 1
    await repo.flush_pending()
    assert await collection.find_one({"username": uname}) == (replacement if recreate else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("atlas_state", ["same_account", "missing", "recreated"])
async def test_reset_cas_only_updates_credentials_of_matching_atlas_account(account_state, monkeypatch, atlas_state):
    service, repo, collection, original = account_state
    uname = original["username"]
    changes = {"password_hash": "fixture-hashed-reset", "session_version": "fixture-reset-version"}
    service._audit = SimpleNamespace(record=AsyncMock())
    durable = {**original, "last_login_at": "fixture-metadata"}
    if atlas_state != "same_account":
        if atlas_state == "recreated":
            durable = {**durable, "_id": "account-two"}
        else:
            durable = None

    updates = []
    update_one = collection.update_one

    async def capture_update(flt, update, *, upsert):
        updates.append((flt, update, upsert))
        if atlas_state == "same_account":
            # Metadata thay đổi sau snapshot không được ghi đè bởi reset.
            await update_one({"_id": original["_id"]}, {"$set": {"last_login_at": "fixture-metadata"}})
        else:
            await collection.delete_one({"username": uname})
            if durable is not None:
                await collection.insert_one(durable)
        return await update_one(flt, update, upsert=upsert)

    monkeypatch.setattr(collection, "update_one", capture_update)
    monkeypatch.setattr(auth_module, "hash_password_async", AsyncMock(return_value=changes["password_hash"]))
    monkeypatch.setattr(auth_module.secrets, "token_hex", lambda _: changes["session_version"])
    expected = {**durable, **changes} if atlas_state == "same_account" else durable
    if atlas_state == "same_account":
        assert await service.change_password(uname, "fixture-password", actor="fixture")
        service._audit.record.assert_awaited_once()
    else:
        with pytest.raises(PasswordChangeConflict):
            await service.change_password(uname, "fixture-password", actor="fixture")
        service._audit.record.assert_not_awaited()
    assert len(updates) == 1
    flt, update, upsert = updates[0]
    assert flt["_id"] == original["_id"]
    assert flt["password_hash"] == original["password_hash"]
    assert flt["session_version"] is None  # Legacy: trường chưa tồn tại.
    assert update == {"$set": changes}
    assert upsert is False
    assert await repo.find_by_username(uname) == await collection.find_one({"username": uname}) == expected
    assert repo.pending_count == 0


@pytest.mark.asyncio
async def test_migration_losing_atlas_cas_does_not_issue_session(account_state, monkeypatch):
    service, repo, collection, original = account_state
    update_one = collection.update_one
    fields = {"password_hash": "fixture-committed-reset", "session_version": "fixture-new-version"}

    async def verify_legacy(_password, _encoded):
        return True, True

    async def hash_new(_password):
        return "fixture-migrated-hash"

    async def update_after_new_state(flt, update, *, upsert):
        await update_one({"_id": original["_id"]}, {"$set": fields})
        return await update_one(flt, update, upsert=upsert)

    monkeypatch.setattr(auth_module, "verify_password_with_migration_async", verify_legacy)
    monkeypatch.setattr(auth_module, "hash_password_async", hash_new)
    monkeypatch.setattr(collection, "update_one", update_after_new_state)
    assert await service.authenticate_password(original["username"], "fixture-password") is None
    assert await collection.find_one({"username": original["username"]}) == {**original, **fields}
    assert repo.pending_count == 0


@pytest.mark.asyncio
async def test_last_login_conflict_does_not_fall_back_to_stale_cache(account_state, monkeypatch):
    service, repo, collection, original = account_state

    async def verify_current(_password, _encoded):
        return True, False

    async def read_unavailable(*_args):
        raise ConnectionError("fixture read unavailable")

    async def metadata_conflict(_flt, _update, *, upsert):
        assert upsert is False
        monkeypatch.setattr(collection, "find_one", read_unavailable)
        return SimpleNamespace(acknowledged=True, matched_count=0)

    monkeypatch.setattr(auth_module, "verify_password_with_migration_async", verify_current)
    monkeypatch.setattr(collection, "update_one", metadata_conflict)
    assert await service.authenticate_password(original["username"], "fixture-password") is None
    assert await repo.find_by_username(original["username"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("write_fails", [False, True])
async def test_legacy_migration_preserves_version_and_requires_ack(account_state, monkeypatch, write_fails):
    service, repo, collection, original = account_state
    collection.fail_writes = write_fails

    async def verify_legacy(_password, _encoded):
        return True, True

    async def hash_new(_password):
        return "fixture-migrated-hash"

    monkeypatch.setattr(auth_module, "verify_password_with_migration_async", verify_legacy)
    monkeypatch.setattr(auth_module, "hash_password_async", hash_new)
    user = await service.authenticate_password(original["username"], "fixture-password")
    assert repo.pending_count == 0
    if write_fails:
        assert user is None
        assert await collection.find_one({"_id": original["_id"]}) == original
    else:
        assert user == {"username": original["username"], "role": "operator", "is_admin": False, "session_version": ""}
        assert await collection.find_one({"_id": original["_id"]}) == {
            **original, "password_hash": "fixture-migrated-hash", "last_login_at": original["created_at"],
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [SimpleNamespace(acknowledged=False), ConnectionError("fixture")])
async def test_uncertain_reset_never_publishes_or_audits(account_state, monkeypatch, ack):
    service, repo, collection, original = account_state
    service._audit = SimpleNamespace(record=AsyncMock())
    monkeypatch.setattr(auth_module, "hash_password_async", AsyncMock(return_value="fixture-hashed-reset"))
    write = AsyncMock(side_effect=ack) if isinstance(ack, Exception) else AsyncMock(return_value=ack)
    monkeypatch.setattr(collection, "update_one", write)
    with pytest.raises(CredentialStorageUnavailable):
        await service.change_password(original["username"], "fixture-password", actor="fixture")
    assert repo.pending_count == 0
    assert await repo.find_by_username(original["username"]) == original
    service._audit.record.assert_not_awaited()
    write.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_explicit_ram_only_can_reset_without_atlas(account_state, monkeypatch):
    _, _, _, original = account_state
    for configured in (False, True):
        repo = UserRepository(atlas_configured=configured)
        repo.stage_upsert(original)
        audit = SimpleNamespace(record=AsyncMock())
        service = auth_module.AuthService(repo, None, audit, SimpleNamespace(flush_pending=repo.flush_pending))
        monkeypatch.setattr(auth_module, "hash_password_async", AsyncMock(return_value="fixture-hashed-reset"))
        if configured:
            with pytest.raises(CredentialStorageUnavailable):
                await service.change_password(original["username"], "fixture-password", actor="fixture")
            audit.record.assert_not_awaited()
            assert await repo.find_by_username(original["username"]) is None
        else:
            assert await service.change_password(original["username"], "fixture-password", actor="fixture")
            changed = await repo.find_by_username(original["username"])
            assert changed["session_version"] and changed["password_hash"] == "fixture-hashed-reset"
            audit.record.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, PasswordChangeConflict("fixture"), CredentialStorageUnavailable("fixture")])
async def test_cli_reports_only_confirmed_reset(fake_db, monkeypatch, capsys, error):
    monkeypatch.setenv("MONGODB_URI", "mongodb://fixture.invalid")
    monkeypatch.delenv("INITIAL_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("INITIAL_ADMIN_PASSWORD", raising=False)
    db = SimpleNamespace(connect=AsyncMock(return_value=fake_db), close=AsyncMock(),
                         ping=AsyncMock(return_value=(True, 0, "fixture")))
    monkeypatch.setattr(cli, "MongoDatabaseManager", lambda **_: db)
    reset = AsyncMock(return_value=True, side_effect=error)
    create = AsyncMock()
    monkeypatch.setattr(cli, "AuthService", lambda *_: SimpleNamespace(change_password=reset, create_user=create))
    args = SimpleNamespace(username="fixture_user", password="fixture-password", discord_id="", reset_password=True)
    if error:
        with pytest.raises(SystemExit):
            await cli.run_init_admin(args)
    else:
        await cli.run_init_admin(args)
    output = capsys.readouterr().out
    assert ("Đã cập nhật mật khẩu" in output) == (error is None)
    assert ("Hoàn tất" in output) == (error is None)
    reset.assert_awaited_once()
    create.assert_not_awaited()
    db.close.assert_awaited_once()

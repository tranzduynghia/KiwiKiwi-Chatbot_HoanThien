import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.features.permissions.blacklist import BlacklistRepository, BlacklistService


UID = "100000000000000001"
FIXED_TIME = datetime(2026, 1, 2, tzinfo=timezone.utc)


@pytest.mark.asyncio
@pytest.mark.parametrize("loader", ["reload", "attach"])
@pytest.mark.parametrize("operation", ["ban", "unban"])
async def test_snapshot_does_not_overwrite_later_blacklist_mutation(fake_db, monkeypatch, loader, operation):
    repo = BlacklistRepository()
    collection = fake_db["discord_blacklist"]
    if operation == "unban":
        await collection.insert_one({"discord_user_id": UID, "reason": "old reason", "created_at": FIXED_TIME})
    if loader == "reload":
        await repo.attach_db(fake_db)

    snapshot_taken, resume_read, mutation_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    find = collection.find

    def pause_snapshot(*args):
        cursor = find(*args)

        async def to_list(length):
            docs = await cursor.to_list(length)
            snapshot_taken.set()
            await resume_read.wait()
            return docs

        return SimpleNamespace(to_list=to_list)

    async def mutate():
        mutation_started.set()
        if operation == "ban":
            return await repo.upsert(discord_user_id=UID, reason="new reason", banned_by="fixture", created_at=FIXED_TIME)
        return await repo.remove(UID)

    monkeypatch.setattr(collection, "find", pause_snapshot)
    load = asyncio.create_task(repo.reload_cache() if loader == "reload" else repo.attach_db(fake_db))
    tasks = [load]
    try:
        await asyncio.wait_for(snapshot_taken.wait(), timeout=2)
        tasks.append(asyncio.create_task(mutate()))
        await asyncio.wait_for(mutation_started.wait(), timeout=2)
    finally:
        resume_read.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)

    assert tasks[1].result() is not None
    durable = await collection.find_one({"discord_user_id": UID})
    if operation == "ban":
        assert durable and durable["reason"] == repo.get_reason_fast(UID) == "new reason"
    else:
        assert durable is None and repo.get_reason_fast(UID) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "unacknowledged", "conflict"])
async def test_unban_without_db_confirmation_keeps_gate_and_skips_success_audit(fake_db, monkeypatch, failure):
    repo = BlacklistRepository()
    await repo.attach_db(fake_db)
    await repo.upsert(discord_user_id=UID, reason="keep blocked", banned_by="fixture", created_at=FIXED_TIME)
    audit = SimpleNamespace(record=AsyncMock())
    service = BlacklistService(blacklist_repo=repo, audit_service=audit)
    collection = fake_db["discord_blacklist"]

    with monkeypatch.context() as patch:
        if failure == "unacknowledged":
            patch.setattr(collection, "delete_one", AsyncMock(return_value=SimpleNamespace(acknowledged=False)))
        elif failure == "conflict":
            patch.setattr(collection, "delete_one", AsyncMock(return_value=SimpleNamespace(deleted_count=0)))
        else:
            patch.setattr(collection, "fail_writes", True)
        with pytest.raises(ConnectionError):
            await service.unban_user(discord_user_id=UID, actor="fixture")
    assert repo.get_reason_fast(UID) == "keep blocked"
    audit.record.assert_not_awaited()
    assert await repo.reload_cache() == 1
    assert await service.unban_user(discord_user_id=UID, actor="fixture") is not None
    assert repo.get_reason_fast(UID) is None
    assert await collection.find_one({"discord_user_id": UID}) is None
    audit.record.assert_awaited_once()
    assert audit.record.await_args.kwargs["action"] == "USER_UNBLACKLISTED"


@pytest.mark.asyncio
async def test_blacklist_ram_only_contract():
    repo = BlacklistRepository()
    assert repo.ready and repo.access_denial_fast(UID) is None
    doc, previous = await repo.upsert(
        discord_user_id=UID, reason="RAM-only", banned_by="fixture", created_at=FIXED_TIME,
    )
    assert previous is None and repo.get_reason_fast(UID) == "RAM-only"
    assert await repo.reload_cache() == 1
    assert (await repo.list_entries())["items"] == [doc]
    assert await repo.remove(UID) == doc
    assert repo.get_reason_fast(UID) is None
    assert await repo.remove(UID) is None


@pytest.mark.asyncio
async def test_atlas_blacklist_needs_confirmed_snapshot_and_keeps_known_bans(fake_db, monkeypatch):
    repo = BlacklistRepository(atlas_configured=True)
    assert not repo.ready and repo.access_denial_fast(UID) == "blacklist_unavailable"
    with pytest.raises(ConnectionError):
        await repo.remove(UID)

    collection = fake_db["discord_blacklist"]
    await collection.insert_one({"discord_user_id": UID, "reason": "fixture ban"})

    def unavailable(*_args):
        raise ConnectionError("fixture read unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(collection, "find", unavailable)
        await repo.attach_db(fake_db)
        assert repo.connected and not repo.ready
    await repo.reload_cache()
    assert repo.ready and repo.access_denial_fast(UID) == "blacklisted"
    with monkeypatch.context() as patch:
        patch.setattr(collection, "find", unavailable)
        await repo.reload_cache()
        assert not repo.ready and repo.access_denial_fast(UID) == "blacklisted"
        assert repo.access_denial_fast("100000000000000002") == "blacklist_unavailable"
    await repo.reload_cache()
    assert repo.ready


@pytest.mark.asyncio
async def test_bot_blacklist_not_ready_stops_before_dnd(app_container):
    gate = app_container.maintenance_gate
    gate.set_blacklist_repo(BlacklistRepository(atlas_configured=True))
    reply = AsyncMock()
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=int(UID)), response=SimpleNamespace(is_done=lambda: False, send_message=reply),
    )
    assert not await gate.check_interaction(interaction)
    reply.assert_awaited_once()
    assert reply.await_args.kwargs["ephemeral"] is True
    assert "không xác nhận" in reply.await_args.args[0]

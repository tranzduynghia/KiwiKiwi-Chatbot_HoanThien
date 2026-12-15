"""Focused regression coverage for the P0 audit remediations."""
from __future__ import annotations

import asyncio
import time

import pytest
from app.web.app import create_dashboard_app


@pytest.mark.asyncio
async def test_chunked_request_body_is_stopped_at_limit(app_container, fake_bot):
    app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)
    chunks = [b"a" * (200 * 1024), b"b" * (60 * 1024)]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/auth/logout", "raw_path": b"/auth/logout",
        "query_string": b"", "root_path": "", "headers": [(b"host", b"testserver"), (b"transfer-encoding", b"chunked")],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
    }
    sent = []
    async def receive():
        if chunks:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": bool(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}
    async def send(message):
        sent.append(message)
    await app(scope, receive, send)
    assert sent[0]["status"] == 413
    assert b"PAYLOAD_TOO_LARGE" in sent[1]["body"]


@pytest.mark.asyncio
async def test_config_flush_keeps_edit_staged_during_atlas_write(app_container, fake_db):
    repo = app_container.config_repo
    await repo.attach_db(fake_db)
    first = {"_id": "global", "marker": "first"}
    second = {"_id": "global", "marker": "second"}
    repo.stage_config(first)
    entered, release = asyncio.Event(), asyncio.Event()
    original = repo.collection.replace_one

    async def delayed_replace(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    repo.collection.replace_one = delayed_replace
    task = asyncio.create_task(repo.flush_pending())
    await entered.wait()
    repo.stage_config(second)
    release.set()
    await task
    assert repo.pending_count == 1
    assert repo.current_config["marker"] == "second"


@pytest.mark.asyncio
async def test_gemini_fallback_aborts_when_total_deadline_has_under_ten_seconds(app_container):
    with pytest.raises(asyncio.TimeoutError):
        await app_container.gemini_service.call_with_fallback(
            ["gemini-3.5-flash"], [], system=None, thinking_level=None,
            web_search=False, deadline=time.monotonic() + 9.9,
        )


@pytest.mark.asyncio
async def test_session_flush_is_ordered_and_removes_only_flushed_objects(app_container, fake_db):
    repo = app_container.session_repo
    repo.sessions_col = fake_db["sessions"]
    repo.archives_col = fake_db["archives"]
    appended = {"archive_filter": {"_id": 2}, "archive_update": {"$inc": {"turns": 1}},
                "session_filter": {"_id": 2}, "session_update": {"$inc": {"turns": 1}},
                "archive_done": True}
    entry = {"archive_filter": {"_id": 1}, "archive_update": {"$inc": {"turns": 1}},
             "session_filter": {"_id": 1}, "session_update": {"$inc": {"turns": 1}},
             "archive_done": True}
    repo._pending_turns = [entry]
    seen_ordered = []
    original_bulk = repo.sessions_col.bulk_write

    async def append_during_bulk(operations, *, ordered=False):
        seen_ordered.append(ordered)
        repo._pending_turns.append(appended)
        return await original_bulk(operations, ordered=ordered)

    repo.sessions_col.bulk_write = append_during_bulk
    assert await repo.flush_pending_bulk() == 1
    assert seen_ordered == [True]
    assert repo._pending_turns == [appended]

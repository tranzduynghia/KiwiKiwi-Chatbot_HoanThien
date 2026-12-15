"""Hồi quy Step-up Pha 1B với đồng hồ giả và ASGI transport nội bộ."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.core.security import NO_INDEX_ROBOTS_TAG, NO_PREFETCH_CACHE_CONTROL
from app.features.auth import dependencies as auth_dependencies
from app.features.auth import router as auth_router
from app.features.auth.dependencies import OAUTH_STATE_COOKIE_NAME, SESSION_COOKIE_NAME, STEP_UP_COOKIE_NAME
from app.features.auth.repository import CredentialStorageUnavailable, PasswordChangeConflict
from app.features.auth.step_up import StepUpStore
from app.web.app import create_dashboard_app


PASSWORD = {"password": "DummyStepup123!"}
DISCORD_ID = "1240503090185109536"
LOCKED = {"ok": False, "code": "LOCKED", "locked": True}
EXPIRES_HEADER = "x-step-up-expires-in"
TEMP = "/api/legal/temp"
PING = "/api/auth/step-up/ping"
LOCK = "/api/auth/step-up/lock"
STEP_STATUS = "/api/auth/step-up/status"
PASSWORD_URL = "/api/auth/step-up/password"
POLLS = ("/api/audit-logs", "/api/audit", "/api/status", "/api/status?check_gemini=1", "/api/tunnel/status")


def _step_cookies(response):
    return [value for value in response.headers.get_list("set-cookie") if value.startswith(f"{STEP_UP_COOKIE_NAME}=")]


def _assert_renew(response):
    assert response.headers.get_list(EXPIRES_HEADER) == ["60"]
    cookies = _step_cookies(response)
    assert len(cookies) == 1
    assert "Max-Age=60" in cookies[0] and "HttpOnly" in cookies[0] and "Secure" in cookies[0]


@pytest.fixture
def phase_1b(app_container, fake_bot, monkeypatch):
    now = [1_800_000_000.0]
    clock = SimpleNamespace(time=lambda: now[0])
    monkeypatch.setattr(auth_dependencies, "time", clock)
    monkeypatch.setattr(auth_router, "time", clock)
    auth = app_container.auth_deps
    monkeypatch.setattr(auth, "_step_up_store", StepUpStore(clock=clock.time))
    config = {"security": {"locked_sections": ["audit", "status", "perms", "sessions", "temp"]}}

    async def find_user(username):
        if username in {"admin", "operator"}:
            return {"username": username, "role": username, "session_version": "v"}
        return None

    async def verify_password(username, password):
        return username in {"admin", "operator"} and password == PASSWORD["password"]

    async def check_discord(uid):
        return uid == DISCORD_ID, uid == DISCORD_ID

    async def fake_status(_bot, *, check_gemini):
        return {"check_gemini": check_gemini}

    monkeypatch.setattr(app_container.user_repo, "find_by_username", find_user)
    monkeypatch.setattr(app_container.auth_service, "verify_user_password", verify_password)
    monkeypatch.setattr(app_container.permission_service, "can_access_dashboard", check_discord)
    monkeypatch.setattr(app_container.monitoring_service, "build_status_snapshot", fake_status)
    monkeypatch.setattr(
        app_container.oauth_service,
        "resolve_config",
        lambda _req: ("client", "secret", "https://dash.test/auth/discord/callback"),
    )
    web = create_dashboard_app(app_container, get_bot=lambda: fake_bot)
    auth.set_config_repo(SimpleNamespace(current_config=config))

    def client(sid=None, *, role="admin", discord=False, signed_session=None):
        if sid is not None:
            identity = (
                {"auth_type": "discord", "discord_id": DISCORD_ID}
                if discord else {"auth_type": "password", "username": role, "session_version": "v"}
            )
            if sid:
                identity["session_id"] = sid
            signed_session = auth.signer.encode(identity)
        cookies = {SESSION_COOKIE_NAME: signed_session} if signed_session else {}
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="https://dash.test", cookies=cookies)

    return SimpleNamespace(now=now, client=client, container=app_container, config=config)


@pytest.mark.asyncio
async def test_lock_revokes_only_current_sid_and_a_late_renewal_cannot_restore_it(phase_1b, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def read_draft(**_kwargs):
        entered.set()
        await release.wait()
        return {"body": "Nháp giả"}

    monkeypatch.setattr(phase_1b.container.legal_service, "get_temp_document", read_draft)
    async with phase_1b.client("sid-1") as first, phase_1b.client("sid-2") as second:
        first_grant = await first.post(PASSWORD_URL, json=PASSWORD)
        assert first_grant.status_code == 200
        old_cookie = first_grant.cookies[STEP_UP_COOKIE_NAME]
        assert (await second.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        phase_1b.now[0] += 20
        pending = asyncio.create_task(first.get(TEMP))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            locked = await first.post(LOCK)
            assert locked.status_code == 200 and locked.json() == {"ok": True, "locked": True}
            assert (await first.get("/api/me")).status_code == 200
            assert (await second.post(PING)).status_code == 200
        finally:
            release.set()
        late = await asyncio.wait_for(pending, timeout=3)
        assert late.status_code == 200
        _assert_renew(late)
        assert first.cookies[STEP_UP_COOKIE_NAME] == late.cookies[STEP_UP_COOKIE_NAME]
        rejected = await first.post(PING)
        assert rejected.status_code == 403 and rejected.json() == LOCKED

        # Mở lại bằng xác thực mới không làm cookie của grant cũ hợp lệ trở lại.
        assert (await first.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        first_session = first.cookies[SESSION_COOKIE_NAME]
        old_cookies = {"Cookie": f"{SESSION_COOKIE_NAME}={first_session}; {STEP_UP_COOKIE_NAME}={old_cookie}"}
        rejected = await first.post(PING, headers=old_cookies)
        assert rejected.status_code == 403 and rejected.json() == LOCKED

        second_session = second.cookies[SESSION_COOKIE_NAME]
        second_grant = second.cookies[STEP_UP_COOKIE_NAME]
        assert (await second.post("/auth/logout")).status_code == 303
        async with phase_1b.client(signed_session=second_session) as existing_login:
            assert (await existing_login.get("/api/me")).status_code == 401
            existing_login.cookies.set(STEP_UP_COOKIE_NAME, second_grant)
            rejected = await existing_login.post(PING)
            assert rejected.status_code == 401 and rejected.json() == {"ok": False, "code": "UNAUTHORIZED"}
        assert (await first.get("/api/me")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_at", ["account_lookup", "password_verification"])
async def test_password_challenge_started_before_lock_cannot_complete(phase_1b, monkeypatch, wait_at):
    entered = asyncio.Event()
    release = asyncio.Event()
    owner = phase_1b.container.user_repo if wait_at == "account_lookup" else phase_1b.container.auth_service
    attr = "find_by_username" if wait_at == "account_lookup" else "verify_user_password"
    original = getattr(owner, attr)

    async def paused(*args):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await original(*args)

    monkeypatch.setattr(owner, attr, paused)
    async with phase_1b.client("sid-password") as client:
        pending = asyncio.create_task(client.post(PASSWORD_URL, json=PASSWORD))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            assert (await client.post(LOCK)).status_code == 200
        finally:
            release.set()
            stale = await asyncio.wait_for(pending, timeout=3)
        assert stale.status_code == 403 and stale.json() == LOCKED
        assert EXPIRES_HEADER not in stale.headers
        assert (await client.get(STEP_STATUS)).json()["unlocked"] is False
        fresh = await client.post(PASSWORD_URL, json=PASSWORD)
        assert fresh.status_code == 200
        _assert_renew(fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_in_exchange", [False, True])
async def test_discord_challenge_started_before_lock_cannot_complete(phase_1b, monkeypatch, wait_in_exchange):
    entered = asyncio.Event()
    release = asyncio.Event()
    exchanges = []

    async def fetch_profile(*, code, **_kwargs):
        exchanges.append(code)
        if wait_in_exchange and code == "first":
            entered.set()
            await release.wait()
        return {"id": DISCORD_ID}

    monkeypatch.setattr(phase_1b.container.oauth_service, "fetch_discord_user", fetch_profile)
    async with phase_1b.client("sid-discord", discord=True) as client:
        async def start():
            response = await client.get("/api/auth/step-up/discord?tab=temp-page")
            assert response.status_code == 302
            return parse_qs(urlparse(response.headers["location"]).query)["state"][0]

        async def finish(code, state):
            return await client.get("/auth/discord/callback", params={"code": code, "state": state})

        state = await start()
        assert client.cookies.get(OAUTH_STATE_COOKIE_NAME)
        if wait_in_exchange:
            pending = asyncio.create_task(finish("first", state))
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
                assert (await client.post(LOCK)).status_code == 200
            finally:
                release.set()
                stale = await asyncio.wait_for(pending, timeout=3)
        else:
            assert (await client.post(LOCK)).status_code == 200
            stale = await finish("first", state)
            assert exchanges == []
        assert stale.headers["location"] == "/temp?step_up_error=challenge_expired"
        assert EXPIRES_HEADER not in stale.headers
        assert (await client.get(STEP_STATUS)).json()["unlocked"] is False
        fresh = await finish("second", await start())
        assert fresh.headers["location"] == "/temp?step_up=ok"
        _assert_renew(fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["identity", "login", "step-up"])
@pytest.mark.parametrize("denial", ["new_ban", "readiness_lost"])
async def test_blacklist_rechecked_after_permission_io(phase_1b, monkeypatch, fake_db, entrypoint, denial):
    container = phase_1b.container
    repo = container.blacklist_repo
    if denial == "readiness_lost":
        await repo.attach_db(fake_db)
    exchange = AsyncMock(return_value={"id": DISCORD_ID})
    monkeypatch.setattr(container.oauth_service, "fetch_discord_user", exchange)
    check = container.permission_service.can_access_dashboard

    def unavailable(*_args):
        raise ConnectionError("fixture read unavailable")

    async def check_then_deny(uid):
        result = await check(uid)
        if entrypoint == "identity" or exchange.await_count:
            if denial == "new_ban":
                await repo.upsert(discord_user_id=uid, reason="fixture ban", banned_by="fixture")
            else:
                monkeypatch.setattr(fake_db["discord_blacklist"], "find", unavailable)
                await repo.reload_cache()
        return result

    monkeypatch.setattr(container.permission_service, "can_access_dashboard", check_then_deny)
    async with phase_1b.client(None if entrypoint == "login" else "sid-discord", discord=True) as client:
        if entrypoint == "identity":
            result = await client.get("/api/me")
            assert result.status_code == 403
            assert result.headers["x-auth-redirect"] == "/login#unauthorized"
            return
        start = await client.get("/auth/discord" if entrypoint == "login" else "/api/auth/step-up/discord?tab=temp-page")
        assert start.status_code == 302
        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        result = await client.get("/auth/discord/callback", params={"code": "fixture", "state": state})
        assert result.status_code == 303
        assert result.headers["location"] == "/login#unauthorized"
        if entrypoint == "login":
            assert SESSION_COOKIE_NAME not in result.cookies
        else:
            assert STEP_UP_COOKIE_NAME not in result.cookies


@pytest.mark.parametrize("value", [42, None, "trạng-thái"])
def test_oauth_comparison_rejects_non_ascii_or_non_string_state(value):
    assert not auth_router._matches_oauth_value(value, "fixture-state")
    assert not auth_router._matches_oauth_value("fixture-state", value)
    assert auth_router._matches_oauth_value("fixture-state", "fixture-state")


@pytest.mark.asyncio
@pytest.mark.parametrize("error,status,code", [
    (PasswordChangeConflict("fixture"), 409, "REQUEST_ERROR"),
    (CredentialStorageUnavailable("fixture"), 503, "SERVER_ERROR"),
])
async def test_password_reset_http_contract(phase_1b, monkeypatch, error, status, code):
    reset = AsyncMock(side_effect=error)
    monkeypatch.setattr(phase_1b.container.auth_service, "change_password", reset)
    async with phase_1b.client("sid-password-reset") as client:
        assert (await client.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        response = await client.put("/api/permissions/users/fixture/password", json=PASSWORD)
        assert response.status_code == status and response.json() == {"ok": False, "code": code}
    reset.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,status", [
    ({"Origin": "null"}, 403),
    ({"Content-Length": str(256 * 1024 + 1)}, 413),
])
async def test_draft_headers_apply_to_early_rejections_without_changing_status(phase_1b, headers, status):
    async with phase_1b.client() as client:
        response = await client.put(TEMP, headers=headers)
    assert response.status_code == status
    assert response.headers["Cache-Control"] == NO_PREFETCH_CACHE_CONTROL
    assert response.headers["X-Robots-Tag"] == NO_INDEX_ROBOTS_TAG


@pytest.mark.asyncio
async def test_real_poll_routes_validate_without_sliding_and_ping_still_renews(phase_1b):
    async with phase_1b.client() as anonymous, phase_1b.client("sid-polls") as client:
        assert (await anonymous.post(LOCK)).status_code == 401
        assert (await anonymous.post(PASSWORD_URL, json=PASSWORD)).status_code == 401
        for path in POLLS:
            assert (await anonymous.get(path)).status_code == 401
            res = await client.get(path)
            assert res.status_code == 403 and res.json() == LOCKED

        assert (await client.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        for remaining in (40, 20, 1):
            phase_1b.now[0] = 1_800_000_000.0 + 60 - remaining
            for path in POLLS:
                res = await client.get(path)
                assert res.status_code == 200, path
                assert not _step_cookies(res) and EXPIRES_HEADER not in res.headers
            assert (await client.get(STEP_STATUS)).json()["remaining_seconds"] == remaining

        phase_1b.now[0] += 2
        for path in POLLS:
            res = await client.get(path)
            assert res.status_code == 403 and res.json() == LOCKED
        assert (await client.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        phase_1b.now[0] += 40
        ping = await client.post(PING)
        assert ping.status_code == 200
        _assert_renew(ping)
        phase_1b.now[0] += 40
        foreground = await client.get("/api/dashboard-settings")
        assert foreground.status_code == 200
        _assert_renew(foreground)

        phase_1b.config["security"]["locked_sections"] = []
        assert (await client.post(LOCK)).status_code == 200
        for path in POLLS:
            res = await client.get(path)
            assert res.status_code == 200 and EXPIRES_HEADER not in res.headers


@pytest.mark.asyncio
async def test_missing_sid_and_restarted_step_up_store_fail_closed(phase_1b, monkeypatch):
    async with phase_1b.client("") as legacy, phase_1b.client("sid-restart") as client:
        assert (await legacy.get("/api/me")).status_code == 200
        assert (await legacy.post(PASSWORD_URL, json=PASSWORD)).status_code == 403
        assert (await client.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        old_cookie = client.cookies[STEP_UP_COOKIE_NAME]
        monkeypatch.setattr(phase_1b.container.auth_deps, "_step_up_store", StepUpStore(clock=lambda: phase_1b.now[0]))
        assert (await client.post(PING)).status_code == 403
        assert (await client.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        login = client.cookies[SESSION_COOKIE_NAME]
        header = {"Cookie": f"{SESSION_COOKIE_NAME}={login}; {STEP_UP_COOKIE_NAME}={old_cookie}"}
        stale = await client.post(PING, headers=header)
        assert stale.status_code == 403 and stale.json() == LOCKED


def test_step_up_store_evicts_and_expires_without_recreating_old_state():
    now = [0.0]
    store = StepUpStore(max_entries=1, clock=lambda: now[0])
    challenge = store.begin("uid", "sid-1", 300)
    assert challenge and store.begin("other-uid", "sid-1", 300) is None
    grant = store.complete("uid", "sid-1", challenge, 60)
    pending = store.begin("uid", "sid-1", 300)
    assert pending
    store.begin("uid", "sid-2", 300)
    assert grant and store.remaining("uid", "sid-1", grant) is None
    assert store.complete("uid", "sid-1", pending, 60) is None
    new_challenge = store.begin("uid", "sid-1", 300)
    assert new_challenge
    assert store.complete("uid", "sid-1", pending, 60) is None
    now[0] += 300
    assert store.complete("uid", "sid-1", new_challenge, 60) is None


@pytest.mark.asyncio
async def test_legal_temp_responses_keep_one_renewal_json_and_security_headers(phase_1b, monkeypatch):
    service = phase_1b.container.legal_service
    doc = {"body": "<p>Nháp giả</p>"}
    calls = []

    async def get_temp(**_kwargs):
        calls.append("get")
        return doc

    async def save_temp(**_kwargs):
        calls.append("save")

    async def push_temp(**_kwargs):
        calls.append("push")

    async def get_overview(**_kwargs):
        return {"doc": doc}

    monkeypatch.setattr(service, "get_temp_document", get_temp)
    monkeypatch.setattr(service, "save_temp_document", save_temp)
    monkeypatch.setattr(service, "push_temp_to_page", push_temp)
    monkeypatch.setattr(service, "get_cms_overview", get_overview)
    cases = (
        ("GET", TEMP, None, {"can_manage": True, "doc": doc}),
        ("PUT", TEMP, {"title": "Nháp", "body": doc["body"]}, {"ok": True, "doc": doc}),
        ("POST", f"{TEMP}/push", {"target_doc_key": "terms"}, {"ok": True, "pushed_to": "terms", "doc": doc}),
    )

    def assert_headers(response):
        assert response.headers.get_list("cache-control") == [NO_PREFETCH_CACHE_CONTROL]
        assert response.headers.get_list("x-robots-tag") == [NO_INDEX_ROBOTS_TAG]

    async with phase_1b.client("sid-draft") as admin, phase_1b.client("sid-operator", role="operator") as operator:
        assert (await admin.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        for method, path, payload, expected in cases:
            options = {"json": payload} if payload is not None else {}
            phase_1b.now[0] += 40  # Mỗi phản hồi trước phải gia hạn để bước kế tiếp còn grant.
            before = list(calls)
            prefetch = await admin.request(method, path, headers={"Sec-Purpose": "prefetch"}, **options)
            assert prefetch.status_code == 403 and calls == before
            assert_headers(prefetch)
            assert not _step_cookies(prefetch) and EXPIRES_HEADER not in prefetch.headers
            res = await admin.request(method, path, **options)
            assert res.status_code == 200
            assert res.headers["content-type"].startswith("application/json")
            assert all(res.json()[key] == value for key, value in expected.items())
            assert_headers(res)
            assert res.headers["x-content-type-options"] == "nosniff"
            assert res.headers["x-frame-options"] == "DENY"
            assert res.headers["content-security-policy"]
            _assert_renew(res)
        assert calls == ["get", "save", "get", "push"]
        phase_1b.now[0] += 40
        assert (await admin.get(STEP_STATUS)).json()["remaining_seconds"] == 20

        assert (await operator.post(PASSWORD_URL, json=PASSWORD)).status_code == 200
        denied = await operator.put(TEMP, json=cases[1][2])
        assert denied.status_code == 403 and denied.json() == {"ok": False, "code": "FORBIDDEN"}
        assert_headers(denied)
        assert not _step_cookies(denied) and EXPIRES_HEADER not in denied.headers
        allowed = await operator.get(TEMP)
        assert allowed.status_code == 200 and allowed.json()["can_manage"] is False
        _assert_renew(allowed)

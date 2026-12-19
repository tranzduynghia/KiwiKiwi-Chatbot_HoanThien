"""Hồi quy từ chối quyền Dashboard, lịch sử truy cập và đăng nhập lại."""
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.features.auth.dependencies import OAUTH_STATE_COOKIE_NAME, SESSION_COOKIE_NAME, STEP_UP_COOKIE_NAME
from app.web.app import create_dashboard_app

UID = "1240503090185109536"


def discord_cookie(container):
    return container.auth_deps.signer.encode({
        "auth_type": "discord", "discord_id": UID, "username": "discord_user",
        "session_id": "test-session",
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["blacklisted", "not_authorized", "blacklist_unavailable"])
@pytest.mark.parametrize("path", ["/api/me", "/api/legal/temp", "/me", "/"])
async def test_denied_session_records_once_before_redirect(app_container, fake_db, monkeypatch, reason, path):
    await app_container.login_history_repo.attach_db(fake_db)
    monkeypatch.setattr(app_container.blacklist_repo, "access_denial_fast", lambda _uid: None if reason == "not_authorized" else reason)
    permission = AsyncMock(return_value=(False, False))
    monkeypatch.setattr(app_container.permission_service, "can_access_dashboard", permission)
    client = TestClient(create_dashboard_app(app_container, get_bot=lambda: None), client=("127.0.0.1", 50000))
    token = discord_cookie(app_container)
    client.cookies.set(SESSION_COOKIE_NAME, token)
    response = client.get(path + "?secret=must-not-be-logged", follow_redirects=False, headers={
        "CF-Connecting-IP": "203.0.113.45", "CF-IPCountry": "VN", "CF-Timezone": "Asia/Ho_Chi_Minh",
    })
    if path.startswith("/api/"):
        assert response.status_code == 403
        assert response.json() == {"ok": False, "code": "FORBIDDEN"}
        assert response.headers["x-auth-redirect"] == "/login#forbidden"
    else:
        assert response.status_code == 303
        assert response.headers["location"] == "/login#forbidden"
    docs = fake_db["admin_login_history"].docs
    assert len(docs) == 1
    assert docs[0]["status"] == "failed"
    assert docs[0]["failure_reason"].startswith("403 Forbidden - ")
    assert ("Blacklist" in docs[0]["failure_reason"]) == (reason != "not_authorized")
    assert UID in docs[0]["username"] and "discord_user" in docs[0]["username"]
    assert docs[0]["request_path"] == path
    assert docs[0]["ip_address"] == "203.0.113.45"
    assert docs[0]["client_timezone"] == "Asia/Ho_Chi_Minh"
    assert docs[0]["created_at"].tzinfo is not None
    history = await app_container.login_history_repo.list_history(tz_info=ZoneInfo("UTC"))
    assert history["items"][0]["request_path"] == path
    assert "must-not-be-logged" not in str(docs) and token not in str(docs)
    if reason != "not_authorized":
        permission.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["blacklisted", "not_authorized"])
async def test_oauth_denial_uses_unauthorized_view(app_container, fake_db, monkeypatch, reason):
    monkeypatch.setenv("DISCORD_CLIENT_ID", "1234567890")
    monkeypatch.setenv("DISCORD_CLIENT_SECRET", "test-oauth-secret")
    await app_container.login_history_repo.attach_db(fake_db)
    monkeypatch.setattr(app_container.blacklist_repo, "access_denial_fast", lambda _uid: reason if reason == "blacklisted" else None)
    monkeypatch.setattr(app_container.permission_service, "can_access_dashboard", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(app_container.oauth_service, "fetch_discord_user", AsyncMock(return_value={"id": UID, "username": "denied_user"}))
    client = TestClient(create_dashboard_app(app_container, get_bot=lambda: None))
    start = client.get("/auth/discord", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    response = client.get("/auth/discord/callback", params={"state": state, "code": "private-code"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login#forbidden"
    assert OAUTH_STATE_COOKIE_NAME not in client.cookies
    docs = fake_db["admin_login_history"].docs
    assert len(docs) == 1
    assert docs[0]["request_path"] == "/auth/discord/callback"
    assert docs[0]["auth_method"] == "discord_oauth"
    assert "private-code" not in str(docs)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["blacklisted", "not_authorized"])
async def test_stepup_oauth_permission_revoked_during_exchange(app_container, monkeypatch, reason):
    monkeypatch.setenv("DISCORD_CLIENT_ID", "1234567890")
    monkeypatch.setenv("DISCORD_CLIENT_SECRET", "test-oauth-secret")
    revoked = False

    async def permission(_uid):
        return (not revoked or reason == "blacklisted"), False

    async def exchange(**_kwargs):
        nonlocal revoked
        revoked = True
        return {"id": UID, "username": "discord_user"}

    monkeypatch.setattr(app_container.permission_service, "can_access_dashboard", permission)
    monkeypatch.setattr(app_container.blacklist_repo, "access_denial_fast", lambda _uid: "blacklisted" if revoked and reason == "blacklisted" else None)
    monkeypatch.setattr(app_container.oauth_service, "fetch_discord_user", exchange)
    client = TestClient(create_dashboard_app(app_container, get_bot=lambda: None))
    client.cookies.set(SESSION_COOKIE_NAME, discord_cookie(app_container))
    start = client.get("/api/auth/step-up/discord?tab=perms", follow_redirects=False)
    assert start.status_code == 302
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    response = client.get("/auth/discord/callback", params={"state": state, "code": "private-code"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login#forbidden"
    assert STEP_UP_COOKIE_NAME not in client.cookies
    logs = app_container.login_history_repo._memory_logs
    assert len(logs) == 1 and logs[0]["request_path"] == "/auth/discord/callback"


@pytest.mark.asyncio
async def test_admin_denial_and_stepup_are_distinct(app_container, fake_db):
    await app_container.login_history_repo.attach_db(fake_db)
    await app_container.auth_service.create_user("operator", "OperatorPassword123!", role="operator")
    await app_container.auth_service.create_user("admin", "AdminPassword123!", role="admin")
    client = TestClient(create_dashboard_app(app_container, get_bot=lambda: None))
    assert client.post("/auth/login", json={"username": "operator", "password": "OperatorPassword123!"}).status_code == 200
    response = client.get("/api/permissions/users")
    assert response.status_code == 403 and response.headers["x-auth-redirect"] == "/login#forbidden"
    assert fake_db["admin_login_history"].docs[-1]["request_path"] == "/api/permissions/users"
    denied_dnd = client.put("/api/config/presence", json={"status": "dnd", "activity_type": "none", "activity_text": ""})
    assert denied_dnd.status_code == 403
    assert denied_dnd.headers["x-auth-redirect"] == "/login#forbidden"
    assert fake_db["admin_login_history"].docs[-1]["request_path"] == "/api/config/presence"
    assert client.post("/auth/login", json={"username": "admin", "password": "AdminPassword123!"}).status_code == 200
    before = len(fake_db["admin_login_history"].docs)
    locked = client.get("/api/permissions/users")
    assert locked.status_code == 403 and locked.json()["code"] == "LOCKED"
    assert "x-auth-redirect" not in locked.headers
    assert len(fake_db["admin_login_history"].docs) == before
    page = client.get("/login#forbidden")
    assert page.status_code == 200
    assert "data-authenticated=" not in page.text
    assert 'id="dashboard-bootstrap"' not in page.text
    assert 'id="unauthorized-view"' in page.text


@pytest.mark.asyncio
async def test_logout_clears_auth_cookies_and_revokes_replayed_session(app_container):
    await app_container.auth_service.create_user("admin", "AdminPassword123!", role="admin")
    client = TestClient(create_dashboard_app(app_container, get_bot=lambda: None))
    assert client.post("/auth/login", json={"username": "admin", "password": "AdminPassword123!"}).status_code == 200
    assert client.post("/api/auth/step-up/password", json={"password": "AdminPassword123!"}).status_code == 200
    token = client.cookies.get(SESSION_COOKIE_NAME)
    stepup = app_container.auth_deps.stepup_signer.decode(client.cookies.get(STEP_UP_COOKIE_NAME), max_age=3600)
    client.cookies.set(OAUTH_STATE_COOKIE_NAME, "stale-oauth-state", domain="testserver.local", path="/")
    bad = client.post("/auth/logout", headers={"Origin": "null"}, follow_redirects=False)
    assert bad.status_code == 403
    assert client.get("/api/me").status_code == 200
    response = client.post("/auth/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    for name in (SESSION_COOKIE_NAME, OAUTH_STATE_COOKIE_NAME, STEP_UP_COOKIE_NAME):
        assert name not in client.cookies
    assert app_container.auth_deps._step_up_store.remaining(stepup["uid"], stepup["sid"], stepup["grant"]) is None
    client.cookies.set(SESSION_COOKIE_NAME, token)
    assert client.get("/api/me").status_code == 401
    client.cookies.clear()
    assert client.get("/login").status_code == 200


@pytest.mark.asyncio
async def test_history_path_compatible_with_old_records_and_bounded(app_container):
    repo = app_container.login_history_repo
    await repo.record_attempt(username="old", status="success")
    await repo.record_attempt(username="new", status="failed", request_path="/blocked?token=secret")
    result = await repo.list_history(tz_info=ZoneInfo("UTC"))
    assert result["items"][0]["request_path"] == "/blocked"
    assert result["items"][1]["request_path"] == ""
    await repo.record_attempt(username="large", status="failed", request_path="/" + "a" * 1000)
    assert len(repo._memory_logs[0]["request_path"]) == 512


@pytest.mark.asyncio
async def test_revocation_store_overflow_never_revalidates_old_tokens(app_container, monkeypatch):
    import app.features.auth.dependencies as dependencies

    monkeypatch.setattr(dependencies, "MAX_REVOKED_SESSIONS", 2)
    deps = app_container.auth_deps
    monkeypatch.setattr(deps, "_users", None)
    old_requests = []
    for i in range(4):
        token = deps.signer.encode({"auth_type": "password", "username": f"user{i}"})
        request = Request({"type": "http", "headers": [(b"cookie", f"{SESSION_COOKIE_NAME}={token}".encode())]})
        old_requests.append(request)
        deps.revoke_session(request)
    assert len(deps._revoked_sessions) <= 2
    assert deps._session_epoch
    for request in old_requests:
        assert await deps.get_current_user(request) is None
    fresh = deps.signer.encode({"auth_type": "password", "username": "fresh", "_session_epoch": deps._session_epoch})
    request = Request({"type": "http", "headers": [(b"cookie", f"{SESSION_COOKIE_NAME}={fresh}".encode())]})
    assert (await deps.get_current_user(request))["username"] == "fresh"


def test_login_frontend_switches_view_and_uses_existing_post_logout():
    script = Path("static/js/features/auth/login.js").read_text(encoding="utf-8")
    assert 'window.location.hash === "#forbidden"' in script
    assert 'window.addEventListener("hashchange", updateLoginView)' in script
    assert 'window.location.assign("/logout?redirect=/login")' in script
    assert 'window.location.replace("/dashboard")' in script

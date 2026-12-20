from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.features.config.repository import ConfigRepository
from app.web.app import create_dashboard_app
from app.web.pages import ASSET_VERSION

PASSWORD = "TimeAdmin123!"
ENDPOINT = "/api/config/time"


def _csrf(client):
    return {"X-CSRF-Token": client.get("/api/csrf-token").json()["csrf_token"]}


def _login(client, username):
    assert client.post("/auth/login", json={"username": username, "password": PASSWORD}, headers=_csrf(client)).status_code == 200


@pytest.mark.asyncio
async def test_dashboard_time_security_validation_and_persistence(app_container, fake_db, fake_bot):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.auth_service.create_user("time-admin", PASSWORD, role="admin")
    await app_container.auth_service.create_user("time-operator", PASSWORD, role="operator")
    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(web_app) as client:
        assert client.get(ENDPOINT).status_code == 401
        _login(client, "time-operator")
        assert client.get(ENDPOINT).status_code == 403
        assert client.post("/auth/logout", headers=_csrf(client)).status_code in {200, 303}
        _login(client, "time-admin")
        data = client.get(ENDPOINT).json()
        assert data["scope"] == "global"
        assert data["time"] == {"enabled": True, "default_timezone": "Asia/Ho_Chi_Minh", "provider": "system"}
        assert "Asia/Tokyo" in data["timezones"]
        assert "time_integration" not in client.get("/api/config").json()["config"]
        assert client.get(ENDPOINT + "?guild_id=123").status_code == 400
        headers = _csrf(client)
        assert client.put(ENDPOINT, json={"enabled": False}, headers=headers).status_code == 403
        assert client.post("/api/auth/step-up/password", json={"password": PASSWORD}, headers=headers).status_code == 200
        assert client.put(ENDPOINT, json={"enabled": False}).status_code == 403
        headers = _csrf(client)
        for payload, status in [({"default_timezone": "CST"}, 400), ({"default_timezone": "Not/A/Zone"}, 400),
                                ({"provider": "https://example.test"}, 422), ({"enabled": "false"}, 422),
                                ({"enabled": None}, 400), ({"guild_id": "123"}, 422)]:
            assert client.put(ENDPOINT, json=payload, headers=headers).status_code == status
        patch = {"enabled": False, "default_timezone": "UTC+05:45", "provider": "timeapi"}
        saved = client.put(ENDPOINT, json=patch, headers=headers)
        assert saved.status_code == 200, saved.text
        assert saved.json()["persisted"] is True
        assert saved.json()["time"] == patch
        assert client.get(ENDPOINT).json()["time"] == patch
        reloaded = ConfigRepository(atlas_configured=True)
        await reloaded.attach_db(fake_db)
        assert reloaded.current["time_integration"] == patch
        assert client.put(ENDPOINT, json={"enabled": True}, headers=headers).json()["time"] == {**patch, "enabled": True}
        assert "ask-time-config" in client.get("/dashboard").text
        dashboard = client.get(f"/static/js/dashboard.js?v={ASSET_VERSION}")
        assert f"./features/config/timeConfig.js?v={ASSET_VERSION}" in dashboard.text

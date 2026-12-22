from __future__ import annotations

import copy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.web.app import create_dashboard_app

PASSWORD = "WeatherAdmin123!"
RULES_URL = "/api/weather-advisory-rules"


def _csrf(client: TestClient) -> dict[str, str]:
    response = client.get("/api/csrf-token")
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def _login(client: TestClient, username: str) -> None:
    response = client.post("/auth/login", json={"username": username, "password": PASSWORD}, headers=_csrf(client))
    assert response.status_code == 200, response.text


def _unlock(client: TestClient) -> None:
    response = client.post(
        "/api/auth/step-up/password", json={"password": PASSWORD}, headers=_csrf(client),
    )
    assert response.status_code == 200, response.text


def _draft(**overrides):
    value = {
        "name": "Heat threshold",
        "enabled": True,
        "severity": "high",
        "priority": 91,
        "tags": ["heat", "temperature"],
        "emoji": "🌡️",
        "condition_mode": "all",
        "conditions": [{
            "field": "temperature",
            "operator": "gte",
            "value": 35,
            "unit": "celsius",
            "scope": "hourly",
            "aggregation": "max",
            "window_hours": 24,
            "window_days": 0,
        }],
        "text": {"vi": "Nóng {value}{unit} · {rule_name}", "en": "Hot at {value}{unit} · {rule_name}"},
    }
    value.update(overrides)
    return value


@pytest.mark.asyncio
async def test_weather_advisory_dashboard_admin_stepup_and_csrf_contract(app_container, fake_db, fake_bot):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.weather_advisory_rule_repo.attach_db(fake_db)
    await app_container.auth_service.create_user("weather-admin", PASSWORD, role="admin")
    await app_container.auth_service.create_user("weather-operator", PASSWORD, role="operator")
    app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(app) as client:
        assert client.get(RULES_URL).status_code == 401
        _login(client, "weather-operator")
        assert client.get(RULES_URL).status_code == 403
        client.post("/auth/logout", headers=_csrf(client))
        _login(client, "weather-admin")
        capabilities = client.get(f"{RULES_URL}/capabilities")
        assert capabilities.status_code == 200
        assert capabilities.json()["limits"]["condition_nesting"] == 0
        assert "weather_code" in capabilities.json()["fields"]

        # Write calls require both the centrally-issued CSRF token and Admin Step-up.
        denied = client.post(RULES_URL, json=_draft(), headers=_csrf(client))
        assert denied.status_code == 403
        _unlock(client)
        bad_csrf = client.post(RULES_URL, json=_draft())
        assert bad_csrf.status_code == 403

        invalid_combo = _draft(conditions=[{
            "field": "humidity", "operator": "between", "value": 40, "value_to": 80,
            "unit": "celsius", "scope": "hourly", "aggregation": "max", "window_hours": 12,
        }])
        invalid = client.post(RULES_URL, json=invalid_combo, headers=_csrf(client))
        assert invalid.status_code == 422
        nested = client.post(
            RULES_URL,
            json={**_draft(), "conditions": [{"all": [{"field": "temperature"}]}]},
            headers=_csrf(client),
        )
        assert nested.status_code == 422


@pytest.mark.asyncio
async def test_weather_advisory_rules_persist_preview_conflict_state_delete_restore_and_audit(
    app_container, fake_db, fake_bot,
):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.weather_advisory_rule_repo.attach_db(fake_db)
    await app_container.auth_service.create_user("weather-admin", PASSWORD, role="admin")
    app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(app) as client:
        _login(client, "weather-admin")
        _unlock(client)
        created = client.post(RULES_URL, json=_draft(), headers=_csrf(client))
        assert created.status_code == 200, created.text
        created_data = created.json()
        assert created_data["persisted"] is True
        assert created_data["rule"]["id"].startswith("custom-")
        assert created_data["version"] == 2
        rule_id = created_data["rule"]["id"]

        persisted = fake_db["weather_advisory_rules"].docs[0]
        assert persisted["version"] == created_data["version"]
        assert persisted["custom_rules"][0]["name"] == "Heat threshold"
        listing = client.get(f"{RULES_URL}?q=heat&kind=custom")
        assert listing.status_code == 200
        assert listing.json()["rules"][0]["id"] == rule_id
        assert listing.json()["persistence"] == "connected"

        preview = client.post(f"{RULES_URL}/preview", json=_draft(), headers=_csrf(client))
        assert preview.status_code == 200
        assert preview.json()["source"] == "local-deterministic"
        assert "35" in preview.json()["preview"]["vi"]
        assert "35" in preview.json()["preview"]["en"]
        mention_safe = client.post(
            f"{RULES_URL}/preview",
            json=_draft(text={"vi": "Thông báo @everyone", "en": "Alert @here"}),
            headers=_csrf(client),
        )
        assert mention_safe.status_code == 200
        assert "@\u200beveryone" in mention_safe.json()["preview"]["vi"]
        xss = client.post(
            f"{RULES_URL}/preview",
            json=_draft(text={"vi": "<img src=x onerror=alert(1)>", "en": "<script>alert(1)</script>"}),
            headers=_csrf(client),
        )
        assert xss.status_code == 422
        expression = client.post(
            f"{RULES_URL}/preview",
            json=_draft(text={"vi": "{value.__class__}", "en": "{__import__}"}),
            headers=_csrf(client),
        )
        assert expression.status_code == 422

        sample = {
            "selected_rule_id": "__draft__",
            "draft": _draft(),
            "current": {"temperature": 36, "temperature_max": 36, "temperature_min": 29},
            "hourly": [{"temperature": 36}] * 24,
            "daily": [{"temperature_max": 36, "temperature_min": 29}] * 7,
        }
        tested = client.post(f"{RULES_URL}/test", json=sample, headers=_csrf(client))
        assert tested.status_code == 200, tested.text
        assert tested.json()["test"]["selected"]["matched"] is True
        assert tested.json()["test"]["competing"]

        stale = client.put(
            f"{RULES_URL}/{rule_id}",
            json={**_draft(name="Stale copy"), "version": 1},
            headers=_csrf(client),
        )
        assert stale.status_code == 409
        assert stale.json()["current_version"] == created_data["version"]
        assert fake_db["weather_advisory_rules"].docs[0]["custom_rules"][0]["name"] == "Heat threshold"

        updated = client.put(
            f"{RULES_URL}/{rule_id}",
            json={**_draft(name="Updated heat threshold"), "version": created_data["version"]},
            headers=_csrf(client),
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["persisted"] is True
        state = client.patch(
            f"{RULES_URL}/{rule_id}/state",
            json={"version": updated.json()["version"], "enabled": False, "priority": 88},
            headers=_csrf(client),
        )
        assert state.status_code == 200
        assert state.json()["rule"]["enabled"] is False
        assert state.json()["rule"]["priority"] == 88

        default_rule = next(item for item in client.get(RULES_URL).json()["rules"] if item["kind"] == "default")
        default_edit = client.put(
            f"{RULES_URL}/defaults/{default_rule['id']}",
            json={"version": state.json()["version"], "priority": 17, "text": {
                "vi": "Bản mặc định đã sửa", "en": "Edited default copy",
            }},
            headers=_csrf(client),
        )
        assert default_edit.status_code == 200
        restored = client.post(
            f"{RULES_URL}/defaults/{default_rule['id']}/restore",
            json={"version": default_edit.json()["version"]},
            headers=_csrf(client),
        )
        assert restored.status_code == 200
        assert restored.json()["rule"]["priority"] != 17

        delete = client.request(
            "DELETE",
            f"{RULES_URL}/{rule_id}?version={restored.json()['version']}",
            headers=_csrf(client),
        )
        assert delete.status_code == 200
        assert delete.json()["persisted"] is True
        assert fake_db["weather_advisory_rules"].docs[0]["custom_rules"] == []
        assert any(doc.get("section") == "weather" for doc in fake_db["audit_logs"].docs)


@pytest.mark.asyncio
async def test_weather_advisory_rule_write_failure_is_not_reported_as_saved(app_container, fake_db, fake_bot):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.weather_advisory_rule_repo.attach_db(fake_db)
    await app_container.auth_service.create_user("weather-admin", PASSWORD, role="admin")
    app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(app) as client:
        _login(client, "weather-admin")
        _unlock(client)
        before = copy.deepcopy(fake_db["weather_advisory_rules"].docs)
        fake_db["weather_advisory_rules"].fail_writes = True
        response = client.post(RULES_URL, json=_draft(), headers=_csrf(client))
        assert response.status_code == 503
        assert response.json()["code"] == "DATABASE_UNAVAILABLE"
        assert fake_db["weather_advisory_rules"].docs == before


def test_weather_advisory_rules_are_integrated_into_authenticated_dashboard():
    spa = Path("static/spa/dashboard.html").read_text(encoding="utf-8")
    dashboard = Path("static/js/dashboard.js").read_text(encoding="utf-8")
    controller = Path("static/js/features/weather/weatherAdvisoriesTab.js").read_text(encoding="utf-8")
    assert 'data-tab="weather-advisories"' in spa
    assert 'id="tab-weather-advisories"' in spa
    for element_id in (
        "weather-rules-status", "weather-rules-metadata", "weather-rules-search", "weather-rules-state",
        "weather-rule-editor", "weather-rule-condition-mode", "weather-rule-preview-vi",
        "weather-rule-preview-en", "weather-rule-test-result", "weather-rule-save",
    ):
        assert f'id="{element_id}"' in spa
    assert 'from "./features/weather/weatherAdvisoriesTab.js"' in dashboard
    assert '"weather-advisories"' in dashboard
    assert '"/api/weather-advisory-rules"' in controller
    assert "textContent" in controller
    assert "localStorage" not in controller and "sessionStorage" not in controller
    assert 'method: "DELETE"' in controller
    assert "response.persisted !== true" in controller
    assert "409" in controller or "CONFLICT" in controller

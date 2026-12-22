from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.features.weather.schemas import GeocodingCandidate, LocationSearchResult
from app.web.app import create_dashboard_app
from app.web.pages import ASSET_VERSION


PASSWORD = "WeatherAdmin123!"


def _csrf(client: TestClient) -> dict[str, str]:
    response = client.get("/api/csrf-token")
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def _login(client: TestClient, username: str) -> None:
    response = client.post(
        "/auth/login",
        json={"username": username, "password": PASSWORD},
        headers=_csrf(client),
    )
    assert response.status_code == 200, response.text


def _login_and_step_up(client: TestClient) -> None:
    _login(client, "weather-admin")
    response = client.post(
        "/api/auth/step-up/password",
        json={"password": PASSWORD},
        headers=_csrf(client),
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_weather_projection_is_admin_only_redacted_and_not_guild_scoped(app_container, fake_db, fake_bot):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.auth_service.create_user("weather-admin", PASSWORD, role="admin")
    await app_container.auth_service.create_user("weather-operator", PASSWORD, role="operator")
    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(web_app) as client:
        assert client.get("/api/config/weather").status_code == 401
        _login(client, "weather-operator")
        assert client.get("/api/config/weather").status_code == 403

        assert client.post("/auth/logout", headers=_csrf(client)).status_code in {200, 303}
        _login(client, "weather-admin")
        response = client.get("/api/config/weather")
        assert response.status_code == 200
        projection = response.json()["weather"]
        assert projection["default_location"] is None
        assert projection["fallback_city"] == "ho_chi_minh"
        assert "latitude" not in repr(projection)
        assert "longitude" not in repr(projection)
        assert "weather" not in client.get("/api/config").json()["config"]
        assert "guild_id" not in response.json()
        assert client.get("/api/config/weather?guild_id=123456789").status_code == 400


@pytest.mark.asyncio
async def test_weather_put_requires_unconditional_step_up_validates_audits_and_preserves_ask_session(
    app_container, fake_db, fake_bot,
):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.auth_service.create_user("weather-admin", PASSWORD, role="admin")
    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(web_app) as client:
        _login(client, "weather-admin")
        before = await app_container.config_service.get_config()
        assert "ask" not in app_container.auth_deps.get_locked_sections()
        headers = _csrf(client)
        response = client.put(
            "/api/config/weather",
            json={"enabled": False, "features": {"current": False}},
            headers=headers,
        )
        assert response.status_code == 403

        step_up = client.post("/api/auth/step-up/password", json={"password": PASSWORD}, headers=headers)
        assert step_up.status_code == 200
        headers = _csrf(client)
        updated = client.put(
            "/api/config/weather",
            json={"enabled": False, "features": {"current": False}, "forecast_days": 2},
            headers=headers,
        )
        assert updated.status_code == 422

        updated = client.put(
            "/api/config/weather",
            json={
                "enabled": False, "features": {"current": False}, "language": "en",
                "unit": "fahrenheit", "forecast_days": 7, "fallback_city": "hanoi",
            },
            headers=headers,
        )
        assert updated.status_code == 200
        result = updated.json()["weather"]
        assert result["enabled"] is False
        assert result["features"] == {"current": False, "forecast": True, "air_quality": True}
        assert (result["language"], result["unit"], result["forecast_days"], result["fallback_city"]) == (
            "en", "fahrenheit", 7, "hanoi",
        )
        assert client.get("/api/config/weather").json()["weather"] == result
        assert "latitude" not in repr(result)

        current = await app_container.config_service.get_config()
        assert current["ask"] == before["ask"]
        assert current["session"] == before["session"]
        assert any(doc.get("section") == "weather" for doc in fake_db["audit_logs"].docs)

        invalid_scope = client.put(
            "/api/config/weather",
            json={"guild_id": "123456789", "language": "vi"},
            headers=headers,
        )
        assert invalid_scope.status_code == 422
        reenabled = client.put("/api/config/weather", json={"enabled": True}, headers=headers)
        assert reenabled.status_code == 200
        assert client.get("/api/config/weather").json()["weather"] == {**result, "enabled": True, "status": {
            **result["status"], "ask_policy": "enabled",
        }}


@pytest.mark.asyncio
async def test_weather_location_search_and_selection_only_persist_verified_candidate(
    app_container, fake_db, fake_bot, monkeypatch,
):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.auth_service.create_user("weather-admin", PASSWORD, role="admin")
    candidate = GeocodingCandidate(
        name="Hanoi",
        admin="Hanoi",
        country="Vietnam",
        latitude=21.0285,
        longitude=105.8542,
        timezone="Asia/Ho_Chi_Minh",
        country_code="VN",
    )

    async def search_location(query: str) -> LocationSearchResult:
        assert query == "Hanoi"
        await app_container.weather_service._remember_candidates((candidate,))
        return LocationSearchResult(query=query, candidates=(candidate,))

    monkeypatch.setattr(app_container.weather_service, "search_location", search_location)
    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(web_app) as client:
        _login_and_step_up(client)
        headers = _csrf(client)
        search = client.post(
            "/api/config/weather/location-search",
            json={"query": "Hanoi"},
            headers=headers,
        )
        assert search.status_code == 200
        dto = search.json()["candidates"][0]
        assert dto["country"] == "Vietnam"
        assert dto["admin"] == "Hanoi"
        assert "latitude" not in dto and "longitude" not in dto and "timezone" not in dto
        assert client.post(
            "/api/config/weather/location-search",
            json={"query": "x" * 101},
            headers=headers,
        ).status_code == 422

        invalid = client.post(
            "/api/config/weather/location-resolve",
            json={"candidate_id": "not-a-selection-token"},
            headers=headers,
        )
        assert invalid.status_code == 400
        assert (await app_container.weather_config_repo.get_global())["default_location"] is None
        config_after_search = await app_container.config_service.get_config()
        assert "Hanoi" not in repr(config_after_search["weather"].get("default_location"))

        resolved = client.post(
            "/api/config/weather/location-resolve",
            json={"candidate_id": dto["candidate_id"]},
            headers=headers,
        )
        assert resolved.status_code == 200
        assert "latitude" not in repr(resolved.json()["location"])
        assert "longitude" not in repr(resolved.json()["location"])

        saved = client.put(
            "/api/config/weather",
            json={"default_location_id": resolved.json()["location"]["location_id"]},
            headers=headers,
        )
        assert saved.status_code == 200
        stored = (await app_container.weather_config_repo.get_global())["default_location"]
        assert stored["name"] == "Hanoi"
        assert stored["latitude"] == pytest.approx(21.0285)
        assert stored["longitude"] == pytest.approx(105.8542)
        assert stored["timezone"] == "Asia/Ho_Chi_Minh"
        assert saved.json()["weather"]["default_location"] == {
            "name": "Hanoi",
            "admin": "Hanoi",
            "country": "Vietnam",
            "timezone": "Asia/Ho_Chi_Minh",
        }
        assert client.get("/api/config/weather").json()["weather"]["default_location"] == saved.json()["weather"]["default_location"]

        forged_coordinates = client.put(
            "/api/config/weather",
            json={"default_location": {"latitude": 21.0, "longitude": 105.0}},
            headers=headers,
        )
        assert forged_coordinates.status_code == 422
        invalid_location_id = client.put(
            "/api/config/weather",
            json={"default_location_id": "not-a-weather-service-location"},
            headers=headers,
        )
        assert invalid_location_id.status_code == 400
        query_scope = client.post(
            "/api/config/weather/location-search?guild_id=123456789",
            json={"query": "Hanoi"},
            headers=headers,
        )
        assert query_scope.status_code == 400
        cleared = client.put("/api/config/weather", json={"default_location_id": None}, headers=headers)
        assert cleared.status_code == 200
        assert client.get("/api/config/weather").json()["weather"]["default_location"] is None


def test_weather_integration_fields_are_in_runtime_spa_and_controller():
    spa = Path("static/spa/dashboard.html").read_text(encoding="utf-8")
    dashboard = Path("static/js/dashboard.js").read_text(encoding="utf-8")
    controller = Path("static/js/features/config/weatherConfig.js").read_text(encoding="utf-8")
    assert 'id="ask-weather-config"' in spa
    for field in (
        "weather-ask-enabled",
        "weather-location-query",
        "weather-location-results",
        "weather-feature-current",
        "weather-feature-forecast",
        "weather-feature-air-quality",
        "weather-language",
        "weather-unit",
        "weather-forecast-days",
        "weather-fallback-city",
    ):
        assert f'id="{field}"' in spa
    assert 'from "./features/config/weatherConfig.js"' in dashboard
    assert "weatherConfig?.load()" in dashboard
    assert "${ENDPOINT}/location-search" in controller
    assert '"/api/config/weather"' in controller
    assert "default_location_id" in controller
    assert "${ENDPOINT}/location-resolve" in controller
    assert "/weatherconfig" in spa


def test_weather_modules_are_served_with_runtime_versioning(app_container, fake_bot):
    with TestClient(create_dashboard_app(app_container, get_bot=lambda: fake_bot)) as client:
        dashboard = client.get(f"/static/js/dashboard.js?v={ASSET_VERSION}")
        assert dashboard.status_code == 200
        assert f'./features/config/weatherConfig.js?v={ASSET_VERSION}' in dashboard.text
        assert f'./features/weather/weatherAdvisoriesTab.js?v={ASSET_VERSION}' in dashboard.text
        weather = client.get(f"/static/js/features/config/weatherConfig.js?v={ASSET_VERSION}")
        assert weather.status_code == 200
        assert "javascript" in weather.headers["content-type"]
        assert f'../../core/api.js?v={ASSET_VERSION}' in weather.text
        advisory = client.get(f"/static/js/features/weather/weatherAdvisoriesTab.js?v={ASSET_VERSION}")
        assert advisory.status_code == 200
        assert "weather-advisory-rules" in advisory.text

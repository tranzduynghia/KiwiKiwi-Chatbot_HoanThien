"""Coverage for static SPA entry shells, JSON bootstrap, and public legal reads."""
from __future__ import annotations

import pytest
from pathlib import Path
from fastapi.testclient import TestClient

from app.core.settings import DEFAULT_SYSTEM_PROMPT
from app.web.app import create_dashboard_app

_RawTestClient = TestClient


class TestClient(_RawTestClient):
    """Browser-like test client that obtains the SPA CSRF header for mutations."""

    def request(self, method, url, **kwargs):
        if str(method).upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            headers = dict(kwargs.get("headers") or {})
            if not any(key.lower() == "x-csrf-token" for key in headers):
                token_response = _RawTestClient.get(self, "/api/csrf-token")
                if token_response.is_success:
                    headers["X-CSRF-Token"] = token_response.json().get("csrf_token", "")
            kwargs["headers"] = headers
        return super().request(method, url, **kwargs)


@pytest.mark.asyncio
async def test_spa_shells_and_api_auth_boundaries(app_container, fake_db, fake_bot, monkeypatch):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.legal_doc_repo.attach_db(fake_db)
    await app_container.session_repo.attach_db(fake_db)
    await app_container.auth_service.create_user("spa_admin", "AdminPassword123!", role="admin")

    client = TestClient(create_dashboard_app(app_container, get_bot=lambda: fake_bot))
    public_tos = client.get("/api/legal/tos")
    assert public_tos.status_code == 200
    assert public_tos.json()["doc"]["body"]
    assert public_tos.json()["doc_key"] == "toslinks"
    public_meta = client.get("/api/public/meta")
    assert public_meta.status_code == 200
    assert "bot_avatar_url" in public_meta.json()
    assert "bot_display_name" in public_meta.json()
    monkeypatch.setenv("DISCORD_CLIENT_ID", "test-client-id")
    monkeypatch.delenv("DISCORD_CLIENT_SECRET", raising=False)
    assert client.get("/api/public/bootstrap").json()["discord_oauth_enabled"] is False
    assert client.get("/api/public/meta").json()["discord_enabled"] is False
    monkeypatch.setenv("DISCORD_CLIENT_SECRET", "test-client-secret")
    assert client.get("/api/public/bootstrap").json()["discord_oauth_enabled"] is True
    assert client.get("/api/public/meta").json()["discord_enabled"] is True
    assert client.get("/api/legal/public/terms").status_code == 200
    legal_shell = None
    for legal_path in ("/toslinks", "/legal", "/terms", "/policies", "/guidelines"):
        legal_response = client.get(legal_path)
        assert legal_response.status_code == 200
        assert legal_response.headers["content-type"].startswith("text/html")
        assert "Cache-Control" in legal_response.headers
        legal_shell = legal_response
    assert legal_shell is not None
    assert "/api/legal/tos" in legal_shell.text or "publicLegal.js" in legal_shell.text
    assert 'id="legal-dashboard-link"' not in legal_shell.text
    assert "data-theme-toggle" in legal_shell.text
    assert "<!--" not in legal_shell.text
    public_legal_js = (Path(__file__).resolve().parents[1] / "static/js/features/legal/publicLegal.js").read_text(encoding="utf-8")
    sanitizer_js = (Path(__file__).resolve().parents[1] / "static/js/core/sanitizeLegalHtml.js").read_text(encoding="utf-8")
    assert "sanitizeLegalHtml(doc.body)" in public_legal_js
    assert '"SCRIPT"' in sanitizer_js and '"SVG"' in sanitizer_js

    anonymous_shell = client.get("/dashboard")
    assert anonymous_shell.status_code == 200
    assert 'id="dashboard-bootstrap"' not in anonymous_shell.text
    assert client.get("/api/dashboard-bootstrap").status_code == 401
    assert client.get("/api/audit-logs").status_code == 401
    assert client.post("/auth/login", json={"username": "spa_admin", "password": "AdminPassword123!"}).status_code == 200
    dashboard_shell = client.get("/dashboard")
    assert dashboard_shell.status_code == 200
    assert 'id="dashboard-bootstrap"' not in dashboard_shell.text
    assert "spa_admin" not in dashboard_shell.text
    assert "tranzduynghia" not in dashboard_shell.text
    assert "Đang tải..." in dashboard_shell.text
    assert "Tài khoản" in dashboard_shell.text
    assert "ox-topbar-brand" not in dashboard_shell.text
    assert DEFAULT_SYSTEM_PROMPT not in dashboard_shell.text
    assert "/static/js/dashboard.js" in dashboard_shell.text
    dashboard_js = (Path(__file__).resolve().parents[1] / "static/js/dashboard.js").read_text(encoding="utf-8")
    assert 'apiFetch("/api/me"' in dashboard_js
    assert 'sanitizeHttpUrl(currentUser.avatar_url)' in dashboard_js
    assert "tranzduynghia" not in dashboard_js
    legacy_header = (Path(__file__).resolve().parents[1] / "templates/partials/header.html").read_text(encoding="utf-8")
    assert "tranzduynghia" not in legacy_header
    assert "user.username or 'Tài khoản'" in legacy_header

    bootstrap = client.get("/api/dashboard-bootstrap")
    assert bootstrap.status_code == 200
    assert bootstrap.json()["user"]["username"] == "spa_admin"
    assert bootstrap.json()["is_admin"] is True
    assert bootstrap.json()["default_system_prompt"] == DEFAULT_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_audit_search_uses_escaped_literal_query(app_container, fake_db, fake_bot):
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.session_repo.attach_db(fake_db)
    await app_container.auth_service.create_user("audit_admin", "AdminPassword123!", role="admin")
    app_container.audit_repo.enqueue({
        "at": "2026-12-18T00:00:00+00:00", "actor": "audit_admin", "actor_type": "password",
        "action": "update", "section": "ask", "summary": "literal [ marker", "changes": [],
    })
    app_container.audit_repo.enqueue({
        "at": "2026-12-17T00:00:00+00:00", "actor": "audit_admin", "actor_type": "password",
        "action": "update", "section": "ask", "summary": "plain marker", "changes": [],
    })

    client = TestClient(create_dashboard_app(app_container, get_bot=lambda: fake_bot))
    assert client.post("/auth/login", json={"username": "audit_admin", "password": "AdminPassword123!"}).status_code == 200
    literal_match = client.get("/api/audit-logs?section=ask&q=%5B")
    assert literal_match.status_code == 200
    assert [item["summary"] for item in literal_match.json()["items"]] == ["literal [ marker"]
    assert client.get("/api/audit-logs?section=ask&q=%2E").json()["items"] == []

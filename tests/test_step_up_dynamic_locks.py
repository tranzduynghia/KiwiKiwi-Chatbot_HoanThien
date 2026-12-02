"""Kiểm thử khóa động Step-up Auth (UI + API) và luồng Discord OAuth2 Step-up redirect/status."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.features.auth.dependencies import STEP_UP_COOKIE_NAME
from app.web.app import create_dashboard_app


@pytest.mark.asyncio
async def test_dynamic_locked_sections_omit_config_and_enforce_step_up(app_container, fake_db, fake_bot):
    """Khi bật khóa động cho prompt/ask/models/status, GET /api/config ẩn dữ liệu và các endpoint status/prompt trả 403 trước khi Step-up."""
    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.session_repo.attach_db(fake_db)
    await app_container.auth_service.create_user("admin", "AdminPass123!", role="admin")

    await app_container.config_service.update_config(
        {
            "security": {
                "locked_sections": ["perms", "sessions", "temp", "prompt", "ask", "models", "status"],
                "step_up_cooldown_sec": 60,
                "presence_interval_sec": 20,
            }
        },
        updated_by="test",
    )

    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)
    with TestClient(web_app) as client:
        assert client.post("/auth/login", json={"username": "admin", "password": "AdminPass123!"}).status_code == 200

        # Chưa Step-up -> GET /api/config ẩn dữ liệu nhạy cảm của các mục đang khóa
        cfg_locked = client.get("/api/config")
        assert cfg_locked.status_code == 200
        body_locked = cfg_locked.json()
        assert set(body_locked["locked_sections_omitted"]) == {"ask", "prompt", "models", "status"}
        assert "system_prompt" not in body_locked["config"]
        assert "ocr_instruction" not in body_locked["config"]
        assert "ask" not in body_locked["config"]
        assert "session" not in body_locked["config"]
        assert "models" not in body_locked["config"]
        assert "presence" not in body_locked["config"]
        assert "tunnel" not in body_locked["config"]
        assert body_locked["models_runtime"] == {}

        # Chưa Step-up -> GET /api/status và PUT /api/config/prompt đều trả 403 LOCKED
        st_locked = client.get("/api/status")
        assert st_locked.status_code == 403
        assert st_locked.json() == {"ok": False, "code": "LOCKED", "locked": True}

        pr_locked = client.put(
            "/api/config/prompt",
            json={"system_prompt": "Test", "ocr_instruction": "OCR", "append_current_date": True},
        )
        assert pr_locked.status_code == 403
        assert pr_locked.json() == {"ok": False, "code": "LOCKED", "locked": True}

        # Mở khóa Step-up bằng mật khẩu -> toàn bộ dữ liệu và endpoint hoạt động bình thường
        su = client.post("/api/auth/step-up/password", json={"password": "AdminPass123!"})
        assert su.status_code == 200

        cfg_open = client.get("/api/config")
        assert cfg_open.status_code == 200
        body_open = cfg_open.json()
        assert body_open["locked_sections_omitted"] == []
        assert "system_prompt" in body_open["config"]
        assert "ask" in body_open["config"]
        assert "models" in body_open["config"]
        assert "presence" in body_open["config"]

        assert client.get("/api/status").status_code == 200
        assert (
            client.put(
                "/api/config/prompt",
                json={"system_prompt": "Updated prompt", "ocr_instruction": "Updated OCR", "append_current_date": True},
            ).status_code
            == 200
        )


@pytest.mark.asyncio
async def test_discord_step_up_oauth2_prompt_and_temp_redirects(app_container, fake_db, fake_bot, monkeypatch):
    """Discord OAuth2 Step-up cho tab=prompt và tab=temp cấp cookie hợp lệ, /api/auth/step-up/status trả unlocked=True."""
    monkeypatch.setenv("DISCORD_CLIENT_ID", "1234567890")
    monkeypatch.setenv("DISCORD_CLIENT_SECRET", "oauth-secret-value")

    await app_container.sync_coordinator.attach_db(fake_db)
    await app_container.session_repo.attach_db(fake_db)
    await app_container.permission_service.upsert_permission(
        "1240503090185109536",
        label="Discord Admin",
        is_admin=True,
        can_dashboard=True,
        can_status=True,
    )
    await app_container.config_service.update_config(
        {"security": {"locked_sections": ["perms", "sessions", "temp", "prompt"]}},
        updated_by="test",
    )

    profile = {
        "id": "1240503090185109536",
        "username": "discord_admin",
        "global_name": "Discord Admin",
        "avatar": "",
    }

    async def fake_fetch_discord_user(**_kwargs):
        return dict(profile)

    monkeypatch.setattr(app_container.oauth_service, "fetch_discord_user", fake_fetch_discord_user)
    web_app = create_dashboard_app(app_container, get_bot=lambda: fake_bot)

    with TestClient(web_app) as client:
        # Đăng nhập Discord
        login_start = client.get("/auth/discord", follow_redirects=False)
        login_state = parse_qs(urlparse(login_start.headers["location"]).query)["state"][0]
        assert client.get(f"/auth/discord/callback?code=c1&state={login_state}", follow_redirects=False).status_code == 302

        # 1) Step-up cho tab=prompt
        su_prompt = client.get("/api/auth/step-up/discord?tab=prompt", follow_redirects=False)
        assert su_prompt.status_code == 302
        state_prompt = parse_qs(urlparse(su_prompt.headers["location"]).query)["state"][0]
        cb_prompt = client.get(f"/auth/discord/callback?code=c2&state={state_prompt}", follow_redirects=False)
        assert cb_prompt.status_code == 302
        assert cb_prompt.headers["location"] == "/dashboard?step_up=ok#prompt"
        assert STEP_UP_COOKIE_NAME in cb_prompt.headers.get("set-cookie", "").lower()

        status_res = client.get("/api/auth/step-up/status")
        assert status_res.status_code == 200
        assert status_res.json()["unlocked"] is True

        cfg_res = client.get("/api/config")
        assert cfg_res.status_code == 200
        assert cfg_res.json()["locked_sections_omitted"] == []
        assert "system_prompt" in cfg_res.json()["config"]

        # 2) Step-up cho tab=temp -> redirect kèm step_up_tab=temp#legal
        su_temp = client.get("/api/auth/step-up/discord?tab=temp", follow_redirects=False)
        assert su_temp.status_code == 302
        state_temp = parse_qs(urlparse(su_temp.headers["location"]).query)["state"][0]
        cb_temp = client.get(f"/auth/discord/callback?code=c3&state={state_temp}", follow_redirects=False)
        assert cb_temp.status_code == 302
        assert cb_temp.headers["location"] == "/dashboard?step_up=ok&step_up_tab=temp#legal"


def test_frontend_dynamic_lock_containers_and_no_sensitive_tabs_reference():
    """Đảm bảo dashboard.js không còn biến SENSITIVE_TABS lỗi thời và 6 template tab đều có đủ lock containers."""
    root = Path(__file__).resolve().parents[1]
    dashboard_js = (root / "static" / "js" / "dashboard.js").read_text(encoding="utf-8")
    assert "SENSITIVE_TABS" not in dashboard_js

    expected_partials = {
        "prompt": "templates/partials/prompt_config_tab.html",
        "ask": "templates/partials/ask_config_tab.html",
        "models": "templates/partials/models_tab.html",
        "legal": "templates/partials/legal_cms_tab.html",
        "audit": "templates/partials/audit_tab.html",
        "status": "templates/partials/status_tab.html",
    }
    for key, rel_path in expected_partials.items():
        html = (root / rel_path).read_text(encoding="utf-8")
        assert f'id="{key}-stepup-bar"' in html, f"Missing {key}-stepup-bar in {rel_path}"
        assert f'id="{key}-lock-overlay"' in html, f"Missing {key}-lock-overlay in {rel_path}"
        assert f'id="{key}-lockable-body"' in html, f"Missing {key}-lockable-body in {rel_path}"

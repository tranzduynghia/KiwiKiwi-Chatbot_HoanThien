"""Kiểm thử tính năng quản lý Model Gemini: metadata, chuỗi Auto, ghi đè và cooldown lỗi."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.core.settings import AppSettings
from app.main import build_gemini_http_options
from app.features.chat.gemini_service import GeminiChatService
from app.features.models.router import create_models_router
from app.features.models.cooldown import ModelCooldownTracker
from app.features.models.metadata import default_badge_for, is_stable, tier_of, version_of
from app.features.models.schemas import ModelsConfigPayload
from app.features.models.validators import normalize_model_id, sanitize_models_config


def test_model_metadata_helpers():
    """Kiểm tra trích xuất phiên bản, phân khúc, độ ổn định và nhãn mặc định của model."""
    assert version_of("gemini-2.5-flash-lite") == 2.5
    assert version_of("gemini-3.5-pro-preview") == 3.5
    assert tier_of("gemini-2.5-flash-lite") == "lite"
    assert tier_of("gemini-2.5-flash") == "flash"
    assert tier_of("gemini-3.5-pro") == "pro"
    assert is_stable("gemini-2.5-flash") is True
    assert is_stable("gemini-3-flash-preview") is False
    assert default_badge_for("gemini-3.5-pro") == "💳"
    assert default_badge_for("gemini-3-flash-preview") == "🧪"
    assert default_badge_for("gemini-2.5-flash") == "🆓"


def test_model_display_label_is_saved_as_api_id_and_separate_display_name():
    """Model labels become safe API IDs while the original label stays in UI metadata."""
    assert normalize_model_id("  Gemini 4 Helium  ") == "gemini-4-helium"
    assert normalize_model_id("models/Gemini/4?Helium") == "gemini-4-helium"

    clean = sanitize_models_config(
        ModelsConfigPayload(
            default_text_model="Gemini 4 Helium",
            auto_model_chain=["Gemini 4 Helium", "gemini-2.5-flash"],
            extra_models=["Gemini 4 Helium"],
        )
    )

    assert clean["default_text_model"] == "gemini-4-helium"
    assert clean["auto_model_chain"] == ["gemini-4-helium", "gemini-2.5-flash"]
    assert clean["extra_models"] == ["gemini-4-helium"]
    assert clean["overrides"]["gemini-4-helium"]["display_name"] == "Gemini 4 Helium"


@pytest.mark.asyncio
async def test_model_config_route_normalizes_display_label_before_saving(app_container):
    class _AuthDeps:
        def actor_label(self, _user):
            return "admin", "user"

        def actor_meta(self, _user):
            return {}

        def is_section_locked(self, _section):
            return False

        def inspect_step_up(self, *_args, **_kwargs):
            return False, None, None

        def require_section_unlocked(self, _section):
            return lambda: {}

        def require_admin_section_unlocked(self, _section):
            return lambda: {}

    router = create_models_router(
        app_container.model_registry,
        app_container.model_cooldowns,
        app_container.config_service,
        app_container.sync_coordinator,
        _AuthDeps(),
    )
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/config/models")
    request = Request({"type": "http", "method": "PUT", "path": "/api/config/models", "headers": []})

    response = await endpoint(
        ModelsConfigPayload(default_text_model="Gemini 4 Helium"),
        request,
        user={"username": "admin", "is_admin": True},
    )

    saved = app_container.config_repo.models_cfg()
    assert saved["default_text_model"] == "gemini-4-helium"
    assert saved["overrides"]["gemini-4-helium"]["display_name"] == "Gemini 4 Helium"
    assert response["models_runtime"]["auto_chain"][0] == "gemini-4-helium"


def test_gemini_http_options_keep_a_bounded_persistent_pool():
    settings = AppSettings(
        discord_token="test-token",
        gemini_api_key="test-key",
        session_secret="test-secret",
        outbound_proxy_url="http://127.0.0.1:40000",
    )

    options = build_gemini_http_options(settings)

    assert options.timeout == 30_000
    assert options.retry_options.attempts == 1
    assert options.async_client_args["limits"].max_keepalive_connections > 0
    assert options.async_client_args["limits"].keepalive_expiry == 15.0
    assert options.async_client_args["transport"].__class__.__name__ == "_GeminiAsyncHTTPTransport"


def test_auto_thinking_uses_a_small_budget_for_fast_chat_turns(app_container):
    service: GeminiChatService = app_container.gemini_service

    for model_id in ("gemini-3.1-flash-lite", "gemini-4-helium", "gemini-4-hydrogen"):
        configs = service.build_thinking_configs(model_id, "auto")
        assert configs[0][0] == "auto"
        assert str(configs[0][1].thinking_level).lower().endswith("minimal")
        assert configs[0][1].include_thoughts is False

    legacy_config = service.build_thinking_configs("gemini-2.5-flash", "auto")[0][1]
    assert legacy_config.thinking_budget == 1024


@pytest.mark.asyncio
async def test_model_config_response_does_not_wait_for_background_atlas_flush(app_container, monkeypatch):
    class _AuthDeps:
        def actor_label(self, _user):
            return "admin", "user"

        def actor_meta(self, _user):
            return {}

        def is_section_locked(self, _section):
            return False

        def inspect_step_up(self, *_args, **_kwargs):
            return False, None, None

        def require_section_unlocked(self, _section):
            return lambda: {}

        def require_admin_section_unlocked(self, _section):
            return lambda: {}

    router = create_models_router(
        app_container.model_registry,
        app_container.model_cooldowns,
        app_container.config_service,
        app_container.sync_coordinator,
        _AuthDeps(),
    )
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/config/models")
    request = Request({"type": "http", "method": "PUT", "path": "/api/config/models", "headers": []})
    flush_started = asyncio.Event()
    allow_flush = asyncio.Event()

    async def slow_flush():
        flush_started.set()
        await allow_flush.wait()

    app_container.sync_coordinator.db = object()
    monkeypatch.setattr(app_container.sync_coordinator, "flush_pending", slow_flush)
    try:
        response = await endpoint(
            ModelsConfigPayload(default_text_model="gemini-4-helium"),
            request,
            user={"username": "admin", "is_admin": True},
        )
        assert app_container.config_repo.models_cfg()["default_text_model"] == "gemini-4-helium"
        assert response["config"]["models"]["default_text_model"] == "gemini-4-helium"
        await asyncio.wait_for(flush_started.wait(), timeout=1.0)
    finally:
        allow_flush.set()
        await app_container.config_service.flush_background_updates()


@pytest.mark.asyncio
async def test_gemini_service_normalizes_display_label_before_generate_content(app_container):
    """A display label passed through `/ask` reaches google-genai only as a safe ID."""
    called_models: list[str] = []

    async def generate_content(*, model, **_kwargs):
        called_models.append(model)
        return SimpleNamespace(text="ok")

    app_container.gemini_service.set_client(
        SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    )
    _response, _thinking, used_model, _errors = await app_container.gemini_service.call_with_fallback(
        ["Gemini 4 Helium"],
        [],
        system=None,
        thinking_level=None,
        web_search=False,
    )

    assert called_models == ["gemini-4-helium"]
    assert used_model == "gemini-4-helium"


@pytest.mark.asyncio
async def test_usage_stats_snapshot_shows_model_display_name(app_container, fake_bot):
    await app_container.config_service.update_config(
        {"models": {"overrides": {"gemini-4-helium": {"display_name": "Gemini 4 Helium"}}}},
        updated_by="admin",
    )
    app_container.usage_stats.record("gemini-4-helium", True, ["chat"])

    snapshot = await app_container.monitoring_service.build_status_snapshot(fake_bot)

    assert snapshot["stats"]["daily_models"] == {"Gemini 4 Helium": 1}
    assert app_container.usage_stats.daily_models["gemini-4-helium"] == 1


@pytest.mark.asyncio
async def test_model_registry_refresh_auto_chain_and_choices(app_container):
    """Kiểm tra lọc model chat từ API, tính chuỗi Auto và áp dụng ẩn/hiện + overrides."""
    await app_container.model_registry.refresh()
    discovered_ids = [item.id for item in app_container.model_registry.text]
    assert "gemini-embedding-001" not in discovered_ids
    assert "gemini-3.5-flash" in discovered_ids

    # Chuỗi Auto mặc định: lite mới nhất -> flash mới nhất -> auto_last_model
    chain = app_container.model_registry.auto_chain()
    assert chain == ["gemini-2.5-flash-lite", "gemini-3.5-flash", "gemini-4-hydrogen"]

    # Cấu hình ghi đè tên hiển thị, tag và ẩn model
    await app_container.config_service.update_config(
        {
            "models": {
                "overrides": {
                    "gemini-3.5-flash": {"display_name": "Flash 3.5 Tùy Chỉnh", "tag": "⚡"},
                    "gemini-2.5-pro": {"hidden": False},
                }
            }
        },
        updated_by="admin",
    )
    choices_map = {item.id: item for item in app_container.model_registry.choices()}
    assert choices_map["gemini-3.5-flash"].display == "Flash 3.5 Tùy Chỉnh"
    assert choices_map["gemini-3.5-flash"].badge == "⚡"
    # Dù hide_pro_models=True và gemini-2.5-pro có trong hidden_models, override hidden=False vẫn ưu tiên hiện
    assert "gemini-2.5-pro" in choices_map


def test_model_cooldown_tracker_rules():
    """Kiểm tra tính thời gian cooldown cho TimeoutError, 404, 429 và xóa cooldown."""
    tracker = ModelCooldownTracker()
    err_429_retry = SimpleNamespace(code=429, message="Rate limit exceeded, retry in 12.5s")
    err_429_zero = SimpleNamespace(code=429, message="Quota limit: 0 for this tier")
    err_404 = SimpleNamespace(code=404, message="Model not found")

    assert tracker.cooldown_seconds(asyncio.TimeoutError()) == 60.0
    assert tracker.cooldown_seconds(err_429_retry) == 13.5
    assert tracker.cooldown_seconds(err_429_zero) == 3600.0
    assert tracker.cooldown_seconds(err_404) == 6 * 3600.0

    tracker.mark_failure("gemini-2.5-flash", err_429_retry)
    assert tracker.cooldown_left("gemini-2.5-flash") > 0
    assert tracker.clear_all() == 1
    assert tracker.cooldown_left("gemini-2.5-flash") == 0.0

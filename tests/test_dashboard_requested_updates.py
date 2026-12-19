"""Hồi quy có phạm vi cho timeout, khóa tab, Google Fonts và form đăng nhập."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import shutil
import subprocess
import tempfile

import pytest
from fastapi import Response
from starlette.requests import Request

from app.features.auth.dependencies import AuthDependencies
from app.features.config.router import create_config_router
import app.features.config.router as config_router_module
from app.features.legal.sanitizer import (
    build_google_fonts_stylesheet_urls,
    extract_google_font_families,
    sanitize_legal_html,
)

ROOT = Path(__file__).resolve().parents[1]


def policy_auth(locked):
    auth = AuthDependencies.__new__(AuthDependencies)
    auth._config_repo = SimpleNamespace(current_config={
        "security": {"locked_sections": locked, "step_up_cooldown_sec": 120},
    })
    return auth


@pytest.mark.asyncio
async def test_disabled_sections_skip_step_up_but_dashboard_never_does():
    auth = policy_auth([])
    calls = []
    auth._require_valid_step_up = lambda *args, **kwargs: calls.append(kwargs)
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    for section in ("perms", "sessions", "temp", "temp-page", "legal"):
        assert not auth.is_section_locked(section)
        assert await auth.require_section_unlocked(section)(request, Response(), {"role": "operator"}) == {"role": "operator"}
    assert calls == []
    for section in ("dashboard-settings", "dashboard_settings", "security"):
        assert auth.is_section_locked(section)
        await auth.require_section_unlocked(section)(request, Response(), {})
    assert len(calls) == 3
    auth._config_repo.current_config["security"]["locked_sections"] = ["sessions", "temp"]
    assert auth.is_section_locked("sessions")
    assert auth.is_section_locked("temp-page")
    assert auth.get_step_up_cooldown_seconds() == 120


@pytest.mark.asyncio
async def test_ui_policy_returns_only_minimal_dynamic_settings():
    auth = policy_auth([])
    service = SimpleNamespace(get_config=AsyncMock(return_value={
        "security": {"presence_interval_sec": 95}, "password": "not-for-ui",
    }))
    router = create_config_router(service, SimpleNamespace(), AsyncMock(), auth)
    route = next(route for route in router.routes if route.path == "/api/dashboard-security-policy")
    response = Response()
    result = await route.endpoint(response=response, _user={"role": "operator"})
    assert result == {"locked_sections": [], "step_up_cooldown_sec": 120, "presence_interval_sec": 95}
    assert response.headers["cache-control"] == "no-store"
    assert route.dependant.dependencies  # Không phải endpoint công khai.


@pytest.mark.asyncio
@pytest.mark.parametrize("grant_valid", [True, False])
async def test_saving_settings_returns_policy_only_with_live_grant(monkeypatch, grant_valid):
    auth = policy_auth(["sessions"])
    renewals = []
    auth._require_valid_step_up = lambda request, response, **kw: renewals.append(kw)
    monkeypatch.setattr(config_router_module, "has_current_step_up", lambda *args: grant_valid)
    updated = {"presence": {"auto_rotate": True}}
    service = SimpleNamespace(update_config=AsyncMock(return_value=updated))
    sync = SimpleNamespace(sync_status=lambda: {})
    router = create_config_router(service, sync, AsyncMock(), auth)
    route = next(route for route in router.routes if route.path == "/api/dashboard-settings" and "PUT" in route.methods)
    payload = SimpleNamespace(locked_sections=[], step_up_cooldown_sec=120, presence_interval_sec=95, presence_auto_rotate=True, changes={})
    request = Request({"type": "http", "method": "PUT", "path": "/api/dashboard-settings", "headers": []})
    result = await route.endpoint(payload, request, Response(), {"username": "admin", "auth_type": "password"})
    if grant_valid:
        assert result["locked_sections"] == []
        assert result["step_up_cooldown_sec"] == 120
        assert result["presence_interval_sec"] == 95
    else:
        assert result == {"ok": True, "applied_presence_live": False, "sync": {}}
    assert renewals == ([{"renew": True}] if grant_valid else [])


@pytest.mark.parametrize("font", ["Be Vietnam Pro", "Lora", "Playfair Display", "Merriweather"])
def test_google_font_roundtrip_and_quote_entities(font):
    raw = f'<p><span style="font-family: &quot;{font}&quot;, sans-serif; color: #123456">Tiếng Việt</span></p>'
    cleaned = sanitize_legal_html(raw)
    assert font in cleaned
    assert extract_google_font_families(cleaned) == [font]
    assert extract_google_font_families(sanitize_legal_html(cleaned)) == [font]
    urls = build_google_fonts_stylesheet_urls(cleaned)
    assert len(urls) == 1
    assert urls[0].startswith("https://fonts.googleapis.com/css2?family=")
    assert font.replace(" ", "+") in urls[0]


def test_google_font_extraction_is_bounded_and_ignores_text_and_injection():
    content = '<p>font-family: Fake Font</p>' + ''.join(
        f'<span style="font-family: Font {i}, sans-serif">x</span>' for i in range(30)
    )
    assert extract_google_font_families(content) == [f"Font {i}" for i in range(8)]
    for value in ("url(https://evil.example/font)", "expression(alert(1))", "Roboto\\3b color:red", "Roboto{color:red}"):
        assert "font-family" not in sanitize_legal_html(f'<span style="font-family: {value}">x</span>')


def run_node(source):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js không có trong môi trường kiểm thử")
    with tempfile.TemporaryDirectory(prefix="kiwikiwi-node-") as temp_dir:
        script = Path(temp_dir) / "test.mjs"
        script.write_text(source, encoding="utf-8")
        result = subprocess.run([node, str(script)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr


def test_google_font_input_names_urls_and_untrusted_hosts():
    source = (ROOT / "static/js/features/legal/legalQuill.js").read_text(encoding="utf-8")
    source = source.replace(
        'import { positionViewportPopover } from "../../core/customSelect.js";',
        "const positionViewportPopover = () => {};",
    )
    module_url = "data:text/javascript;base64,"
    import base64
    module_url += base64.b64encode(source.encode()).decode()
    run_node(f'''
      import assert from 'node:assert/strict';
      const {{ parseGoogleFontInput }} = await import({json.dumps(module_url)});
      assert.deepEqual(parseGoogleFontInput('Be Vietnam Pro').families, ['Be Vietnam Pro']);
      assert.deepEqual(parseGoogleFontInput('https://fonts.googleapis.com/css2?family=Lora:wght@400;700&family=Roboto&display=swap').families, ['Lora', 'Roboto']);
      assert.deepEqual(parseGoogleFontInput('https://fonts.googleapis.com/css?family=Lora|Roboto').families, ['Lora', 'Roboto']);
      for (const input of ['https://fonts.googleapis.com.evil.test/css2?family=Lora', 'http://fonts.googleapis.com/css?family=Lora', 'https://evil.test/css?family=Lora', 'https://fonts.googleapis.com/other?family=Lora', 'https://user@fonts.googleapis.com/css?family=Lora', 'Roboto; color:red', 'url(evil)', '']) {{
        assert.throws(() => parseGoogleFontInput(input));
      }}
    ''')


def test_targeted_javascript_syntax_and_validation_templates():
    files = [
        "static/js/core/stepUp.js", "static/js/core/confirmSave.js", "static/js/dashboard.js",
        "static/js/features/auth/login.js", "static/js/features/config/dashboardSettingsTab.js",
        "static/js/features/config/presenceCard.js", "static/js/features/legal/legalQuill.js",
        "static/js/features/legal/legalCmsTab.js", "static/js/features/legal/tempDraftPage.js",
    ]
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js không có trong môi trường kiểm thử")
    for file in files:
        result = subprocess.run([node, "--input-type=module", "--check"], input=(ROOT / file).read_text(encoding="utf-8"), capture_output=True, text=True, encoding="utf-8", timeout=10)
        assert result.returncode == 0, file + result.stderr
    for file, form_id in [("templates/login.html", "login-form"), ("templates/partials/step_up_modal.html", "stepup-password-form")]:
        text = (ROOT / file).read_text(encoding="utf-8")
        assert f'<form id="{form_id}" novalidate' in text


def test_step_up_runtime_dynamic_locks_timeout_and_empty_password():
    source = (ROOT / "static/js/core/stepUp.js").read_text(encoding="utf-8")
    source = "\n".join(line for line in source.splitlines() if not line.startswith("import "))
    run_node('''
      import assert from 'node:assert/strict';
      const fields = new Map();
      function field(id) {
        if (!fields.has(id)) fields.set(id, {
          value: '', textContent: '', listeners: {}, attrs: {},
          style: { removeProperty() {} },
          classList: { add() {}, remove() {}, contains() { return true; } },
          addEventListener(event, fn) { this.listeners[event] = fn; },
          setAttribute(key, val) { this.attrs[key] = val; },
          removeAttribute(key) { delete this.attrs[key]; },
          focus() { this.focused = true; },
          replaceChildren() {},
        });
        return fields.get(id);
      }
      const timeoutLabel = field('timeout');
      globalThis.document = {
        getElementById: field, addEventListener() {},
        querySelectorAll(selector) { return selector === '[data-stepup-timeout]' ? [timeoutLabel] : []; },
      };
      globalThis.window = { addEventListener() {}, removeEventListener() {} };
      const apiRequest = () => { throw new Error('Empty form must not call API'); };
      const showToast = () => {};
    ''' + source + '''
      const controller = createStepUpController({ lockedSections: [], timeoutSeconds: 120 });
      assert.equal(controller.isSectionLocked('perms'), false);
      assert.equal(controller.isSectionLocked('sessions'), false);
      assert.equal(controller.isSectionLocked('temp-page'), false);
      assert.equal(controller.isSectionLocked('dashboard-settings'), true);
      controller.bindEvents();
      assert.equal(timeoutLabel.textContent, '120');
      controller.setTimeoutSeconds(180);
      assert.equal(timeoutLabel.textContent, '180');
      controller.setLockedSections(['sessions', 'temp']);
      assert.equal(controller.isSectionLocked('temp-page'), true);
      assert.equal(controller.isSectionLocked('sessions'), true);
      await field('stepup-password-form').listeners.submit({ preventDefault() {} });
      assert.equal(field('stepup-password-input').attrs['aria-invalid'], 'true');
      assert.equal(field('stepup-password-input').focused, true);
      assert.match(field('stepup-error').textContent, /Vui lòng nhập mật khẩu/);
      field('stepup-password-input').listeners.input();
      assert.equal(field('stepup-password-input').attrs['aria-invalid'], undefined);
    ''')


def test_login_runtime_required_fields_and_clear_on_input():
    source = (ROOT / "static/js/features/auth/login.js").read_text(encoding="utf-8")
    source = "\n".join(line for line in source.splitlines() if not line.startswith("import "))
    run_node('''
      import assert from 'node:assert/strict';
      const fields = new Map();
      function field(id) {
        if (!fields.has(id)) fields.set(id, {
          value: '', textContent: '', listeners: {}, attrs: {},
          style: { removeProperty() {} },
          classList: { add() {}, remove() {}, toggle() {} },
          addEventListener(event, fn) { this.listeners[event] = fn; },
          setAttribute(key, val) { this.attrs[key] = val; },
          removeAttribute(key) { delete this.attrs[key]; },
          focus() { this.focused = true; },
        });
        return fields.get(id);
      }
      globalThis.document = { getElementById: field, body: { dataset: {} } };
      globalThis.window = { location: { hash: '' }, addEventListener() {} };
      globalThis.fetch = () => { throw new Error('Required input missing: no network allowed'); };
      const initThemeSwitcher = () => {};
    ''' + source + '''
      const submit = field('login-form').listeners.submit;
      await submit({ preventDefault() {} });
      assert.equal(field('client-error').textContent, 'Vui lòng nhập tên đăng nhập.');
      assert.equal(field('username').focused, true);
      assert.equal(field('password').attrs['aria-invalid'], 'true');
      field('username').value = 'admin';
      field('username').listeners.input();
      assert.equal(field('username').attrs['aria-invalid'], undefined);
      await submit({ preventDefault() {} });
      assert.equal(field('client-error').textContent, 'Vui lòng nhập mật khẩu.');
      assert.equal(field('password').focused, true);
      field('password').value = 'x';
      field('password').listeners.input();
      assert.equal(field('password').attrs['aria-invalid'], undefined);
    ''')


def test_presence_runtime_custom_interval_labels_and_preview_timer():
    source = (ROOT / "static/js/features/config/presenceCard.js").read_text(encoding="utf-8")
    source = "\n".join(line for line in source.splitlines() if not line.startswith("import "))
    run_node('''
      import assert from 'node:assert/strict';
      const fields = new Map();
      function field(id) {
        if (!fields.has(id)) fields.set(id, {
          value: '', textContent: '', checked: false,
          classList: { add() {}, remove() {}, toggle() {} },
        });
        return fields.get(id);
      }
      globalThis.document = { getElementById: field, querySelectorAll() { return []; } };
      let timerMs = 0;
      globalThis.setInterval = (_callback, ms) => { timerMs = ms; return 1; };
      globalThis.clearInterval = () => {};
      const escapeHtml = (text) => text;
    ''' + source + '''
      const card = createPresenceCardController({});
      card.fill({ security: { presence_interval_sec: 95 }, presence: {
        status: 'online', custom_status: 'Xin chào', activity_type: 'playing', activity_text: 'Game', auto_rotate: true,
      }});
      assert.match(field('presence-rotate-label').textContent, /mỗi 95s/);
      assert.match(field('presence-mode-hint').textContent, /mỗi 95 giây/);
      assert.equal(field('presence-preview-mode-badge').textContent.includes('95s · 1/2'), true);
      assert.equal(timerMs, 95000);
      card.setRotationInterval(120);
      assert.match(field('presence-rotate-label').textContent, /mỗi 120s/);
      assert.equal(timerMs, 120000);
    ''')

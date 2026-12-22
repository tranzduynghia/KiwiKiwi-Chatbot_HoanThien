/**
 * Điểm vào điều phối toàn bộ các tab tính năng, sidebar Oxfin, thanh tìm kiếm và Step-up Auth trên Web Dashboard.
 * - Zero Prefetch: KHÔNG bao giờ gọi API cho tab 'Phân quyền & Admin' hoặc 'Tra cứu phiên chat' khi chưa xác thực Step-up.
 * - Background polling 1s chỉ cập nhật RAM/CPU/Ping/Audit (KHÔNG bao giờ chạm endpoint nhạy cảm).
 */

import { apiFetch, apiRequest, sanitizeHttpUrl, setStepUpRefreshedHandler, setStepUpRequiredHandler, showToast } from "./core/api.js";
import { initCustomSelects } from "./core/customSelect.js";
import { createStepUpController } from "./core/stepUp.js";
import { initThemeSwitcher } from "./core/themeSwitcher.js";
import { createAuditTabController } from "./features/audit/auditTab.js";
import { createAskConfigTabController } from "./features/config/askConfigTab.js";
import { createDashboardSettingsTabController } from "./features/config/dashboardSettingsTab.js";
import { createPresenceCardController } from "./features/config/presenceCard.js";
import { createPromptConfigTabController } from "./features/config/promptConfigTab.js";
import { createTunnelCardController } from "./features/config/tunnelCard.js";
import { createWeatherConfigController } from "./features/config/weatherConfig.js";
import { createWeatherAdvisoriesTabController } from "./features/weather/weatherAdvisoriesTab.js";
import { createTimeConfigController } from "./features/config/timeConfig.js";
import { createLegalCmsTabController, initWebTosConsentGate } from "./features/legal/legalCmsTab.js";
import { createModelsTabController } from "./features/models/modelsTab.js";
import { createStatusTabController } from "./features/monitoring/statusTab.js";
import { createPermissionsTabController } from "./features/permissions/permissionsTab.js";
import { createSessionsTabController } from "./features/sessions/sessionsTab.js";

initThemeSwitcher();

document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  let action;
  try {
    action = new URL(form.action, window.location.href);
  } catch {
    return;
  }
  if (action.origin !== window.location.origin || action.pathname !== "/auth/logout") return;
  event.preventDefault();
  const submit = form.querySelector('button[type="submit"]');
  if (submit) submit.disabled = true;
  try {
    await apiFetch(action.pathname, { method: "POST", body: "{}" });
    window.location.replace("/login");
  } catch (error) {
    if (submit) submit.disabled = false;
    showToast(error?.message || "Không thể đăng xuất. Vui lòng thử lại.", false);
  }
});

const rawBootstrap = await apiFetch("/api/dashboard-bootstrap", { cache: "no-store" });
const bootstrap = {
  ...rawBootstrap,
  defaultSystemPrompt: rawBootstrap.default_system_prompt || "",
  defaultOcrInstruction: rawBootstrap.default_ocr_instruction || "",
  isAdmin: Boolean(rawBootstrap.is_admin),
  authType: rawBootstrap.auth_type || "password",
  discordOauthEnabled: Boolean(rawBootstrap.discord_oauth_enabled),
  stepUpTimeoutSeconds: Number(rawBootstrap.step_up_timeout_seconds) || 60,
  lockedSections: Array.isArray(rawBootstrap.locked_sections) ? rawBootstrap.locked_sections : ["perms", "sessions", "temp"],
};

const VALID_TABS = new Set(["status", "ask", "weather-advisories", "prompt", "models", "perms", "sessions", "legal", "audit", "dashboard-settings"]);
const DYNAMIC_LOCKABLE_TABS = ["prompt", "ask", "models", "legal", "audit", "status"];
const TAB_ALIASES = {
  admin: "perms",
  permissions: "perms",
  session: "sessions",
  security: "dashboard-settings",
  weather: "ask",
  "weather-rules": "weather-advisories",
};

function normalizeTabName(rawTab) {
  const cleaned = String(rawTab || "").trim().toLowerCase().replace(/^#/, "");
  const mapped = TAB_ALIASES[cleaned] || cleaned;
  return VALID_TABS.has(mapped) ? mapped : "status";
}

const SYSTEM_POLL_INTERVAL_MS = 1000;
const GEMINI_INITIAL_DELAY_MS = 200;
const GEMINI_POLL_INTERVAL_MS = 15000;
let activeTab = "status";
let systemPollTimer = null;
let geminiPollTimer = null;
let geminiInitialTimer = null;

let tunnelCard;
let permissionsTab;
let sessionsTab;
let dashboardSettingsTab;
let weatherConfig;
let weatherAdvisories;
let timeConfig;

function loadAskIntegrations() {
  weatherConfig?.load();
  timeConfig?.load();
}

const statusTab = createStatusTabController({
  onTunnelTelemetry: (telemetry) => {
    if (tunnelCard) tunnelCard.renderTelemetry(telemetry);
  },
});
const legalCmsTab = createLegalCmsTabController({
  isAdmin: Boolean(bootstrap.isAdmin),
  isStepUpUnlocked: () => !stepUp.isSectionLocked("temp") || stepUp.isUnlocked(),
  onRequestUnlock: (tab, opts) => stepUp.openModal(tab, opts),
});
const auditTab = createAuditTabController();

const stepUp = createStepUpController({
  authType: bootstrap.authType || "password",
  timeoutSeconds: Number(bootstrap.stepUpTimeoutSeconds) || 60,
  lockedSections: Array.isArray(bootstrap.lockedSections) ? bootstrap.lockedSections : ["perms", "sessions", "temp"],
  getActiveTab: () => (activeTab === "legal" && legalCmsTab.isTempActive() ? "temp" : activeTab),
  onLockAll: () => {
    weatherConfig?.syncAccess();
    weatherAdvisories?.syncAccess();
    timeConfig?.syncAccess();
    if (permissionsTab && stepUp.isSectionLocked("perms")) permissionsTab.destroyAndLock();
    if (sessionsTab && stepUp.isSectionLocked("sessions")) sessionsTab.destroyAndLock();
    if (legalCmsTab && stepUp.isSectionLocked("temp")) legalCmsTab.lockTempIfActive();
    if (dashboardSettingsTab) dashboardSettingsTab.destroyAndLock();
    syncDynamicSectionLocks({ clearOnLock: true });
  },
  onUnlockedTab: (tab, afterUnlock) => {
    weatherConfig?.syncAccess();
    weatherAdvisories?.syncAccess();
    timeConfig?.syncAccess();
    syncDynamicSectionLocks({ clearOnLock: false });
    if (tab === "perms") {
      permissionsTab.loadPermissions();
    } else if (tab === "sessions") {
      if (typeof afterUnlock === "function") {
        afterUnlock();
      } else {
        sessionsTab.searchSessions(0);
      }
    } else if (tab === "temp") {
      if (typeof afterUnlock === "function") {
        afterUnlock();
      } else {
        legalCmsTab.loadPage("temp");
      }
    } else if (tab === "dashboard-settings") {
      if (dashboardSettingsTab) dashboardSettingsTab.loadSettings();
    } else if (tab === "legal") {
      legalCmsTab.onTabActivated();
    } else if (tab === "audit") {
      auditTab.loadAuditLogs({ silent: false });
    } else if (tab === "prompt" || tab === "ask" || tab === "models") {
      loadConfig();
      if (tab === "ask") {
        loadAskIntegrations();
        if (typeof afterUnlock === "function") afterUnlock();
      }
    } else if (tab === "status") {
      statusTab.loadStatus(false, { silent: false });
      loadConfig();
    }
  },
});

setStepUpRequiredHandler(() => {
  stepUp.lock({ notifyServer: false, openModalIfSensitive: true, reason: "server_403" });
});

setStepUpRefreshedHandler((expiresInSec) => {
  stepUp.refreshExpiration(expiresInSec);
});

dashboardSettingsTab = createDashboardSettingsTabController({
  isAdmin: Boolean(bootstrap.isAdmin),
  isStepUpUnlocked: () => stepUp.isUnlocked(),
  onRequestUnlock: (tab) => stepUp.openModal(tab),
  onSettingsUpdated: (res) => {
    if (res && Array.isArray(res.locked_sections)) {
      stepUp.setLockedSections(res.locked_sections);
    }
    if (res && Number(res.step_up_cooldown_sec)) {
      stepUp.setTimeoutSeconds(Number(res.step_up_cooldown_sec));
    }
    if (res && Number(res.presence_interval_sec)) {
      presenceCard.setRotationInterval(res.presence_interval_sec);
    }
    syncDynamicSectionLocks({ clearOnLock: true });
    loadConfig();
    if (!stepUp.isSectionLocked("status") || stepUp.isUnlocked()) {
      statusTab.loadStatus(false, { silent: true });
    }
  },
});

permissionsTab = createPermissionsTabController({
  isAdmin: Boolean(bootstrap.isAdmin),
  isStepUpUnlocked: () => !stepUp.isSectionLocked("perms") || stepUp.isUnlocked(),
  onRequestUnlock: (tab) => stepUp.openModal(tab),
});

sessionsTab = createSessionsTabController({
  isStepUpUnlocked: () => !stepUp.isSectionLocked("sessions") || stepUp.isUnlocked(),
  onRequestUnlock: (tab) => stepUp.openModal(tab),
});

let askConfigTab;
let presenceCard;
let promptConfigTab;
let modelsTab;

function syncDynamicSectionLocks({ clearOnLock = false } = {}) {
  const unlocked = stepUp.isUnlocked();
  DYNAMIC_LOCKABLE_TABS.forEach((key) => {
    const shouldLock = stepUp.isSectionLocked(key) && !unlocked;
    const bodyEl = document.getElementById(`${key}-lockable-body`);
    const actionsEl = document.getElementById(`${key}-lockable-header-actions`);
    const overlayEl = document.getElementById(`${key}-lock-overlay`);

    if (bodyEl) {
      bodyEl.classList.toggle("hidden", shouldLock);
      bodyEl.inert = shouldLock;
    }
    if (actionsEl) {
      actionsEl.classList.toggle("hidden", shouldLock);
      actionsEl.inert = shouldLock;
    }
    if (overlayEl) {
      if (shouldLock) {
        overlayEl.classList.remove("hidden");
        if (!overlayEl.hasChildNodes()) {
          stepUp.renderLockCard(overlayEl, { tab: key });
        }
      } else {
        overlayEl.classList.add("hidden");
        if (overlayEl.hasChildNodes()) {
          overlayEl.replaceChildren();
        }
      }
    }

    if (shouldLock && clearOnLock) {
      if (key === "prompt" && promptConfigTab) promptConfigTab.clearSensitiveData();
      if (key === "ask" && askConfigTab) {
        askConfigTab.clearSensitiveData();
        weatherConfig?.clear();
        timeConfig?.clear();
      }
      if (key === "models" && modelsTab) modelsTab.clearSensitiveData();
      if (key === "audit" && auditTab) auditTab.clearSensitiveData();
    }
  });
}

async function loadConfig() {
  try {
    const data = await apiRequest("/api/config");
    const cfg = data.config || {};
    const omitted = new Set(Array.isArray(data.locked_sections_omitted) ? data.locked_sections_omitted : []);
    const updatedEl = document.getElementById("hdr-updated");
    if (updatedEl && cfg.updated_at) {
      updatedEl.textContent = `Cập nhật: ${new Date(cfg.updated_at).toLocaleString("vi-VN")} · ${cfg.updated_by || "system"}`;
    }

    if (!omitted.has("ask")) askConfigTab.fill(cfg);
    if (!omitted.has("status")) {
      presenceCard.fill(cfg);
      tunnelCard.fill(cfg);
    }
    if (!omitted.has("prompt")) promptConfigTab.fill(cfg);
    if (!omitted.has("models")) modelsTab.fill(cfg, data.models_runtime);
  } catch (err) {
    showToast("Không tải được cấu hình: " + err.message, false);
  }
}

async function refreshAll() {
  await loadConfig();
  await statusTab.loadStatus(false);
}

askConfigTab = createAskConfigTabController({
  onConfigSaved: loadConfig,
});
weatherConfig = createWeatherConfigController({
  isAdmin: bootstrap.isAdmin,
  isUnlocked: () => stepUp.isUnlocked(),
  requestUnlock: (afterUnlock) => stepUp.openModal("ask", { force: true, afterUnlock }),
});
weatherAdvisories = createWeatherAdvisoriesTabController({
  isAdmin: bootstrap.isAdmin,
  isUnlocked: () => stepUp.isUnlocked(),
  requestUnlock: (afterUnlock) => stepUp.openModal("ask", { force: true, afterUnlock }),
});
timeConfig = createTimeConfigController({
  isAdmin: bootstrap.isAdmin,
  isUnlocked: () => stepUp.isUnlocked(),
  requestUnlock: (afterUnlock) => stepUp.openModal("ask", { force: true, afterUnlock }),
});
presenceCard = createPresenceCardController({ onConfigSaved: loadConfig });
tunnelCard = createTunnelCardController({
  isAdmin: Boolean(bootstrap.isAdmin),
  onConfigSaved: loadConfig,
});
promptConfigTab = createPromptConfigTabController({
  defaultSystemPrompt: bootstrap.defaultSystemPrompt || "",
  defaultOcrInstruction: bootstrap.defaultOcrInstruction || "",
  onConfigSaved: loadConfig,
});
modelsTab = createModelsTabController({ onRefreshAll: refreshAll });

function activateTab(
  targetTab,
  { skipAutoLoad = false, updateHash = true, afterUnlock = null, stepUpError = "", suppressModal = false } = {}
) {
  const safeTab = normalizeTabName(targetTab);
  const isTabChanged = activeTab !== safeTab;
  activeTab = safeTab;

  const mainEl = document.querySelector("main");
  if (mainEl) {
    mainEl.dataset.activeTab = safeTab;
  }

  document.querySelectorAll(".tab-btn").forEach((item) => {
    item.dataset.active = String(item.dataset.tab === safeTab);
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    const isTarget = panel.id === `tab-${safeTab}`;
    panel.classList.toggle("hidden", !isTarget);
    if (isTarget) {
      panel.classList.remove("ox-tab-enter");
      if (isTabChanged) {
        void panel.offsetWidth;
        panel.classList.add("ox-tab-enter");
      }
    }
  });
  document.body.classList.remove("sidebar-mobile-open");

  if (updateHash && window.location.hash !== `#${safeTab}`) {
    window.history.replaceState(null, "", `#${safeTab}`);
  }

  syncDynamicSectionLocks({ clearOnLock: false });

  if (stepUp.isSectionLocked(safeTab)) {
    if (!stepUp.isUnlocked()) {
      if (!suppressModal) {
        stepUp.openModal(safeTab, { errorMessage: stepUpError, afterUnlock });
      }
      return;
    }
    if (skipAutoLoad) return;
    if (safeTab === "perms") {
      permissionsTab.loadPermissions();
    } else if (safeTab === "sessions") {
      if (typeof afterUnlock === "function") {
        afterUnlock();
      } else {
        sessionsTab.searchSessions(0);
      }
    } else if (safeTab === "dashboard-settings") {
      dashboardSettingsTab.loadSettings();
    } else if (safeTab === "legal") {
      legalCmsTab.onTabActivated();
    } else if (safeTab === "audit") {
      auditTab.loadAuditLogs({ silent: false });
    } else if (safeTab === "prompt" || safeTab === "ask" || safeTab === "models") {
      loadConfig();
      if (safeTab === "ask") loadAskIntegrations();
    } else if (safeTab === "weather-advisories") {
      weatherAdvisories?.load();
    } else if (safeTab === "status") {
      statusTab.loadStatus(false, { silent: false });
    }
    return;
  }

  if (skipAutoLoad) return;
  if (safeTab === "ask") {
    loadAskIntegrations();
  } else if (safeTab === "weather-advisories") {
    weatherAdvisories?.load();
  } else if (safeTab === "perms") {
    permissionsTab.loadPermissions();
  } else if (safeTab === "sessions") {
    if (typeof afterUnlock === "function") afterUnlock();
    else sessionsTab.searchSessions(0);
  } else if (safeTab === "legal") {
    legalCmsTab.onTabActivated();
  } else if (safeTab === "audit") {
    auditTab.loadAuditLogs({ silent: false });
  }
}

// Nhịp 1000ms (1s): CHỈ cập nhật RAM, CPU, Discord Ping, Uptime & Audit (TUYỆT ĐỐI không poll mục nhạy cảm khi đang khóa)
function runSystemPollTick() {
  if (document.hidden) return;
  if (!stepUp.isSectionLocked("status") || stepUp.isUnlocked()) {
    statusTab.loadStatus(false, { silent: true });
  }
  if (activeTab === "audit" && (!stepUp.isSectionLocked("audit") || stepUp.isUnlocked())) {
    auditTab.loadAuditLogs({ silent: true });
  }
}

function runGeminiLatencyTick() {
  if (document.hidden) return;
  if (!stepUp.isSectionLocked("status") || stepUp.isUnlocked()) {
    statusTab.loadStatus(true, { silent: true });
  }
}

function stopBackgroundPolling() {
  if (systemPollTimer !== null) {
    clearInterval(systemPollTimer);
    systemPollTimer = null;
  }
  if (geminiPollTimer !== null) {
    clearInterval(geminiPollTimer);
    geminiPollTimer = null;
  }
  if (geminiInitialTimer !== null) {
    clearTimeout(geminiInitialTimer);
    geminiInitialTimer = null;
  }
}

function startBackgroundPolling({ scheduleInitialGemini = false } = {}) {
  stopBackgroundPolling();
  const toggleEl = document.getElementById("auto-refresh-toggle");
  if (toggleEl && !toggleEl.checked) return;
  if (document.hidden) return;

  systemPollTimer = setInterval(runSystemPollTick, SYSTEM_POLL_INTERVAL_MS);
  geminiPollTimer = setInterval(runGeminiLatencyTick, GEMINI_POLL_INTERVAL_MS);

  if (scheduleInitialGemini) {
    geminiInitialTimer = setTimeout(() => {
      geminiInitialTimer = null;
      runGeminiLatencyTick();
    }, GEMINI_INITIAL_DELAY_MS);
  }
}

function applyInitialCardEntrance() {
  document.querySelectorAll("#tab-status .card, #tab-status .ox-kpi-card").forEach((el, idx) => {
    el.style.animationDelay = `${Math.min(idx * 35, 240)}ms`;
    el.classList.add("ox-enter");
  });
}

function bindShellControls() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", (event) => {
      event.preventDefault();
      activateTab(btn.dataset.tab);
    });
  });

  window.addEventListener("hashchange", () => {
    const rawHash = window.location.hash.replace(/^#/, "");
    if (!rawHash) return;
    const normalized = normalizeTabName(rawHash);
    if (VALID_TABS.has(normalized)) {
      activateTab(normalized, { updateHash: normalized !== rawHash });
    }
  });

  const autoToggle = document.getElementById("auto-refresh-toggle");
  if (autoToggle) {
    autoToggle.addEventListener("change", () => {
      if (autoToggle.checked) {
        startBackgroundPolling();
      } else {
        stopBackgroundPolling();
      }
    });
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopBackgroundPolling();
    } else {
      const toggleEl = document.getElementById("auto-refresh-toggle");
      if (!toggleEl || toggleEl.checked) {
        runSystemPollTick();
        startBackgroundPolling();
      }
    }
  });

  const toggleBtn = document.getElementById("btn-toggle-sidebar");
  const backdrop = document.getElementById("sidebar-backdrop");
  if (toggleBtn) {
    toggleBtn.addEventListener("click", () => {
      if (window.innerWidth < 1024) {
        document.body.classList.toggle("sidebar-mobile-open");
      } else {
        document.body.classList.toggle("sidebar-collapsed");
      }
    });
  }
  if (backdrop) {
    backdrop.addEventListener("click", () => document.body.classList.remove("sidebar-mobile-open"));
  }

  const searchToggle = document.getElementById("btn-global-search");
  const topbar = document.querySelector(".ox-dashboard-topbar");
  if (searchToggle && topbar) {
    searchToggle.addEventListener("click", () => {
      const isOpen = topbar.classList.toggle("search-open");
      searchToggle.setAttribute("aria-expanded", String(isOpen));
      if (isOpen) document.getElementById("global-search")?.focus();
    });
    document.addEventListener("click", (event) => {
      if (!topbar.contains(event.target)) {
        topbar.classList.remove("search-open");
        searchToggle.setAttribute("aria-expanded", "false");
      }
    });
  }

  const profileMenu = document.getElementById("profile-menu");
  if (profileMenu) {
    document.addEventListener("click", (event) => {
      if (!profileMenu.contains(event.target)) profileMenu.removeAttribute("open");
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        profileMenu.removeAttribute("open");
        topbar?.classList.remove("search-open");
        searchToggle?.setAttribute("aria-expanded", "false");
      }
    });
  }

  const topRefreshBtn = document.getElementById("btn-topbar-refresh");
  if (topRefreshBtn) {
    topRefreshBtn.addEventListener("click", () => refreshAll());
  }
  const topAuditBtn = document.getElementById("btn-topbar-audit");
  if (topAuditBtn) {
    topAuditBtn.addEventListener("click", () => activateTab("audit"));
  }

  const globalSearch = document.getElementById("global-search");
  if (globalSearch) {
    globalSearch.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      const raw = globalSearch.value.trim();
      const q = raw.toLowerCase();
      if (!q) return;
      if (q.includes("gemini") || q.includes("model") || q.includes("flash") || q.includes("pro")) {
        activateTab("models");
        const modSearch = document.getElementById("mod-search");
        if (modSearch) {
          modSearch.value = raw;
          modSearch.dispatchEvent(new Event("input"));
        }
      } else if (q.includes("prompt") || q.includes("ocr") || q.includes("system")) {
        activateTab("prompt");
      } else if (q.includes("ask") || q.includes("cooldown")) {
        activateTab("ask");
      } else if (q.includes("perm") || q.includes("admin") || q.includes("user") || q.includes("quyền")) {
        activateTab("perms");
      } else if (q.includes("tos") || q.includes("legal") || q.includes("điều khoản") || q.includes("chính sách")) {
        activateTab("legal");
      } else if (q.includes("audit") || q.includes("log") || q.includes("nhật ký")) {
        activateTab("audit");
      } else {
        activateTab("sessions", {
          afterUnlock: () => sessionsTab.setQueryAndSearch(raw),
        });
      }
      topbar?.classList.remove("search-open");
      searchToggle?.setAttribute("aria-expanded", "false");
    });
  }
}

function labelResponsiveTableCells(root = document) {
  root.querySelectorAll("table").forEach((table) => {
    const labels = Array.from(table.querySelectorAll("thead th"), (th) => th.textContent.trim());
    if (!labels.length) return;
    table.querySelectorAll("tbody tr").forEach((row) => {
      Array.from(row.cells).forEach((cell, index) => {
        if (cell.colSpan > 1) return;
        const label = labels[index] || "Details";
        if (cell.dataset.label !== label) cell.dataset.label = label;
      });
    });
  });
}

function observeResponsiveTables() {
  const root = document.querySelector(".ox-main-wrapper");
  if (!root) return;
  labelResponsiveTableCells(root);
  const observer = new MutationObserver((records) => {
    records.forEach((record) => {
      record.addedNodes.forEach((node) => {
        if (node.nodeType !== Node.ELEMENT_NODE) return;
        if (node.matches("table") || node.querySelector("table")) labelResponsiveTableCells(node);
        const table = node.closest("table");
        if (table) labelResponsiveTableCells(table);
      });
    });
  });
  observer.observe(root, { childList: true, subtree: true });
}

async function initDashboard() {
  document.getElementById("btn-stepup-discord")?.classList.toggle("hidden", !bootstrap.discordOauthEnabled);
  document.getElementById("stepup-discord-disabled")?.classList.toggle("hidden", bootstrap.discordOauthEnabled);
  apiFetch("/api/me", { cache: "no-store" })
    .then((response) => updateDashboardProfile(response?.user || {}))
    .catch(() => updateDashboardProfile({}));
  try {
    const policy = await apiRequest("/api/dashboard-security-policy", { cache: "no-store" });
    stepUp.setLockedSections(policy.locked_sections);
    stepUp.setTimeoutSeconds(policy.step_up_cooldown_sec);
    presenceCard.setRotationInterval(policy.presence_interval_sec);
  } catch {
    // Không có chính sách mới: giữ khóa mặc định an toàn từ bootstrap.
  }
  initCustomSelects();
  bindShellControls();
  observeResponsiveTables();
  stepUp.bindEvents();
  statusTab.bindEvents();
  askConfigTab.bindEvents();
  presenceCard.bindEvents();
  tunnelCard.bindEvents();
  promptConfigTab.bindEvents();
  modelsTab.bindEvents();
  permissionsTab.bindEvents();
  sessionsTab.bindEvents();
  auditTab.bindEvents();

  applyInitialCardEntrance();
  document.body.classList.remove("spa-booting");

  syncDynamicSectionLocks({ clearOnLock: false });

  const callbackOutcome = stepUp.handleCallbackQueryParams();
  const rawInitialHash = window.location.hash.replace(/^#/, "");
  const initialTab = rawInitialHash ? normalizeTabName(rawInitialHash) : "status";

  if (callbackOutcome.status === "ok") {
    const syncTargetTab = callbackOutcome.targetSubTab === "temp" ? "temp" : initialTab;
    activateTab(initialTab, { skipAutoLoad: true, suppressModal: true, updateHash: initialTab !== rawInitialHash });
    const unlockedNow = await stepUp.syncStatusFromServer(syncTargetTab);
    if (unlockedNow) {
      if (initialTab === "ask") loadAskIntegrations();
      showToast("Đã xác thực thành công qua Discord.", true);
    } else if (stepUp.isSectionLocked(syncTargetTab)) {
      stepUp.openModal(syncTargetTab);
    } else if (initialTab === "ask") {
      loadAskIntegrations();
    }
  } else if (callbackOutcome.status === "error") {
    const target = initialTab === "ask" || stepUp.isSectionLocked(initialTab) ? initialTab : "perms";
    showToast(callbackOutcome.errorMessage, false);
    activateTab(target, { updateHash: target !== rawInitialHash, stepUpError: callbackOutcome.errorMessage });
  } else {
    await stepUp.syncStatusFromServer(initialTab);
    syncDynamicSectionLocks({ clearOnLock: false });
    if (initialTab !== "status" || stepUp.isSectionLocked("status")) {
      activateTab(initialTab, { updateHash: initialTab !== rawInitialHash });
    }
  }

  if (!stepUp.isSectionLocked("status") || stepUp.isUnlocked()) {
    statusTab.loadStatus(false, { silent: false });
  }
  loadConfig();
  startBackgroundPolling({ scheduleInitialGemini: true });
  initWebTosConsentGate();
}

function updateDashboardProfile(currentUser) {
  const profile = document.querySelector(".ox-profile-trigger");
  if (profile) {
    const name = currentUser.display_name || currentUser.username || "Tài khoản";
    const isAdmin = typeof currentUser.is_admin === "boolean" ? currentUser.is_admin : bootstrap.isAdmin;
    const avatarUrl = sanitizeHttpUrl(currentUser.avatar_url);
    const nameEl = profile.querySelector(".ox-profile-name");
    if (nameEl) nameEl.textContent = name;
    profile.setAttribute("aria-label", `Hồ sơ ${name}`);
    const avatar = profile.querySelector("img, .ox-avatar-fallback");
    if (avatarUrl) {
      const img = document.createElement("img");
      img.src = avatarUrl;
      img.alt = "";
      img.className = "ox-avatar-fallback object-cover";
      avatar?.replaceWith(img);
    } else if (avatar) {
      avatar.textContent = (name[0] || "A").toUpperCase();
    }
    const identity = document.querySelector(".ox-profile-identity");
    if (identity) {
      const identityName = identity.querySelector("span:first-child");
      const identityRole = identity.querySelector("span:last-child");
      if (identityName) identityName.textContent = name;
      if (identityRole) {
        identityRole.textContent = isAdmin ? "Admin" : "Operator";
        identityRole.classList.toggle("text-rose-400", isAdmin);
        identityRole.classList.toggle("text-[#8b95a7]", !isAdmin);
      }
    }
  }
}

initDashboard();

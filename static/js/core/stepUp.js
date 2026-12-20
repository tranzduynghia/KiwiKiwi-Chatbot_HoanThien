/**
 * Bộ điều khiển Step-up Authentication phía giao diện:
 * - Theo dõi tương tác người dùng thực (pointerdown, throttled mousemove, keydown, scroll, touchstart) bằng delta Date.now()
 * - Tự động khóa sau 60 giây nhàn rỗi hoặc khi bấm "Khóa ngay"
 * - Gọi POST /api/auth/step-up/lock, xóa sạch state JS & hủy DOM qua replaceChildren()
 * - Hiển thị bộ đếm ngược thời gian thực ("Tự khóa sau 58s") + nút "Khóa ngay" khi đã mở khóa
 */

import { apiRequest, getCsrfToken, showToast } from "./api.js";
import { closeModalAnimated, openModalAnimated } from "./modalTransition.js";

const TAB_LABELS = {
  perms: "Phân quyền & Admin",
  sessions: "Tra cứu phiên chat",
  temp: "Trang nháp (/temp)",
  "temp-page": "Trang nháp (/temp)",
  "dashboard-settings": "Cấu hình Dashboard",
  legal: "Điều khoản & Pháp lý",
  audit: "Nhật ký chỉnh sửa",
  ask: "Cấu hình /ask",
  prompt: "System Instruction",
  models: "Model Gemini",
  status: "Trạng thái Bot",
};

const ALL_BAR_TABS = [
  "perms",
  "sessions",
  "temp",
  "dashboard-settings",
  "legal",
  "audit",
  "ask",
  "prompt",
  "models",
  "status",
];

const ERROR_MESSAGES = {
  cancelled: "Bạn đã hủy xác thực lại bằng Discord.",
  missing_params: "Thiếu tham số xác thực từ Discord OAuth2.",
  invalid_state: "Trạng thái OAuth2 không hợp lệ hoặc đã hết hạn. Vui lòng thử lại.",
  session_mismatch: "Phiên đăng nhập không khớp với yêu cầu xác thực.",
  oauth_failed: "Không thể xác thực với Discord OAuth2. Vui lòng thử lại.",
  discord_mismatch: "Tài khoản Discord vừa đăng nhập KHÔNG trùng khớp với tài khoản đang đăng nhập Dashboard.",
  not_discord: "Phiên hiện tại không sử dụng đăng nhập Discord.",
  oauth_not_configured: "Discord OAuth2 chưa được cấu hình trên máy chủ.",
};

const LOCK_ICON_SVG = `
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect>
    <path d="M7 11V7a5 5 0 0 1 10 0v4"></path>
  </svg>
`;

const SHIELD_LOCK_SVG = `
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
    <rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect>
    <path d="M7 11V7a5 5 0 0 1 10 0v4"></path>
  </svg>
`;

export function buildLockCardElement({
  title,
  description,
  buttonId = "",
  buttonText = "Xác thực để mở khóa",
  headingTag = "h3",
  onUnlockClick,
} = {}) {
  const card = document.createElement("div");
  card.className = "stepup-lock-card text-center max-w-lg mx-auto space-y-4";

  const iconWrap = document.createElement("div");
  iconWrap.className = "stepup-shield-icon inline-flex items-center justify-center w-12 h-12 mx-auto";
  iconWrap.setAttribute("aria-hidden", "true");
  iconWrap.innerHTML = SHIELD_LOCK_SVG;

  const heading = document.createElement(headingTag === "h2" ? "h2" : "h3");
  heading.className = "text-base font-semibold stepup-text-primary";
  heading.textContent = title || "Mục này đang được khóa";

  const desc = document.createElement("p");
  desc.className = "text-xs stepup-text-muted leading-relaxed";
  desc.textContent =
    description ||
    "Mục này yêu cầu xác thực lại danh tính (Step-up Auth) trước khi xem hoặc chỉnh sửa. Phiên tự khóa sau thời gian nhàn rỗi.";

  const btn = document.createElement("button");
  btn.type = "button";
  if (buttonId) btn.id = buttonId;
  btn.className = "btn-primary stepup-btn-radius text-xs px-4 py-2 inline-flex items-center gap-1.5";
  btn.innerHTML = `${LOCK_ICON_SVG}<span></span>`;
  btn.querySelector("span").textContent = buttonText;
  if (typeof onUnlockClick === "function") {
    btn.addEventListener("click", onUnlockClick);
  }

  card.appendChild(iconWrap);
  card.appendChild(heading);
  card.appendChild(desc);
  card.appendChild(btn);
  return card;
}

export function createStepUpController({
  authType = "password",
  timeoutSeconds = 60,
  lockedSections = ["perms", "sessions", "temp"],
  getActiveTab,
  onLockAll,
  onUnlockedTab,
}) {
  let currentTimeoutSec = Math.max(15, Math.min(300, Number(timeoutSeconds) || 60));
  let idleTimeoutMs = currentTimeoutSec * 1000;
  let lockedSet = new Set(Array.isArray(lockedSections) ? lockedSections.map((s) => String(s).toLowerCase()) : ["perms", "sessions", "temp"]);
  let unlocked = false;
  let lastActivityAt = 0;
  let lastPingAt = 0;
  let pingInFlight = false;
  let countdownInterval = null;
  let lastMouseMoveAt = 0;
  let activityListenersAttached = false;
  let pendingTargetTab = "perms";
  let pendingAfterUnlock = null;
  let modalTransitionToken = 0;
  let modalCloseTimer = null;
  let modalCloseCleanup = null;

  function isSectionLocked(tab) {
    if (tab === "dashboard-settings") return true;
    if (tab === "temp-page") tab = "temp";
    return lockedSet.has(String(tab || "").toLowerCase());
  }

  function isSensitiveTab(tab) {
    return isSectionLocked(tab);
  }

  function setTimeoutSeconds(sec) {
    currentTimeoutSec = Math.max(15, Math.min(300, Number(sec) || 60));
    idleTimeoutMs = currentTimeoutSec * 1000;
    renderTimeoutLabels();
    if (unlocked) {
      lastActivityAt = Date.now();
      updateCountdownBadges();
    }
  }

  function setLockedSections(list) {
    lockedSet = new Set(Array.isArray(list) ? list.map((s) => String(s).toLowerCase()) : ["perms", "sessions", "temp"]);
    renderStepUpBars();
  }

  function renderTimeoutLabels() {
    document.querySelectorAll("[data-stepup-timeout]").forEach((el) => {
      el.textContent = String(currentTimeoutSec);
    });
  }

  function getRemainingSeconds() {
    if (!unlocked || lastActivityAt <= 0) return 0;
    const elapsedMs = Math.max(0, Date.now() - lastActivityAt);
    return Math.max(0, Math.ceil((idleTimeoutMs - elapsedMs) / 1000));
  }

  function updateCountdownBadges() {
    const remaining = getRemainingSeconds();
    document.querySelectorAll("[data-stepup-countdown]").forEach((el) => {
      el.textContent = `Tự khóa sau ${remaining}s`;
    });
  }

  function renderStepUpBars() {
    const remaining = getRemainingSeconds();
    ALL_BAR_TABS.forEach((tab) => {
      const bar = document.getElementById(`${tab}-stepup-bar`);
      if (!bar) return;
      bar.replaceChildren();
      if (!unlocked || !isSectionLocked(tab)) return;

      const badge = document.createElement("span");
      badge.className = "stepup-countdown-badge font-mono";
      badge.setAttribute("aria-live", "polite");

      const dot = document.createElement("span");
      dot.className = "inline-block w-2 h-2 rounded-full bg-amber-400";
      dot.setAttribute("aria-hidden", "true");

      const text = document.createElement("span");
      text.dataset.stepupCountdown = "true";
      text.textContent = `Tự khóa sau ${remaining}s`;

      badge.appendChild(dot);
      badge.appendChild(text);

      const lockBtn = document.createElement("button");
      lockBtn.type = "button";
      lockBtn.className = "stepup-lock-btn";
      lockBtn.textContent = "Khóa ngay";
      lockBtn.addEventListener("click", () => {
        lock({ notifyServer: true, openModalIfSensitive: true, reason: "manual" });
      });

      bar.appendChild(badge);
      bar.appendChild(lockBtn);
    });
  }

  function isEditableTextTarget(target) {
    const el = document.activeElement && document.activeElement !== document.body ? document.activeElement : target;
    if (!el || typeof el.closest !== "function") return false;
    if (el.closest("#stepup-modal")) return false;
    if (el.isContentEditable) return true;
    const tag = String(el.tagName || "").toUpperCase();
    if (tag === "TEXTAREA") return !el.disabled && !el.readOnly;
    if (tag === "INPUT") {
      if (el.disabled || el.readOnly) return false;
      const type = String(el.type || "text").toLowerCase();
      return !["checkbox", "radio", "button", "submit", "reset", "file", "range", "color", "hidden"].includes(type);
    }
    return false;
  }

  async function maybePingServer(now) {
    const minIntervalMs = Math.max(5000, Math.floor(idleTimeoutMs / 3));
    if (pingInFlight || now - lastPingAt < minIntervalMs) return;
    pingInFlight = true;
    lastPingAt = now;
    try {
      const resp = await fetch("/api/auth/step-up/ping", {
        method: "POST",
        credentials: "same-origin",
        redirect: "manual",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": await getCsrfToken() },
      });
      if (resp.status === 403) {
        const errData = await resp.json().catch(() => ({}));
        if (errData && (errData.code === "LOCKED" || errData.locked === true)) {
          lock({ notifyServer: false, openModalIfSensitive: true, reason: "server_403" });
        }
        return;
      }
      if (resp.ok) {
        const expHeader = Number(resp.headers.get("x-step-up-expires-in"));
        if (Number.isFinite(expHeader) && expHeader > 0) {
          refreshExpiration(expHeader);
        }
      }
    } catch {
      // Bỏ qua lỗi mạng tạm thời khi ping gia hạn
    } finally {
      pingInFlight = false;
    }
  }

  function refreshExpiration(expiresInSeconds) {
    if (!unlocked) return;
    const sec = Number(expiresInSeconds);
    if (!Number.isFinite(sec) || sec <= 0) return;
    setTimeoutSeconds(sec);
    lastActivityAt = Date.now();
    updateCountdownBadges();
  }

  function onRealActivity(event) {
    if (!unlocked || lastActivityAt <= 0) return;
    const now = Date.now();
    if (event && event.type === "keydown") {
      if (!isEditableTextTarget(event.target)) return;
    }
    if (event && event.type === "mousemove") {
      if (now - lastMouseMoveAt < 500) return;
      lastMouseMoveAt = now;
    }
    if (now - lastActivityAt >= idleTimeoutMs) {
      lock({ notifyServer: true, openModalIfSensitive: true, reason: "timeout" });
      return;
    }
    lastActivityAt = now;
    updateCountdownBadges();
    maybePingServer(now);
  }

  function attachActivityListeners() {
    if (activityListenersAttached) return;
    activityListenersAttached = true;
    window.addEventListener("pointerdown", onRealActivity, { passive: true });
    window.addEventListener("mousemove", onRealActivity, { passive: true });
    window.addEventListener("keydown", onRealActivity, { passive: true });
    window.addEventListener("scroll", onRealActivity, { passive: true, capture: true });
    window.addEventListener("touchstart", onRealActivity, { passive: true });
  }

  function detachActivityListeners() {
    if (!activityListenersAttached) return;
    activityListenersAttached = false;
    window.removeEventListener("pointerdown", onRealActivity);
    window.removeEventListener("mousemove", onRealActivity);
    window.removeEventListener("keydown", onRealActivity);
    window.removeEventListener("scroll", onRealActivity, true);
    window.removeEventListener("touchstart", onRealActivity);
  }

  function stopCountdownTimer() {
    if (countdownInterval !== null) {
      clearInterval(countdownInterval);
      countdownInterval = null;
    }
  }

  function startCountdownTimer() {
    stopCountdownTimer();
    countdownInterval = setInterval(() => {
      if (!unlocked || lastActivityAt <= 0) {
        stopCountdownTimer();
        return;
      }
      const elapsedMs = Date.now() - lastActivityAt;
      if (elapsedMs >= idleTimeoutMs) {
        lock({ notifyServer: true, openModalIfSensitive: true, reason: "timeout" });
        return;
      }
      updateCountdownBadges();
    }, 250);
  }

  function showModalError(message) {
    const errEl = document.getElementById("stepup-error");
    if (!errEl) return;
    if (!message) {
      errEl.textContent = "";
      errEl.classList.add("hidden");
      return;
    }
    errEl.textContent = message;
    errEl.classList.remove("hidden");
  }

  function clearPendingModalClose() {
    if (modalCloseTimer !== null) {
      clearTimeout(modalCloseTimer);
      modalCloseTimer = null;
    }
    if (modalCloseCleanup) {
      modalCloseCleanup();
      modalCloseCleanup = null;
    }
  }

  function finalizeCloseModal(modal) {
    clearPendingModalClose();
    modal.classList.add("hidden");
    modal.classList.remove("flex", "is-open", "is-closing");
    const pwdInput = document.getElementById("stepup-password-input");
    if (pwdInput) pwdInput.value = "";
    showModalError("");
  }

  function closeModal() {
    const modal = document.getElementById("stepup-modal");
    if (!modal || modal.classList.contains("hidden") || modal.classList.contains("is-closing")) return;

    const prefersReducedMotion =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    if (prefersReducedMotion) {
      modalTransitionToken += 1;
      finalizeCloseModal(modal);
      return;
    }

    clearPendingModalClose();
    const myToken = ++modalTransitionToken;
    const panel = document.getElementById("stepup-modal-panel");
    const target = panel || modal;

    modal.classList.remove("is-open");
    modal.classList.add("is-closing");

    let finished = false;
    const onDone = () => {
      if (finished) return;
      finished = true;
      if (modalTransitionToken !== myToken) return;
      finalizeCloseModal(modal);
    };

    const onTransitionEnd = (event) => {
      if (event.target !== target) return;
      onDone();
    };

    target.addEventListener("transitionend", onTransitionEnd);
    modalCloseCleanup = () => target.removeEventListener("transitionend", onTransitionEnd);
    modalCloseTimer = setTimeout(onDone, 180);
  }

  function openModal(targetTab, { errorMessage = "", afterUnlock = null, force = false } = {}) {
    if (!force && !isSectionLocked(targetTab)) {
      if (typeof afterUnlock === "function") afterUnlock();
      return;
    }
    renderTimeoutLabels();
    const safeTab = TAB_LABELS[targetTab] ? targetTab : "perms";
    pendingTargetTab = safeTab;
    pendingAfterUnlock = typeof afterUnlock === "function" ? afterUnlock : null;

    // Đảm bảo bộ đếm 60s KHÔNG chạy hoặc tiến triển khi đang mở modal / chưa xác thực
    if (!unlocked) {
      lastActivityAt = 0;
      stopCountdownTimer();
      detachActivityListeners();
    }

    const modal = document.getElementById("stepup-modal");
    const targetLabel = document.getElementById("stepup-target-label");
    const discordBtn = document.getElementById("btn-stepup-discord");
    const pwdForm = document.getElementById("stepup-password-form");
    const discordWrap = document.getElementById("stepup-discord-wrap");
    const pwdInput = document.getElementById("stepup-password-input");

    if (targetLabel) {
      targetLabel.textContent = TAB_LABELS[safeTab] || TAB_LABELS.perms;
    }
    if (discordBtn) {
      discordBtn.setAttribute("href", `/api/auth/step-up/discord?tab=${encodeURIComponent(safeTab)}`);
    }
    if (pwdForm && discordWrap) {
      const isDiscord = authType === "discord";
      pwdForm.classList.toggle("hidden", isDiscord);
      discordWrap.classList.toggle("hidden", !isDiscord);
    }

    showModalError(errorMessage);

    if (modal) {
      clearPendingModalClose();
      modalTransitionToken += 1;
      const myToken = modalTransitionToken;
      const panel = document.getElementById("stepup-modal-panel");
      modal.classList.remove("hidden", "is-closing", "is-open");
      modal.classList.add("flex");
      if (panel) {
        panel.classList.remove("ox-modal-enter");
        void panel.offsetWidth;
        panel.classList.add("ox-modal-enter");
      }
      void modal.offsetWidth;
      requestAnimationFrame(() => {
        if (modalTransitionToken !== myToken) return;
        modal.classList.add("is-open");
      });
    }

    if (authType !== "discord" && pwdInput) {
      pwdInput.value = "";
      pwdInput.removeAttribute("aria-invalid");
      pwdInput.style.removeProperty("border-color");
      requestAnimationFrame(() => pwdInput.focus());
    }
  }

  function lock({ notifyServer = true, openModalIfSensitive = false, reason = "manual" } = {}) {
    const wasUnlocked = unlocked;
    unlocked = false;
    lastActivityAt = 0;
    stopCountdownTimer();
    detachActivityListeners();

    // Xóa sạch thanh đếm ngược trên tất cả các tab nhạy cảm
    ALL_BAR_TABS.forEach((tab) => {
      const bar = document.getElementById(`${tab}-stepup-bar`);
      if (bar) bar.replaceChildren();
    });

    // Đóng modal xác nhận lưu nếu đang mở
    const confirmModal = document.getElementById("confirm-save-modal");
    if (confirmModal && !confirmModal.classList.contains("hidden")) {
      confirmModal.classList.add("hidden");
      confirmModal.classList.remove("flex");
    }

    // Xóa sạch toàn bộ state JS và hủy DOM của cả 2 tab nhạy cảm qua replaceChildren()
    if (typeof onLockAll === "function") {
      onLockAll();
    }

    if (notifyServer) {
      getCsrfToken().then((csrfToken) => fetch("/api/auth/step-up/lock", {
        method: "POST",
        credentials: "same-origin",
        redirect: "manual",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
      })).catch(() => {});
    }

    if (wasUnlocked && reason === "timeout") {
      showToast(`Đã tự động khóa các mục nhạy cảm sau ${currentTimeoutSec} giây không hoạt động.`, false);
    } else if (wasUnlocked && reason === "manual") {
      showToast("Đã khóa ngay các mục nhạy cảm.", true);
    }

    const currentTab = typeof getActiveTab === "function" ? getActiveTab() : "";
    if (openModalIfSensitive && isSensitiveTab(currentTab)) {
      const msg =
        reason === "timeout"
          ? `Phiên mở khóa đã hết hạn sau ${currentTimeoutSec} giây nhàn rỗi. Vui lòng xác thực lại.`
          : reason === "server_403"
            ? "Phiên xác thực đã hết hạn trên máy chủ. Vui lòng xác thực lại."
            : "";
      openModal(currentTab, { errorMessage: msg });
    }
  }

  function unlock({ remainingSeconds = currentTimeoutSec, targetTab = null, freshAuth = false } = {}) {
    const now = Date.now();
    const clampedRemaining = Math.max(1, Math.min(currentTimeoutSec, Number(remainingSeconds) || currentTimeoutSec));
    unlocked = true;
    lastActivityAt = freshAuth
      ? now
      : now - Math.max(0, (currentTimeoutSec - clampedRemaining) * 1000);
    lastPingAt = now;
    lastMouseMoveAt = 0;
    closeModal();
    attachActivityListeners();
    startCountdownTimer();
    renderStepUpBars();

    const resolvedTab = targetTab || pendingTargetTab || (typeof getActiveTab === "function" ? getActiveTab() : "perms");
    const callback = pendingAfterUnlock;
    pendingAfterUnlock = null;

    if (typeof onUnlockedTab === "function" && isSensitiveTab(resolvedTab)) {
      onUnlockedTab(resolvedTab, callback);
    } else if (typeof callback === "function") {
      callback();
    }
  }

  async function syncStatusFromServer(targetTab) {
    try {
      const data = await apiRequest("/api/auth/step-up/status");
      if (data && data.unlocked && Number(data.remaining_seconds) > 0) {
        unlock({ remainingSeconds: Number(data.remaining_seconds), targetTab });
        return true;
      }
    } catch {
      // Bỏ qua lỗi mạng khi kiểm tra trạng thái; giữ nguyên trạng thái khóa
    }
    return false;
  }

  function handleCallbackQueryParams() {
    const url = new URL(window.location.href);
    const stepUpStatus = url.searchParams.get("step_up");
    const stepUpError = url.searchParams.get("step_up_error");
    const stepUpTab = url.searchParams.get("step_up_tab") || "";
    if (!stepUpStatus && !stepUpError && !stepUpTab) {
      return { status: null, errorMessage: "", targetSubTab: "" };
    }
    url.searchParams.delete("step_up");
    url.searchParams.delete("step_up_error");
    url.searchParams.delete("step_up_tab");
    const cleanUrl = `${url.pathname}${url.search}${url.hash}`;
    window.history.replaceState(null, "", cleanUrl);

    if (stepUpError) {
      const msg = ERROR_MESSAGES[stepUpError] || "Xác thực lại qua Discord thất bại. Vui lòng thử lại.";
      return { status: "error", errorMessage: msg, targetSubTab: stepUpTab };
    }
    return { status: stepUpStatus, errorMessage: "", targetSubTab: stepUpTab };
  }

  function renderLockCard(containerEl, { tab, title, description, buttonId = "", buttonText = "Xác thực để mở khóa" } = {}) {
    if (!containerEl) return;
    containerEl.replaceChildren();

    const safeTab = TAB_LABELS[tab] ? tab : "perms";
    const label = TAB_LABELS[safeTab] || safeTab;

    const card = buildLockCardElement({
      title: title || `Mục ${label} đang được khóa`,
      description,
      buttonId,
      buttonText,
      onUnlockClick: () => openModal(safeTab),
    });
    containerEl.appendChild(card);
  }

  function bindEvents() {
    renderTimeoutLabels();
    const form = document.getElementById("stepup-password-form");
    const submitBtn = document.getElementById("btn-submit-stepup-password");
    const submitText = document.getElementById("stepup-password-btn-text");
    const pwdInput = document.getElementById("stepup-password-input");
    pwdInput?.addEventListener("input", () => {
      pwdInput.removeAttribute("aria-invalid");
      pwdInput.style.removeProperty("border-color");
      showModalError("");
    });

    if (form) {
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const password = pwdInput ? pwdInput.value : "";
        if (!password) {
          showModalError("Vui lòng nhập mật khẩu để tiếp tục.");
          pwdInput?.setAttribute("aria-invalid", "true");
          if (pwdInput) pwdInput.style.borderColor = "#f43f5e";
          pwdInput?.focus();
          return;
        }
        showModalError("");
        if (submitBtn) submitBtn.disabled = true;
        if (submitText) submitText.textContent = "Đang xác thực...";

        try {
          const data = await apiRequest("/api/auth/step-up/password", {
            method: "POST",
            body: JSON.stringify({ password }),
            redirectOn401: false,
          });
          showToast(`Đã xác thực thành công. Tự động khóa sau ${currentTimeoutSec} giây nhàn rỗi.`, true);
          unlock({
            remainingSeconds: Number(data.expires_in) || currentTimeoutSec,
            targetTab: pendingTargetTab,
            freshAuth: true,
          });
        } catch (err) {
          showModalError(err.message || "Mật khẩu xác thực không chính xác.");
          if (pwdInput) {
            pwdInput.value = "";
            pwdInput.focus();
          }
        } finally {
          if (submitBtn) submitBtn.disabled = false;
          if (submitText) submitText.textContent = "Xác nhận mở khóa";
        }
      });
    }

    const closeBtn = document.getElementById("btn-close-stepup-modal");
    const cancelBtn = document.getElementById("btn-cancel-stepup");
    const cancelDiscordBtn = document.getElementById("btn-cancel-stepup-discord");
    const modal = document.getElementById("stepup-modal");

    if (closeBtn) closeBtn.addEventListener("click", closeModal);
    if (cancelBtn) cancelBtn.addEventListener("click", closeModal);
    if (cancelDiscordBtn) cancelDiscordBtn.addEventListener("click", closeModal);
    if (modal) {
      modal.addEventListener("click", (event) => {
        if (event.target === modal) closeModal();
      });
    }
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && modal && !modal.classList.contains("hidden") && !modal.classList.contains("is-closing")) {
        closeModal();
      }
    });

    // Kiểm tra lại mốc thời gian delta Date.now() ngay khi quay lại tab trình duyệt
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && unlocked && lastActivityAt > 0) {
        if (Date.now() - lastActivityAt >= idleTimeoutMs) {
          lock({ notifyServer: true, openModalIfSensitive: true, reason: "timeout" });
        } else {
          updateCountdownBadges();
        }
      }
    });
  }

  return {
    isUnlocked: () => unlocked,
    isSectionLocked,
    setTimeoutSeconds,
    setLockedSections,
    openModal,
    closeModal,
    lock,
    unlock,
    syncStatusFromServer,
    refreshExpiration,
    handleCallbackQueryParams,
    renderLockCard,
    bindEvents,
  };
}

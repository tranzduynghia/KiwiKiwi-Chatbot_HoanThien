/**
 * Xử lý biểu mẫu đăng nhập truyền thống bằng tên đăng nhập và mật khẩu.
 */

import { initThemeSwitcher } from "../../core/themeSwitcher.js";
import { clearCsrfTokenCache, getCsrfToken } from "../../core/api.js";

initThemeSwitcher();

const normalView = document.getElementById("normal-login-view");
const unauthorizedView = document.getElementById("unauthorized-view");
const loginDescription = document.getElementById("login-description");
let accessDenied = window.location.hash === "#forbidden";
let authenticated = false;

function updateLoginView() {
  const unauthorized = accessDenied || window.location.hash === "#forbidden";
  normalView?.classList.toggle("hidden", unauthorized);
  unauthorizedView?.classList.toggle("hidden", !unauthorized);
  loginDescription?.classList.toggle("hidden", unauthorized);
  document.title = unauthorized ? "403 Forbidden · KiwiKiwi Admin" : "Đăng nhập · KiwiKiwi Admin";
  if (!unauthorized && authenticated) {
    window.location.replace("/dashboard");
  }
}

updateLoginView();
window.addEventListener("hashchange", updateLoginView);

// Liên kết Đăng nhập điều hướng trực tiếp qua /logout, không chuyển cảnh hoặc
// xóa storage: kiwi_theme phải được giữ nguyên khi thu hồi phiên xác thực.
const logoutLink = document.getElementById("unauthorized-login-btn");
logoutLink?.addEventListener("click", (event) => {
  // Giữ thao tác mở tab mới và liên kết HTML hoạt động cả khi không có JavaScript.
  if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  logoutLink.textContent = "Đang đăng xuất...";
  logoutLink.setAttribute("aria-busy", "true");
  // Điều hướng GET; không submit POST tới API rồi hiển thị JSON lỗi CSRF.
  window.location.assign("/logout?redirect=/login");
});

const loginForm = document.getElementById("login-form");
const errorBox = document.getElementById("client-error");
const submitBtn = document.getElementById("submit-btn");
const loginAvatar = document.getElementById("login-bot-avatar");
const loginAvatarFallback = document.getElementById("login-bot-avatar-fallback");

async function loadLoginShellState() {
  const errorMessage = new URLSearchParams(window.location.search).get("error");
  const errorBox = document.getElementById("client-error");
  if (errorMessage && errorBox) {
    errorBox.textContent = errorMessage.slice(0, 200);
    errorBox.classList.remove("hidden");
  }
  try {
    const [publicResponse, meResponse, legalResponse, brandingResponse] = await Promise.all([
      fetch("/api/public/bootstrap", { credentials: "same-origin", cache: "no-store" }),
      fetch("/api/me", { credentials: "same-origin", cache: "no-store" }),
      fetch("/api/legal/tos", { credentials: "same-origin", cache: "no-store" }),
      fetch("/api/public/meta", { credentials: "same-origin", cache: "no-store" }),
    ]);
    const publicState = await publicResponse.json().catch(() => ({}));
    const legalState = await legalResponse.json().catch(() => ({}));
    const branding = await brandingResponse.json().catch(() => ({}));
    const botName = branding.bot_display_name || "KiwiKiwi";
    const heading = document.querySelector(".card h1");
    if (heading) heading.textContent = `${botName} Admin`;
    if (loginAvatar && branding.bot_avatar_url) {
      loginAvatar.src = branding.bot_avatar_url;
      loginAvatar.alt = botName;
      loginAvatar.classList.remove("hidden");
      loginAvatarFallback?.classList.add("hidden");
    }
    const versionEl = document.getElementById("login-tos-version");
    if (versionEl && legalState.doc?.active_tos_version) versionEl.textContent = legalState.doc.active_tos_version;
    if (branding.discord_enabled === true || publicState.discord_oauth_enabled === true) {
      const oauthButton = document.getElementById("discord-oauth-disabled");
      if (oauthButton) {
        oauthButton.disabled = false;
        oauthButton.classList.remove(
          "cursor-not-allowed",
          "text-[#5e6778]",
          "bg-[#181d27]",
          "border-[#1e232e]"
        );
        oauthButton.classList.add(
          "bg-[#5865F2]",
          "hover:bg-[#4752C4]",
          "text-white",
          "font-medium",
          "cursor-pointer",
          "transition-colors",
          "duration-150"
        );
        const label = document.getElementById("discord-oauth-label");
        if (label) label.textContent = "Đăng nhập với Discord";
        document.getElementById("discord-oauth-hint")?.classList.add("hidden");
        oauthButton.addEventListener("click", () => window.location.assign("/auth/discord"));
      }
    }
    if (!publicState.db_connected) {
      const warning = document.createElement("div");
      warning.className = "mb-4 p-3 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-300 text-xs";
      warning.textContent = "Bot chưa kết nối MongoDB Atlas. Hãy kiểm tra cấu hình máy chủ trước khi đăng nhập.";
      document.getElementById("login-form")?.before(warning);
    }
    if (meResponse.ok) {
      authenticated = true;
      updateLoginView();
      return;
    }
    if (meResponse.status === 403 && meResponse.headers.get("x-auth-redirect") === "/login#forbidden") {
      accessDenied = true;
      if (window.location.hash !== "#forbidden") window.history.replaceState(null, "", "/login#forbidden");
    }
  } catch {
    // The credential form remains usable while the optional shell metadata is unavailable.
  }
  updateLoginView();
}

if (loginAvatar && loginAvatarFallback) {
  loginAvatar.addEventListener("error", () => {
    loginAvatar.classList.add("hidden");
    loginAvatarFallback.classList.remove("hidden");
  });
}

if (loginForm) {
  const fields = [document.getElementById("username"), document.getElementById("password")];
  fields.forEach((field) => field?.addEventListener("input", () => {
    field.removeAttribute("aria-invalid");
    field.style.removeProperty("border-color");
    errorBox.classList.add("hidden");
  }));
  errorBox.setAttribute("role", "alert");
  loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorBox.classList.add("hidden");
    const emptyFields = fields.filter((field, index) => !field || !(index === 0 ? field.value.trim() : field.value));
    if (emptyFields.length) {
      emptyFields.forEach((field) => {
        field?.setAttribute("aria-invalid", "true");
        if (field) field.style.borderColor = "#f43f5e";
      });
      errorBox.textContent = emptyFields[0] === fields[0] ? "Vui lòng nhập tên đăng nhập." : "Vui lòng nhập mật khẩu.";
      errorBox.classList.remove("hidden");
      emptyFields[0]?.focus();
      return;
    }
    submitBtn.disabled = true;
    submitBtn.textContent = "Đang xác thực...";

    try {
      const response = await fetch("/auth/login", {
        method: "POST",
        credentials: "same-origin",
        redirect: "manual",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": await getCsrfToken() },
        body: JSON.stringify({
          username: document.getElementById("username").value.trim(),
          password: document.getElementById("password").value,
        }),
      });
      if (response.type === "opaqueredirect" || (response.status >= 300 && response.status < 400)) {
        window.location.reload();
        throw new Error("Phiên Cloudflare Access đã hết hạn, đang tải lại trang...");
      }
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(data.detail || `Đăng nhập thất bại (HTTP ${response.status}).`);
      }
      clearCsrfTokenCache();
      window.location.href = "/dashboard";
    } catch (err) {
      errorBox.textContent =
        err instanceof TypeError
          ? "Không thể kết nối tới máy chủ xác thực (lỗi mạng hoặc bị chặn chuyển hướng). Vui lòng tải lại trang."
          : err.message;
      errorBox.classList.remove("hidden");
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = "Đăng nhập";
    }
  });
}

loadLoginShellState();

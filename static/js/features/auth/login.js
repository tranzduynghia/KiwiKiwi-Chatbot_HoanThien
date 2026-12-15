/**
 * Xử lý biểu mẫu đăng nhập truyền thống bằng tên đăng nhập và mật khẩu.
 */

import { initThemeSwitcher } from "../../core/themeSwitcher.js";

initThemeSwitcher();

const normalView = document.getElementById("normal-login-view");
const unauthorizedView = document.getElementById("unauthorized-view");
const loginDescription = document.getElementById("login-description");

if (document.body.dataset.accessDenied === "true") {
  window.history.replaceState(null, "", "/login#unauthorized");
}

function updateLoginView() {
  const unauthorized = window.location.hash === "#unauthorized";
  normalView?.classList.toggle("hidden", unauthorized);
  unauthorizedView?.classList.toggle("hidden", !unauthorized);
  loginDescription?.classList.toggle("hidden", unauthorized);
  document.title = unauthorized ? "403 Unauthorized · KiwiKiwi Admin" : "Đăng nhập · KiwiKiwi Admin";
  if (!unauthorized && document.body.dataset.authenticated === "true") {
    window.location.replace("/dashboard");
  }
}

updateLoginView();
window.addEventListener("hashchange", updateLoginView);

document.getElementById("unauthorized-login-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = document.getElementById("unauthorized-login-btn");
  const error = document.getElementById("unauthorized-error");
  button.disabled = true;
  error.classList.add("hidden");
  try {
    // POST cùng origin: giữ nguyên kiểm tra CSRF và không cần quyền đăng nhập.
    const response = await fetch("/auth/logout", {
      method: "POST", credentials: "same-origin", redirect: "follow",
    });
    if (!response.ok || new URL(response.url).origin !== window.location.origin
        || new URL(response.url).pathname !== "/login") {
      throw new Error("Không thể hủy phiên đăng nhập. Vui lòng thử lại.");
    }
    // Token xác thực chỉ nằm trong cookie HttpOnly; dọn dữ liệu trình duyệt còn lại.
    try { window.sessionStorage.clear(); window.localStorage.clear(); } catch { /* Storage có thể bị chặn. */ }
    window.location.replace("/login");
  } catch (err) {
    error.textContent = err.message || "Không thể hủy phiên đăng nhập. Vui lòng thử lại.";
    error.classList.remove("hidden");
    button.disabled = false;
  }
});

const loginForm = document.getElementById("login-form");
const errorBox = document.getElementById("client-error");
const submitBtn = document.getElementById("submit-btn");
const loginAvatar = document.getElementById("login-bot-avatar");
const loginAvatarFallback = document.getElementById("login-bot-avatar-fallback");

if (loginAvatar && loginAvatarFallback) {
  loginAvatar.addEventListener("error", () => {
    loginAvatar.classList.add("hidden");
    loginAvatarFallback.classList.remove("hidden");
  });
}

if (loginForm) {
  loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorBox.classList.add("hidden");
    submitBtn.disabled = true;
    submitBtn.textContent = "Đang xác thực...";

    try {
      const response = await fetch("/auth/login", {
        method: "POST",
        credentials: "same-origin",
        redirect: "manual",
        headers: { "Content-Type": "application/json" },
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

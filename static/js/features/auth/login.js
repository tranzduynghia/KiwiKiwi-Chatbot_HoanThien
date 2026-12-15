/**
 * Xử lý biểu mẫu đăng nhập truyền thống bằng tên đăng nhập và mật khẩu.
 */

import { initThemeSwitcher } from "../../core/themeSwitcher.js";

initThemeSwitcher();

const normalView = document.getElementById("normal-login-view");
const unauthorizedView = document.getElementById("unauthorized-view");
const loginDescription = document.getElementById("login-description");

if (document.body.dataset.accessDenied === "true") {
  window.history.replaceState(null, "", "/login#forbidden");
}

function updateLoginView() {
  const unauthorized = window.location.hash === "#forbidden";
  normalView?.classList.toggle("hidden", unauthorized);
  unauthorizedView?.classList.toggle("hidden", !unauthorized);
  loginDescription?.classList.toggle("hidden", unauthorized);
  document.title = unauthorized ? "403 Forbidden · KiwiKiwi Admin" : "Đăng nhập · KiwiKiwi Admin";
  if (!unauthorized && document.body.dataset.authenticated === "true") {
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

/**
 * Bộ điều khiển chuyển đổi 3 giao diện (Normal / Dark / Light) tức thì không cần tải lại trang.
 */

const VALID_THEMES = new Set(["normal", "dark", "light"]);
const THEME_ORDER = ["normal", "dark", "light"];
const THEME_LABELS = { normal: "Normal", dark: "Dark", light: "Light" };
const STORAGE_KEY = "kiwi_theme";

export function getActiveTheme() {
  const fromDom = document.documentElement.dataset.theme;
  if (VALID_THEMES.has(fromDom)) return fromDom;
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    if (VALID_THEMES.has(saved)) return saved;
  } catch {
    // Bỏ qua lỗi quyền truy cập storage ở chế độ ẩn danh nghiêm ngặt
  }
  return "normal";
}

export function applyTheme(themeName) {
  const next = VALID_THEMES.has(themeName) ? themeName : "normal";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem(STORAGE_KEY, next);
  } catch {
    // Bỏ qua nếu trình duyệt chặn ghi localStorage
  }
  document.querySelectorAll("[data-theme-option]").forEach((btn) => {
    const active = btn.dataset.themeOption === next;
    btn.setAttribute("aria-pressed", String(active));
    btn.dataset.active = String(active);
  });
  document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
    const index = THEME_ORDER.indexOf(next);
    const nextTheme = THEME_ORDER[(index + 1) % THEME_ORDER.length];
    const label = btn.querySelector("[data-theme-label]");
    if (label) label.textContent = THEME_LABELS[next];
    btn.setAttribute("aria-label", `Giao diện hiện tại: ${THEME_LABELS[next]}. Nhấn để chuyển sang ${THEME_LABELS[nextTheme]}.`);
    btn.title = `Giao diện ${THEME_LABELS[next]} · chuyển sang ${THEME_LABELS[nextTheme]}`;
    btn.dataset.themeCurrent = next;
  });
  return next;
}

export function initThemeSwitcher() {
  const current = getActiveTheme();
  applyTheme(current);

  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    const toggle = target.closest("[data-theme-toggle]");
    if (toggle) {
      const index = THEME_ORDER.indexOf(getActiveTheme());
      applyTheme(THEME_ORDER[(index + 1) % THEME_ORDER.length]);
      return;
    }
    const option = target.closest("[data-theme-option]");
    if (option) applyTheme(option.dataset.themeOption);
  });
}

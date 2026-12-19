/** Public legal SPA: fetch one sanitized document at a time and render it locally. */

import { apiFetch } from "../../core/api.js";
import { sanitizeLegalHtml } from "../../core/sanitizeLegalHtml.js";
import { initThemeSwitcher } from "../../core/themeSwitcher.js";

initThemeSwitcher();

const DOCS = [
  ["toslinks", "Danh mục ToS", "/api/legal/tos"],
  ["legal", "Pháp lý", "/api/legal/public/legal"],
  ["terms", "Điều khoản sử dụng", "/api/legal/public/terms"],
  ["policies", "Chính sách bảo mật", "/api/legal/public/policies"],
  ["guidelines", "Chính sách cộng đồng", "/api/legal/public/guidelines"],
];
const DOC_BY_KEY = new Map(DOCS.map((item) => [item[0], item]));
const nav = document.getElementById("legal-nav");
const content = document.getElementById("legal-content");
let activeRequest = 0;
let activeTransition = 0;

function loadBranding() {
  apiFetch("/api/public/meta", { cache: "no-store", redirectOn401: false })
    .then((data) => {
      const avatar = document.getElementById("legal-bot-avatar");
      const fallback = document.getElementById("legal-bot-avatar-fallback");
      if (!avatar || !fallback) return;
      const rawUrl = String(data.bot_avatar_url || "");
      let safeUrl = "";
      try {
        const parsed = new URL(rawUrl, window.location.origin);
        if (parsed.protocol === "https:" && ["cdn.discordapp.com", "media.discordapp.net"].includes(parsed.hostname)) {
          safeUrl = parsed.href;
        }
      } catch {
        // Keep the monogram when the branding response has no usable CDN URL.
      }
      if (!safeUrl) return;
      avatar.addEventListener("load", () => {
        avatar.classList.remove("hidden");
        fallback.classList.add("hidden");
      }, { once: true });
      avatar.addEventListener("error", () => {
        avatar.classList.add("hidden");
        fallback.classList.remove("hidden");
      }, { once: true });
      avatar.src = safeUrl;
    })
    .catch(() => {
      // Public branding is optional; the K monogram remains visible.
    });
}

function loadDashboardAccess() {
  const dashboardLink = document.getElementById("legal-dashboard-link");
  if (!dashboardLink) return;
  apiFetch("/api/me", { cache: "no-store", redirectOn401: false })
    .then(() => dashboardLink.classList.remove("hidden"))
    .catch(() => dashboardLink.classList.add("hidden"));
}

async function updateDocumentWithTransition(seq, render) {
  if (seq !== activeRequest) return;
  const panel = document.getElementById("legal-document");
  if (!panel || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    render();
    return;
  }

  const transition = ++activeTransition;
  panel.classList.add("is-transitioning");
  await new Promise((resolve) => window.requestAnimationFrame(resolve));
  if (seq !== activeRequest || transition !== activeTransition) return;
  panel.classList.add("is-leaving");
  await new Promise((resolve) => window.setTimeout(resolve, 150));
  if (seq !== activeRequest || transition !== activeTransition) return;

  render();
  await new Promise((resolve) => window.requestAnimationFrame(resolve));
  if (transition === activeTransition) panel.classList.remove("is-leaving", "is-transitioning");
}

function routeKey() {
  const fragment = window.location.hash.slice(1).trim().toLowerCase();
  const path = window.location.pathname.split("/").filter(Boolean).pop()?.toLowerCase() || "toslinks";
  const requested = fragment || (path === "tos" ? "toslinks" : path);
  return DOC_BY_KEY.has(requested) ? requested : "toslinks";
}

function renderNavigation(activeKey) {
  nav.replaceChildren();
  for (const [key, label] of DOCS) {
    const link = document.createElement("a");
    link.href = `#${key}`;
    link.dataset.legalRoute = key;
    link.textContent = label;
    link.className = key === activeKey
      ? "max-w-full px-2.5 xs:px-3.5 py-2 rounded-lg text-sm font-medium border bg-rose-600 text-white border-rose-500 shadow-sm"
      : "max-w-full px-2.5 xs:px-3.5 py-2 rounded-lg text-sm font-medium border bg-[var(--bg-surface)] text-[var(--text-secondary)] border-[var(--border-subtle)] hover:text-[var(--text-primary)]";
    nav.appendChild(link);
  }
}

function renderAuthor(doc) {
  const root = document.getElementById("legal-author");
  root.replaceChildren();
  const label = document.createElement("span");
  label.className = "font-medium";
  label.textContent = "Author:";
  root.append(label);
  const author = document.createElement("span");
  author.className = "inline-flex min-w-0 items-center gap-1.5";
  const avatarUrl = String(doc.updated_by_avatar_url || "");
  if (/^https:\/\//i.test(avatarUrl)) {
    const img = document.createElement("img");
    img.src = avatarUrl;
    img.alt = "";
    img.width = 22;
    img.height = 22;
    img.className = "w-[22px] h-[22px] rounded-full object-cover border border-[var(--border-subtle)] shrink-0";
    author.appendChild(img);
  } else {
    const fallback = document.createElement("span");
    fallback.className = "inline-flex w-[22px] h-[22px] rounded-full bg-[var(--bg-elevated)] border border-[var(--border-subtle)] items-center justify-center shrink-0 text-[var(--text-secondary)]";
    fallback.textContent = "◆";
    author.appendChild(fallback);
  }
  const name = document.createElement("strong");
  name.className = "min-w-0 font-semibold text-[var(--text-primary)]";
  name.textContent = doc.updated_by_name || "Hệ thống KiwiKiwi";
  author.appendChild(name);
  root.appendChild(author);
  if (doc.updated_at_utc) {
    const timeWrap = document.createElement("span");
    timeWrap.append("Lúc ");
    const time = document.createElement("time");
    time.dateTime = doc.updated_at_utc;
    time.dataset.utcTs = doc.updated_at_utc;
    time.className = "font-mono font-medium text-[var(--text-primary)]";
    time.textContent = formatLocalMinute(doc.updated_at_utc) || doc.updated_at_minute_formatted || "";
    timeWrap.append(time, " (based on your IP)");
    root.appendChild(timeWrap);
  }
}

function formatLocalMinute(isoUtc) {
  const date = new Date(isoUtc);
  if (Number.isNaN(date.getTime())) return "";
  try {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      hour: "2-digit", minute: "2-digit", day: "2-digit", month: "2-digit", year: "numeric", hour12: false,
    }).formatToParts(date);
    const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
    return `${values.hour}:${values.minute} ${values.day}/${values.month}/${values.year}`;
  } catch {
    return "";
  }
}

function loadDocumentFonts(urls) {
  document.querySelectorAll('link[data-kiwikiwi-gfont="true"]').forEach((link) => link.remove());
  for (const rawUrl of Array.isArray(urls) ? urls : []) {
    try {
      const url = new URL(rawUrl, window.location.origin);
      if (url.protocol !== "https:" || url.hostname !== "fonts.googleapis.com") continue;
      const link = document.createElement("link");
      link.rel = "stylesheet";
      link.href = url.href;
      link.dataset.kiwikiwiGfont = "true";
      document.head.appendChild(link);
    } catch {
      // Ignore malformed font metadata; it does not affect the document content.
    }
  }
}

async function renderDocument(key) {
  const docMeta = DOC_BY_KEY.get(key) || DOCS[0];
  const seq = ++activeRequest;
  content.setAttribute("aria-busy", "true");
  renderNavigation(key);
  try {
    const data = await apiFetch(docMeta[2], { cache: "no-store", redirectOn401: false });
    if (seq !== activeRequest) return;
    const doc = data.doc || {};
    await updateDocumentWithTransition(seq, () => {
      document.title = `${doc.title || docMeta[1]} · KiwiKiwi`;
      document.getElementById("legal-title").textContent = doc.title || docMeta[1];
      const subtitle = document.getElementById("legal-subtitle");
      subtitle.textContent = doc.subtitle || "";
      subtitle.classList.toggle("hidden", !doc.subtitle);
      document.getElementById("legal-version").textContent = `Phiên bản ${doc.active_tos_version || "v1.0"}`;
      document.getElementById("legal-updated").textContent = `Cập nhật: ${doc.tos_updated_at_formatted || "—"}`;
      document.getElementById("legal-timezone").textContent = `Múi giờ: ${data.timezone_label || "—"}`;
      document.getElementById("legal-content").replaceChildren(sanitizeLegalHtml(doc.body));
      document.getElementById("legal-footer").textContent = `© KiwiKiwi Bot · Phiên bản Điều khoản ${doc.active_tos_version || "v1.0"}`;
      renderAuthor(doc);
      loadDocumentFonts(data.google_fonts_urls);
      content.setAttribute("aria-busy", "false");
    });
  } catch (error) {
    if (seq !== activeRequest) return;
    await updateDocumentWithTransition(seq, () => {
      document.title = `Không tải được tài liệu · KiwiKiwi`;
      document.getElementById("legal-title").textContent = "Không tải được tài liệu";
      content.textContent = error?.message || "Vui lòng thử tải lại trang.";
      content.setAttribute("aria-busy", "false");
    });
  }
}

function navigate() {
  const key = routeKey();
  if (window.location.hash !== `#${key}`) {
    window.history.replaceState(null, "", `${window.location.pathname}#${key}`);
  }
  renderDocument(key);
}

window.addEventListener("hashchange", navigate);
document.querySelectorAll("[data-legal-route]").forEach((link) => {
  link.addEventListener("click", (event) => {
    const key = event.currentTarget.dataset.legalRoute;
    if (!DOC_BY_KEY.has(key)) return;
    event.preventDefault();
    window.location.hash = key;
  });
});
loadBranding();
loadDashboardAccess();
navigate();

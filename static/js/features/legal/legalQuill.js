import { positionViewportPopover } from "../../core/customSelect.js";

const FONT_CHOICES = new Map([
  ["", "Mặc định"],
  ["Inter, sans-serif", "Inter"],
  ["'JetBrains Mono', monospace", "JetBrains Mono"],
  ["Georgia, serif", "Georgia"],
  ["system-ui, sans-serif", "System UI"],
]);
const FONT_SIZES = [10, 12, 14, 16, 18, 20, 24, 28, 32, 36, 48, 60, 72];
const HEADER_CHOICES = new Map([
  ["", "Đoạn văn"],
  ["1", "Tiêu đề H1"],
  ["2", "Tiêu đề H2"],
  ["3", "Tiêu đề H3"],
  ["4", "Tiêu đề H4"],
]);
const LABELS = {
  font: "Phông chữ",
  header: "Kiểu đoạn",
  size: "Cỡ chữ",
  bold: "In đậm",
  italic: "In nghiêng",
  underline: "Gạch chân",
  strike: "Gạch ngang",
  color: "Màu chữ",
  background: "Màu nền chữ",
  align: "Căn lề",
  "list:ordered": "Danh sách đánh số",
  "list:bullet": "Danh sách dấu đầu dòng",
  blockquote: "Trích dẫn",
  divider: "Đường kẻ ngang",
  link: "Liên kết",
  undo: "Hoàn tác",
  redo: "Làm lại",
  clean: "Xóa định dạng",
};

export const SAFE_HREF_RE = /^(?:\/(?![/\\])|https:\/\/)/i;
let formatsRegistered = false;
const GOOGLE_FONT_NAMES = ["Be Vietnam Pro", "Inter", "Roboto", "TikTok Sans", "Open Sans", "Montserrat", "Plus Jakarta Sans", "Nunito", "Merriweather", "Lora", "Playfair Display", "JetBrains Mono"];
const SAVED_FONTS_KEY = "ox_quill_google_fonts";
const MAX_SAVED_FONTS = 16;
const SAFE_FONT_NAME = /^[A-Za-z0-9][A-Za-z0-9 _-]{0,60}$/;
const SYSTEM_FONTS = new Set(["georgia", "system-ui", "sans-serif", "serif", "monospace", "arial", "helvetica", "times new roman", "segoe ui", "-apple-system", "blinkmacsystemfont", "ui-sans-serif", "ui-serif", "ui-monospace", "consolas", "courier new", "menlo", "sfmono-regular"]);
const fontLoads = new Map();

function searchKey(value) {
  return String(value || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "")
    .toLowerCase().trim().replace(/\s+fonts?$/i, "").replace(/[^a-z0-9]/g, "");
}

function readSavedFonts() {
  try {
    const raw = localStorage.getItem(SAVED_FONTS_KEY);
    if (!raw || raw.length > 4096) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const seen = new Set(GOOGLE_FONT_NAMES.map(searchKey));
    return parsed.slice(0, 64).filter((name) => {
      if (typeof name !== "string" || !SAFE_FONT_NAME.test(name) || name !== name.trim()) return false;
      const key = searchKey(name);
      if (!key || seen.has(key) || SYSTEM_FONTS.has(name.toLowerCase())) return false;
      seen.add(key);
      return true;
    }).slice(0, MAX_SAVED_FONTS);
  } catch {
    return []; // Trình duyệt chặn storage hoặc dữ liệu cũ bị hỏng.
  }
}

function writeSavedFonts(names) {
  try {
    localStorage.setItem(SAVED_FONTS_KEY, JSON.stringify(names.slice(0, MAX_SAVED_FONTS)));
  } catch {
    // Storage không khả dụng không được làm hỏng trình soạn thảo.
  }
}

function fontDistance(left, right) {
  let row = Array.from({ length: right.length + 1 }, (_, i) => i);
  for (let i = 0; i < left.length; i++) {
    const next = [i + 1];
    for (let j = 0; j < right.length; j++) {
      next.push(Math.min(next[j] + 1, row[j + 1] + 1, row[j] + Number(left[i] !== right[j])));
    }
    row = next;
  }
  return row[right.length];
}

function suggestFonts(query, custom = []) {
  if (!String(query || "").trim() || query.length > 100 || /[<>:/]/.test(query)) return [];
  const key = searchKey(query);
  if (!key) return [];
  const aliases = { tiktok: "TikTok Sans", viet: "Be Vietnam Pro", vietnam: "Be Vietnam Pro", jakarta: "Plus Jakarta Sans", jetbrains: "JetBrains Mono" };
  return [...GOOGLE_FONT_NAMES, ...custom].map((name, index) => {
    const target = searchKey(name);
    let score = target === key ? 0 : aliases[key] === name ? 1 : target.startsWith(key) ? 2 : target.includes(key) ? 3 : 99;
    if (score === 99 && key.length >= 3) {
      const distance = Math.min(fontDistance(key, target), ...name.split(/\s+/).map((word) => fontDistance(key, searchKey(word))));
      if (distance <= (key.length >= 6 ? 2 : 1)) score = 4 + distance;
    }
    return { name, score, index };
  }).filter((item) => item.score < 99).sort((a, b) => a.score - b.score || a.index - b.index).slice(0, 3).map((item) => item.name);
}

function installFontPickerStyles() {
  if (document.getElementById("legal-google-font-picker-styles")) return;
  const style = document.createElement("style");
  style.id = "legal-google-font-picker-styles";
  // Cô lập override trong popover; không thay đổi toolbar hoặc CSS vendor.
  style.textContent = `
    .legal-google-font-picker button.legal-font-button {
      display:inline-flex!important;align-items:center;justify-content:center;gap:4px;
      float:none!important;width:auto!important;height:auto!important;min-height:30px;
      padding:6px 10px!important;border:1px solid var(--border-strong,#64748b)!important;
      border-radius:8px!important;background:var(--bg-input,#1e293b)!important;
      color:var(--text-primary,#e2e8f0)!important;font-size:12px!important;font-weight:500;
      font-family:inherit;line-height:1.4;text-align:center;white-space:normal;
      cursor:pointer!important;transition:filter .15s,box-shadow .15s,opacity .15s;
    }
    .legal-google-font-picker button.legal-font-button[data-tone="primary"] {
      background:#e11d48!important;border-color:#e11d48!important;color:#fff!important;
      font-weight:600;
    }
    .legal-google-font-picker button.legal-font-button:hover:not(:disabled) {
      filter:brightness(1.12);box-shadow:0 0 0 1px var(--border-strong,#64748b);
    }
    .legal-google-font-picker button.legal-font-button:focus-visible,
    .legal-google-font-picker summary:focus-visible {
      outline:2px solid #f43f5e!important;outline-offset:2px;
    }
    .legal-google-font-picker button.legal-font-button:disabled {
      cursor:not-allowed!important;opacity:.45;filter:none;
    }
    .legal-google-font-picker .legal-font-quick button { max-width:100%;overflow-wrap:anywhere; }
    .legal-google-font-picker [hidden] { display:none!important; }
  `;
  document.head.appendChild(style);
}

function fontStylesheet(families) {
  return `https://fonts.googleapis.com/css2?${families.map((name) => `family=${encodeURIComponent(name)}:wght@400;500;600;700`).join("&")}&display=swap`;
}

const GOOGLE_FONT_ERROR = {
  generic: "Không tải được Font, kiểm tra tên font hoặc kết nối.",
  invalidEmbed: "Không thể tải font vì mã nhúng không hợp lệ.",
  invalidInput: "Không thể tải font vì tên font hoặc URL không hợp lệ.",
  network: "Không thể tải font vì mất kết nối mạng hoặc bị chặn bởi trình duyệt.",
};

function missingGoogleFont(name) {
  return new Error(`Không thể tải font vì không tìm thấy font '${name}' trên Google Fonts.`);
}

function normalizeGoogleFontName(raw) {
  const name = String(raw || "").trim();
  if (name.length > 4096) return "";
  const normalized = name.replace(/\s+/g, " ").replace(/ fonts?$/i, "").trim();
  return normalized !== name && SAFE_FONT_NAME.test(normalized) ? normalized : "";
}

// Không gắn HTML người dùng vào DOM: chỉ đọc href của link trong một tài liệu rời.
function parseFontInput(raw) {
  let input = String(raw || "").trim();
  const embed = input.startsWith("<");
  const invalid = embed ? GOOGLE_FONT_ERROR.invalidEmbed : GOOGLE_FONT_ERROR.invalidInput;
  if (!input || input.length > 4096) throw new Error(invalid);
  if (embed) {
    const template = document.createElement("template");
    template.innerHTML = input;
    const links = template.content.querySelectorAll('link[rel~="stylesheet" i][href]');
    if (links.length !== 1) throw new Error(invalid);
    input = links[0].getAttribute("href").trim();
  }
  let families;
  if (embed || /^https?:\/\//i.test(input)) {
    let url;
    try {
      url = new URL(input);
    } catch {
      throw new Error(invalid);
    }
    if (!/^https:\/\//i.test(input) || /[\r\n\t]/.test(input) || url.hostname !== "fonts.googleapis.com"
      || url.port || url.username || url.password || !["/css", "/css2"].includes(url.pathname)) {
      throw new Error(invalid);
    }
    families = url.searchParams.getAll("family").flatMap((value) => value.split("|")).map((value) => value.split(":")[0].trim());
  } else {
    families = [input];
  }
  families = [...new Set(families)];
  if (!families.length || families.length > 8 || families.some((name) => !SAFE_FONT_NAME.test(name))) {
    throw new Error(invalid);
  }
  return { families, url: fontStylesheet(families) };
}

export { parseFontInput as parseGoogleFontInput };

async function diagnoseGoogleFontStylesheet(url, families) {
  if (navigator.onLine === false) return new Error(GOOGLE_FONT_ERROR.network);
  try {
    const response = await fetch(url, { signal: AbortSignal.timeout(5000) });
    if (response.status === 400 || response.status === 404) return missingGoogleFont(families.join(", "));
  } catch {
    return new Error(GOOGLE_FONT_ERROR.network);
  }
  return new Error(GOOGLE_FONT_ERROR.generic);
}

function loadGoogleFontStylesheet(families) {
  const url = fontStylesheet(families);
  if (fontLoads.has(url)) return fontLoads.get(url);
  if (fontLoads.size >= 32) return Promise.reject(new Error(GOOGLE_FONT_ERROR.generic));
  const promise = new Promise((resolve, reject) => {
    const existing = Array.from(document.head.querySelectorAll('link[rel="stylesheet"]')).find((link) => link.href === url);
    if (existing?.sheet) { resolve(); return; }
    if (navigator.onLine === false) { reject(new Error(GOOGLE_FONT_ERROR.network)); return; }
    const link = existing || document.createElement("link");
    const timer = setTimeout(onError, 12000);
    function cleanup() {
      clearTimeout(timer);
      link.removeEventListener("load", onLoad);
      link.removeEventListener("error", onError);
    }
    function onLoad() { cleanup(); resolve(); }
    async function onError() {
      cleanup();
      link.remove();
      reject(await diagnoseGoogleFontStylesheet(url, families));
    }
    link.addEventListener("load", onLoad);
    link.addEventListener("error", onError);
    if (!existing) {
      link.rel = "stylesheet";
      link.href = url;
      link.dataset.kiwikiwiGfont = "true";
      document.head.appendChild(link);
    }
  });
  fontLoads.set(url, promise);
  promise.catch(() => fontLoads.delete(url));
  return promise;
}

async function loadGoogleFontPreview(families) {
  await loadGoogleFontStylesheet(families);
  if (!document.fonts?.load) return;
  let timer;
  try {
    await Promise.race([
      Promise.all(families.map(async (name) => {
        let faces;
        try {
          faces = await document.fonts.load(`400 18px "${name}"`, "Tiếng Việt");
        } catch {
          if (navigator.onLine === false) throw new Error(GOOGLE_FONT_ERROR.network);
          throw missingGoogleFont(name);
        }
        if (!faces.length) throw missingGoogleFont(name);
      })),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(navigator.onLine === false
          ? GOOGLE_FONT_ERROR.network : GOOGLE_FONT_ERROR.generic)), 12000);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

export function loadLegalContentFonts(html) {
  const template = document.createElement("template");
  template.innerHTML = String(html || "").slice(0, 48000);
  const families = new Set();
  template.content.querySelectorAll("[style]").forEach((node) => {
    String(node.style.fontFamily || "").split(",").forEach((part) => {
      const name = part.trim().replace(/^(['"])(.*)\1$/, "$2");
      if (SAFE_FONT_NAME.test(name) && !SYSTEM_FONTS.has(name.toLowerCase()) && families.size < 8) families.add(name);
    });
  });
  // Mỗi font có URL ổn định để dùng lại giữa preview, editor và các trang CMS.
  return Promise.all([...families].map((name) => loadGoogleFontStylesheet([name]).catch(() => {})));
}

function createFontButton(text, handler, tone = "ghost") {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = text;
  button.className = "legal-font-button";
  button.dataset.tone = tone;
  button.addEventListener("click", handler);
  return button;
}

function randomFontSuggestions(savedFonts) {
  const pool = Array.from(new Map([...GOOGLE_FONT_NAMES, ...savedFonts].map((name) => [searchKey(name), name])).values());
  for (let index = 0; index < Math.min(3, pool.length); index++) {
    const randomIndex = index + Math.floor(Math.random() * (pool.length - index));
    [pool[index], pool[randomIndex]] = [pool[randomIndex], pool[index]];
  }
  return pool.slice(0, 3);
}

function renderSuggestionChips(container, names, chooseFont, startPreview, clearPreview) {
  const chips = names.map((name) => {
    const chip = createFontButton(name, () => chooseFont(name));
    chip.addEventListener("mouseenter", () => startPreview(name));
    chip.addEventListener("mouseleave", () => clearPreview(name));
    return chip;
  });
  container.replaceChildren(...chips);
  container.hidden = chips.length === 0;
}

function updatePreviewBox(preview, name) {
  preview.style.fontFamily = name ? `'${name}', sans-serif` : "";
}

function setPickerStatus(status, message = "") {
  status.textContent = message;
}

function mountGoogleFontPicker(editor, toolbar) {
  installFontPickerStyles();
  let savedFonts = readSavedFonts();
  const picker = document.createElement("details");
  picker.className = "legal-google-font-picker";
  picker.style.cssText = "position:relative;display:inline-block;vertical-align:middle;font:12px sans-serif;color:var(--text-primary);";
  const summary = document.createElement("summary");
  summary.textContent = "Google Fonts ▾";
  summary.style.cssText = "cursor:pointer;padding:6px 10px;border:1px solid var(--border-subtle);border-radius:8px;background:var(--bg-input);";
  picker.appendChild(summary);
  const panel = document.createElement("div");
  panel.style.cssText = "position:fixed;z-index:45;width:340px;max-width:calc(100vw - 24px);max-height:70vh;overflow-y:auto;overscroll-behavior:contain;box-sizing:border-box;padding:14px;border:1px solid var(--border-strong);border-radius:12px;background:var(--bg-elevated,var(--bg-base));box-shadow:0 12px 32px #0004;color:var(--text-primary);";
  panel.setAttribute("role", "group");
  panel.setAttribute("aria-label", "Chọn Google Font");
  const label = document.createElement("label");
  label.textContent = "Tên phông chữ / URL / Mã nhúng Google Fonts";
  label.style.display = "block";
  const input = document.createElement("input");
  input.type = "text";
  input.maxLength = 4096;
  input.className = "inp";
  input.placeholder = "Ví dụ: Be Vietnam Pro";
  input.style.cssText = "width:100%;margin:8px 0;";
  label.appendChild(input);
  const quick = document.createElement("div");
  quick.className = "legal-font-quick";
  quick.setAttribute("role", "group");
  quick.setAttribute("aria-label", "Gợi ý phông chữ");
  quick.style.cssText = "display:flex;flex-wrap:wrap;gap:5px;padding:2px;";
  const status = document.createElement("p");
  status.setAttribute("role", "status");
  status.style.cssText = "margin:8px 0;white-space:normal;overflow-wrap:anywhere;";
  const preview = document.createElement("div");
  preview.textContent = "Xem trước: Mãi yêu KiwiKiwi~ — since 2026";
  preview.style.cssText = "padding:12px;margin:8px 0;border:1px solid var(--border-subtle);border-radius:8px;background:var(--bg-input);font-size:18px;line-height:1.6;white-space:normal;";
  const actions = document.createElement("div");
  actions.style.cssText = "display:flex;gap:8px;flex-wrap:wrap;";
  let savedRange = null;
  editor.on("selection-change", (range) => {
    if (range) savedRange = { index: range.index, length: range.length };
  });
  let selected = "";
  let hovered = null;
  let revision = 0;
  let debounce = null;
  const apply = createFontButton("Áp dụng", () => {
    if (!selected) return;
    applyFont(`'${selected}', sans-serif`);
  }, "primary");
  apply.disabled = true;
  function applyFont(value) {
    if (!editor.root.isConnected) return;
    editor.focus();
    const range = savedRange || { index: 0, length: 0 };
    editor.setSelection(range.index, range.length, "silent");
    editor.format("font", value, "user");
    picker.open = false;
  }
  function renderPreview() {
    updatePreviewBox(preview, hovered?.name || selected);
  }
  async function resolvePreview(rawInput, isCurrent) {
    let parsed;
    try {
      parsed = parseFontInput(rawInput);
      await loadGoogleFontPreview(parsed.families);
      return parsed;
    } catch (error) {
      if (error.message === GOOGLE_FONT_ERROR.network || !isCurrent()) throw error;
      const normalized = normalizeGoogleFontName(rawInput);
      const [canonical] = parsed && /^[A-Za-z0-9 _-]+$/.test(rawInput.trim())
        ? suggestFonts(rawInput, savedFonts) : [];
      const key = searchKey(rawInput);
      const alias = canonical && (searchKey(canonical) === key
        || ["tiktok", "viet", "vietnam", "jakarta", "jetbrains"].includes(key)) ? canonical : "";
      let failure = error;
      for (const candidate of new Set([normalized, alias])) {
        if (!candidate || candidate === parsed?.families[0]) continue;
        try {
          const fallback = parseFontInput(candidate);
          await loadGoogleFontPreview(fallback.families);
          return fallback;
        } catch (fallbackError) {
          failure = fallbackError;
          if (failure.message === GOOGLE_FONT_ERROR.network || !isCurrent()) break;
        }
      }
      throw failure;
    }
  }
  async function updatePreview() {
    const token = ++revision;
    const isCurrent = () => token === revision && picker.isConnected;
    const rawInput = input.value;
    selected = "";
    apply.disabled = true;
    renderPreview();
    setPickerStatus(status);
    if (!rawInput.trim()) return;
    setPickerStatus(status, "Đang tải phông chữ…");
    try {
      const parsed = await resolvePreview(rawInput, isCurrent);
      if (!isCurrent()) return;
      const { families } = parsed;
      selected = families[0];
      renderPreview();
      const popular = new Set(GOOGLE_FONT_NAMES.map(searchKey));
      savedFonts = readSavedFonts();
      families.forEach((name) => {
        if (!popular.has(searchKey(name)) && !savedFonts.some((saved) => searchKey(saved) === searchKey(name))) {
          savedFonts = [name, ...savedFonts].slice(0, MAX_SAVED_FONTS);
        }
      });
      writeSavedFonts(savedFonts);
      setPickerStatus(status, `Xem trước: ${selected}${families.length > 1 ? ` · Đã tải ${families.length} phông` : ""}`);
      apply.disabled = false;
    } catch (error) {
      if (!isCurrent()) return;
      selected = "";
      apply.disabled = true;
      setPickerStatus(status, error.message || GOOGLE_FONT_ERROR.generic);
    }
  }
  function chooseFont(name) {
    clearTimeout(debounce);
    quick.hidden = true;
    hovered = null;
    input.value = name;
    updatePreview();
  }
  function startHoverPreview(name) {
    const hover = { name };
    hovered = hover;
    renderPreview();
    loadGoogleFontPreview([name]).catch(() => {
      if (hovered !== hover) return;
      clearHoverPreview(name);
    });
  }
  function clearHoverPreview(name) {
    if (hovered?.name !== name) return;
    hovered = null;
    renderPreview();
  }
  function showSuggestions(names) {
    renderSuggestionChips(quick, names, chooseFont, startHoverPreview, clearHoverPreview);
  }
  function searchAndPreview() {
    const query = input.value.trim();
    showSuggestions(query ? suggestFonts(query, savedFonts) : randomFontSuggestions(savedFonts));
    updatePreview();
  }
  input.addEventListener("input", () => {
    revision++;
    selected = "";
    hovered = null;
    quick.hidden = true;
    renderPreview();
    apply.disabled = true;
    setPickerStatus(status, input.value.trim() ? "Đang tìm kiếm..." : "");
    clearTimeout(debounce);
    debounce = setTimeout(searchAndPreview, 450);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" && !quick.hidden) {
      event.preventDefault();
      quick.querySelector("button")?.focus();
    } else if (event.key === "Enter") {
      event.preventDefault();
      clearTimeout(debounce);
      searchAndPreview();
    }
  });
  picker.addEventListener("pointerdown", (event) => {
    if (summary.contains(event.target)) savedRange = editor.getSelection() || savedRange;
  });
  picker.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { picker.open = false; summary.focus(); }
  });
  let viewportListeners;
  const panelObserver = new ResizeObserver(repositionPanel);
  function stopTrackingViewport() {
    viewportListeners?.abort();
    panelObserver.disconnect();
  }
  function repositionPanel(event) {
    if (!picker.open || !picker.isConnected) {
      stopTrackingViewport();
      return;
    }
    if (event?.target instanceof Node && panel.contains(event.target)) return;
    const height = window.visualViewport?.height ?? window.innerHeight;
    positionViewportPopover(summary, panel, { maxHeight: height * 0.7 });
  }
  picker.addEventListener("toggle", () => {
    hovered = null;
    renderPreview();
    stopTrackingViewport();
    if (picker.open) {
      savedRange = editor.getSelection() || savedRange;
      savedFonts = readSavedFonts();
      showSuggestions(randomFontSuggestions(savedFonts));
      repositionPanel();
      viewportListeners = new AbortController();
      const options = { passive: true, signal: viewportListeners.signal };
      window.addEventListener("resize", repositionPanel, options);
      window.addEventListener("orientationchange", repositionPanel, options);
      window.addEventListener("scroll", repositionPanel, { ...options, capture: true });
      window.visualViewport?.addEventListener("resize", repositionPanel, options);
      window.visualViewport?.addEventListener("scroll", repositionPanel, options);
      panelObserver.observe(panel);
      panelObserver.observe(summary);
      input.focus({ preventScroll: true });
    }
  });
  actions.append(apply, createFontButton("Mặc định", () => applyFont(false)), createFontButton("Đóng", () => { picker.open = false; }));
  panel.append(label, quick, status, preview, actions);
  picker.appendChild(panel);
  toolbar.appendChild(picker);
}

export function sanitizeLegalHref(value) {
  const href = String(value || "").trim().replace(/[\u0000-\u001f\u007f]/g, "");
  return SAFE_HREF_RE.test(href) ? href.slice(0, 512) : "";
}

function registerFormats(Quill) {
  if (formatsRegistered) return;
  const { Scope, StyleAttributor } = Quill.import("parchment");

  const BuiltinFontStyle = Quill.import("attributors/style/font");
  class FontStyle extends BuiltinFontStyle.constructor {
    canAdd(node, value) {
      const fonts = String(value).split(",");
      return String(value).length <= 160 && fonts.length <= 5
        && fonts.every((font) => /^-?[A-Za-z0-9][A-Za-z0-9 _-]{0,60}$/.test(font.trim().replace(/^(['"])(.*)\1$/, "$2")))
        && super.canAdd(node, value);
    }
  }

  class SizeStyle extends StyleAttributor {
    canAdd(node, value) {
      const size = String(value);
      return /^\d{1,2}(?:\.\d{1,2})?(?:px|rem|em|%)$/i.test(size)
        && (!size.endsWith("px") || (parseFloat(size) >= 10 && parseFloat(size) <= 72))
        && super.canAdd(node, value);
    }
  }

  const Link = Quill.import("formats/link");
  class LegalLink extends Link {
    static sanitize(value) {
      const href = sanitizeLegalHref(value);
      return href ? super.sanitize(href) : this.SANITIZED_URL;
    }
  }

  const BlockEmbed = Quill.import("blots/block/embed");
  class Divider extends BlockEmbed {
    static blotName = "divider";
    static tagName = "HR";
  }

  Quill.register({
    "formats/font": new FontStyle("font", "font-family", { scope: Scope.INLINE }),
    "formats/size": new SizeStyle("size", "font-size", { scope: Scope.INLINE }),
    "formats/align": Quill.import("attributors/style/align"),
    "formats/link": LegalLink,
    "formats/divider": Divider,
  }, true);

  const icons = Quill.import("ui/icons");
  icons.undo = '<svg viewBox="0 0 18 18"><path class="ql-stroke" d="M3 7h7a3 3 0 0 1 0 6H7 M6 4 3 7l3 3"/></svg>';
  icons.redo = '<svg viewBox="0 0 18 18"><path class="ql-stroke" d="M15 7H8a3 3 0 0 0 0 6h3 M12 4l3 3-3 3"/></svg>';
  icons.divider = '<svg viewBox="0 0 18 18"><path class="ql-stroke" d="M3 9h12"/></svg>';
  formatsRegistered = true;
}

function labelControls(toolbar) {
  const pickerChoices = {
    font: FONT_CHOICES,
    header: HEADER_CHOICES,
    size: new Map([["", "Mặc định"], ...FONT_SIZES.map((px) => [`${px}px`, `${px} px`])]),
  };
  toolbar.setAttribute("role", "group");
  toolbar.setAttribute("aria-label", "Định dạng văn bản");
  toolbar.querySelectorAll("button, .ql-picker").forEach((control) => {
    const kind = Object.keys(LABELS).find((name) => control.classList.contains(`ql-${name}`)) || "list";
    const label = LABELS[`${kind}:${control.value}`] || LABELS[kind];
    const target = control.querySelector(".ql-picker-label") || control;
    target.setAttribute("aria-label", label);
    target.title = label;
    const choices = pickerChoices[kind];
    if (!choices) return;
    target.dataset.label = choices.get("") || label;
    control.querySelectorAll(".ql-picker-item").forEach((item) => {
      const value = item.dataset.value || "";
      const choice = choices.get(value);
      if (!choice) return;
      item.dataset.label = choice;
      item.setAttribute("aria-label", choice);
      item.title = choice;
      if (kind === "font" && value) item.style.fontFamily = value;
    });
  });
}

export function createLegalQuill(mount, isAdmin) {
  const Quill = window.Quill;
  if (!Quill) throw new Error("Không tải được trình soạn thảo Quill.");
  registerFormats(Quill);
  const editor = new Quill(mount, {
    theme: "snow",
    readOnly: !isAdmin,
    bounds: mount.parentElement,
    formats: [
      "font", "header", "size", "bold", "italic", "underline", "strike", "color",
      "background", "align", "list", "indent", "blockquote", "divider", "link",
    ],
    modules: {
      history: { userOnly: true, maxStack: 50 },
      toolbar: isAdmin ? {
        container: [
          [{ font: [false, ...Array.from(FONT_CHOICES.keys()).slice(1)] },
            { header: [1, 2, 3, 4, false] },
            { size: [false, ...FONT_SIZES.map((px) => `${px}px`)] }],
          ["bold", "italic", "underline", "strike"],
          [{ color: [] }, { background: [] }, { align: [] }],
          [{ list: "ordered" }, { list: "bullet" }, "blockquote", "divider", "link"],
          ["undo", "redo", "clean"],
        ],
        handlers: {
          undo() { this.quill.history.undo(); },
          redo() { this.quill.history.redo(); },
          divider() {
            const range = this.quill.getSelection();
            if (!range) return;
            this.quill.insertEmbed(range.index, "divider", true, "user");
            this.quill.setSelection(range.index + 1, 0, "silent");
          },
        },
      } : false,
    },
  });

  if (isAdmin) {
    const toolbar = editor.getModule("toolbar").container;
    labelControls(toolbar);
    mountGoogleFontPicker(editor, toolbar);
  }
  if (isAdmin) {
    const linkInput = editor.theme.tooltip.textbox;
    linkInput.dataset.link = "https://… hoặc /đường-dẫn";
    linkInput.setAttribute("aria-label", "Địa chỉ liên kết");
  }
  editor.root.setAttribute("role", "textbox");
  editor.root.setAttribute("aria-multiline", "true");
  editor.root.setAttribute("aria-readonly", String(!isAdmin));
  editor.root.setAttribute("aria-label", mount.dataset.editorLabel);
  return editor;
}

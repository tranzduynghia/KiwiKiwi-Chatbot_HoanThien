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
const GOOGLE_FONT_NAMES = ["Be Vietnam Pro", "Inter", "Roboto", "Merriweather", "Lora", "Montserrat", "Playfair Display"];
const SAFE_FONT_NAME = /^[A-Za-z0-9][A-Za-z0-9 _-]{0,60}$/;
const SYSTEM_FONTS = new Set(["georgia", "system-ui", "sans-serif", "serif", "monospace", "arial", "helvetica", "times new roman", "segoe ui", "-apple-system", "blinkmacsystemfont", "ui-sans-serif", "ui-serif", "ui-monospace", "consolas", "courier new", "menlo", "sfmono-regular"]);
const fontLoads = new Map();

function fontStylesheet(families) {
  return `https://fonts.googleapis.com/css2?${families.map((name) => `family=${encodeURIComponent(name)}:wght@400;500;600;700`).join("&")}&display=swap`;
}

// Không gắn HTML người dùng vào DOM: chỉ đọc href của link trong một tài liệu rời.
export function parseGoogleFontInput(raw) {
  let input = String(raw || "").trim();
  if (!input || input.length > 4096) throw new Error("Vui lòng nhập tên phông chữ, URL hoặc mã nhúng Google Fonts.");
  if (input.includes("<")) {
    const parsed = new DOMParser().parseFromString(input, "text/html");
    const links = Array.from(parsed.querySelectorAll('link[rel="stylesheet"][href]'));
    if (links.length !== 1) throw new Error("Mã nhúng cần chứa đúng một liên kết stylesheet Google Fonts.");
    input = links[0].getAttribute("href");
  }
  let families;
  if (/^https?:\/\//i.test(input)) {
    const url = new URL(input);
    if (url.protocol !== "https:" || url.hostname !== "fonts.googleapis.com"
      || url.port || url.username || url.password || !["/css", "/css2"].includes(url.pathname)) {
      throw new Error("Chỉ chấp nhận URL HTTPS từ fonts.googleapis.com/css hoặc /css2.");
    }
    families = url.searchParams.getAll("family").flatMap((value) => value.split("|")).map((value) => value.split(":")[0].trim());
  } else {
    families = [input.replace(/\s+/g, " ")];
  }
  families = [...new Set(families)];
  if (!families.length || families.length > 8 || families.some((name) => !SAFE_FONT_NAME.test(name))) {
    throw new Error("Tên phông chữ không hợp lệ (tối đa 8 phông, 61 ký tự mỗi tên).");
  }
  return { families, url: fontStylesheet(families) };
}

function loadGoogleFonts(families) {
  const url = fontStylesheet(families);
  if (fontLoads.has(url)) return fontLoads.get(url);
  if (fontLoads.size >= 32) return Promise.reject(new Error("Đã đạt giới hạn tải phông chữ; vui lòng tải lại trang."));
  const promise = new Promise((resolve, reject) => {
    const existing = Array.from(document.head.querySelectorAll('link[rel="stylesheet"]')).find((link) => link.href === url);
    if (existing?.sheet) { resolve(); return; }
    const link = existing || document.createElement("link");
    const timer = setTimeout(() => finish(new Error("Tải phông chữ quá hạn. Vui lòng thử lại.")), 12000);
    function finish(error) {
      clearTimeout(timer);
      link.removeEventListener("load", onLoad);
      link.removeEventListener("error", onError);
      if (error) {
        link.remove();
        reject(error);
      } else resolve();
    }
    function onLoad() { finish(); }
    function onError() { finish(new Error("Không tải được Google Font. Kiểm tra tên phông chữ hoặc kết nối.")); }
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
  return Promise.all([...families].map((name) => loadGoogleFonts([name]).catch(() => {})));
}

function mountGoogleFontPicker(editor, toolbar) {
  const picker = document.createElement("details");
  picker.className = "legal-google-font-picker";
  picker.style.cssText = "position:relative;display:inline-block;vertical-align:middle;font:12px sans-serif;color:var(--text-primary);";
  const summary = document.createElement("summary");
  summary.textContent = "Google Fonts ▾";
  summary.style.cssText = "cursor:pointer;padding:6px 10px;border:1px solid var(--border-subtle);border-radius:8px;background:var(--bg-input);";
  picker.appendChild(summary);
  const panel = document.createElement("div");
  panel.style.cssText = "position:absolute;left:0;top:100%;z-index:45;width:min(340px,75vw);padding:14px;border:1px solid var(--border-strong);border-radius:12px;background:var(--bg-elevated,var(--bg-base));box-shadow:0 12px 32px #0004;color:var(--text-primary);";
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
  quick.style.cssText = "display:flex;flex-wrap:wrap;gap:5px;";
  const status = document.createElement("p");
  status.setAttribute("role", "status");
  status.style.cssText = "margin:8px 0;white-space:normal;";
  const preview = document.createElement("div");
  preview.textContent = "Tiếng Việt có dấu & Abc 123 — Mẫu xem trước font chữ";
  preview.style.cssText = "padding:12px;margin:8px 0;border:1px solid var(--border-subtle);border-radius:8px;background:var(--bg-input);font-size:18px;line-height:1.6;white-space:normal;";
  const actions = document.createElement("div");
  actions.style.cssText = "display:flex;gap:8px;flex-wrap:wrap;";
  function button(text, handler) {
    const el = document.createElement("button");
    el.type = "button";
    el.textContent = text;
    el.className = "btn-ghost";
    // Ghi đè kích thước nút mặc định 28px của toolbar Quill.
    el.style.cssText = "width:auto;height:auto;float:none;padding:6px 8px;color:inherit;";
    el.addEventListener("click", handler);
    return el;
  }
  let savedRange = null;
  editor.on("selection-change", (range) => {
    if (range) savedRange = { index: range.index, length: range.length };
  });
  let selected = "";
  let revision = 0;
  let debounce = null;
  const apply = button("Áp dụng", () => {
    if (!selected) return;
    applyFont(`'${selected}', sans-serif`);
  });
  apply.disabled = true;
  function applyFont(value) {
    if (!editor.root.isConnected) return;
    editor.focus();
    const range = savedRange || { index: 0, length: 0 };
    editor.setSelection(range.index, range.length, "silent");
    editor.format("font", value, "user");
    picker.open = false;
  }
  async function updatePreview() {
    const token = ++revision;
    selected = "";
    apply.disabled = true;
    try {
      const { families } = parseGoogleFontInput(input.value);
      status.textContent = "Đang tải phông chữ…";
      await loadGoogleFonts(families);
      if (token !== revision || !picker.isConnected) return;
      selected = families[0];
      preview.style.fontFamily = `'${selected}', sans-serif`;
      if (document.fonts?.load) await document.fonts.load(`18px "${selected}"`, "Tiếng Việt");
      if (token !== revision || !picker.isConnected) return;
      status.textContent = `Xem trước: ${selected}${families.length > 1 ? ` · Đã tải ${families.length} phông` : ""}`;
      apply.disabled = false;
    } catch (error) {
      if (token !== revision) return;
      selected = "";
      apply.disabled = true;
      status.textContent = error.message || "Không tải được phông chữ.";
    }
  }
  GOOGLE_FONT_NAMES.forEach((name) => quick.appendChild(button(name, () => {
    clearTimeout(debounce);
    input.value = name;
    updatePreview();
  })));
  input.addEventListener("input", () => {
    revision++;
    selected = "";
    apply.disabled = true;
    clearTimeout(debounce);
    debounce = setTimeout(updatePreview, 450);
  });
  picker.addEventListener("pointerdown", (event) => {
    if (summary.contains(event.target)) savedRange = editor.getSelection() || savedRange;
  });
  picker.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { picker.open = false; summary.focus(); }
  });
  picker.addEventListener("toggle", () => {
    if (picker.open) {
      savedRange = editor.getSelection() || savedRange;
      input.focus();
    }
  });
  actions.append(apply, button("Mặc định", () => applyFont(false)), button("Đóng", () => { picker.open = false; }));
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

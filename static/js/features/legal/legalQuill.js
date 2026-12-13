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

export function sanitizeLegalHref(value) {
  const href = String(value || "").trim().replace(/[\u0000-\u001f\u007f]/g, "");
  return SAFE_HREF_RE.test(href) ? href.slice(0, 512) : "";
}

function registerFormats(Quill) {
  if (formatsRegistered) return;
  const { Scope, StyleAttributor } = Quill.import("parchment");

  class FontStyle extends StyleAttributor {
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

  if (isAdmin) labelControls(editor.getModule("toolbar").container);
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

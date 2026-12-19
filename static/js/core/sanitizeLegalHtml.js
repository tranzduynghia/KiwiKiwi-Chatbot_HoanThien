const ALLOWED_TAGS = new Set([
  "P", "BR", "H1", "H2", "H3", "H4", "STRONG", "B", "EM", "I", "U", "S",
  "SPAN", "DIV", "UL", "OL", "LI", "BLOCKQUOTE", "HR", "A",
]);
const DROP_CONTENT_TAGS = new Set([
  "SCRIPT", "STYLE", "IFRAME", "OBJECT", "EMBED", "APPLET", "SVG", "MATH", "NOSCRIPT", "TEMPLATE",
]);
const ALIGN_VALUES = new Set(["left", "center", "right", "justify"]);
const STYLE_PROPERTIES = ["fontFamily", "fontSize", "textAlign", "color", "backgroundColor"];

function sanitizeHref(raw) {
  const href = String(raw || "").trim();
  if (!href || /[\u0000-\u001f\\]/.test(href)) return "";
  if (href.startsWith("/") && !href.startsWith("//")) return href;
  try {
    const url = new URL(href);
    return url.protocol === "https:" && !url.username && !url.password ? url.href : "";
  } catch {
    return "";
  }
}

function copySafeStyles(source, target) {
  const style = source.style;
  if (!style) return;
  const family = String(style.fontFamily || "").trim();
  if (family && family.length <= 160 && /^[\w\s,'"-]+$/.test(family)) {
    target.style.fontFamily = family;
  }
  const size = String(style.fontSize || "").trim();
  const pxSize = size.toLowerCase().endsWith("px") ? Number.parseFloat(size.slice(0, -2)) : NaN;
  if ((Number.isFinite(pxSize) && pxSize >= 10 && pxSize <= 72)
    || /^\d{1,3}(?:\.\d{1,2})?(?:rem|em|%)$/i.test(size)) {
    target.style.fontSize = size;
  }
  const align = String(style.textAlign || "").trim().toLowerCase();
  if (ALIGN_VALUES.has(align)) target.style.textAlign = align;
  for (const property of ["color", "backgroundColor"]) {
    const color = String(style[property] || "").trim();
    if (/^(?:#[0-9a-f]{3,8}|[a-z]{3,20}|rgba?\([\d\s.,%]+\))$/i.test(color)) {
      target.style[property] = color;
    }
  }
}

/** Parse rich text into an inert template, then rebuild only explicitly allowed HTML nodes. */
export function sanitizeLegalHtml(rawHtml) {
  const template = document.createElement("template");
  template.innerHTML = String(rawHtml || "").slice(0, 48000);

  function cleanNode(node) {
    if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent || "");
    if (node.nodeType !== Node.ELEMENT_NODE) return document.createDocumentFragment();
    const tag = node.tagName.toUpperCase();
    if (DROP_CONTENT_TAGS.has(tag)) return document.createDocumentFragment();

    if (!ALLOWED_TAGS.has(tag)) {
      const fragment = document.createDocumentFragment();
      Array.from(node.childNodes).forEach((child) => fragment.appendChild(cleanNode(child)));
      return fragment;
    }

    const element = document.createElement(tag.toLowerCase());
    copySafeStyles(node, element);
    for (const className of node.classList) {
      if (/^ql-indent-[1-8]$/.test(className)) element.classList.add(className);
      if (/^ql-align-(center|right|justify)$/.test(className) && !element.style.textAlign) {
        element.style.textAlign = className.slice("ql-align-".length);
      }
    }

    if (tag === "A") {
      const href = sanitizeHref(node.getAttribute("href"));
      if (href) {
        element.setAttribute("href", href);
        if (href.startsWith("https://")) {
          element.setAttribute("target", "_blank");
          element.setAttribute("rel", "noopener noreferrer");
        }
      }
    }

    Array.from(node.childNodes).forEach((child) => element.appendChild(cleanNode(child)));
    return element;
  }

  const fragment = document.createDocumentFragment();
  Array.from(template.content.childNodes).forEach((child) => fragment.appendChild(cleanNode(child)));
  return fragment;
}

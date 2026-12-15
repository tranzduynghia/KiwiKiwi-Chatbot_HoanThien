"""Bộ lọc làm sạch HTML Rich-Text chuẩn HTML5 bằng `nh3` (chống mXSS & XSS)."""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import quote_plus

import nh3

ALLOWED_TAGS = frozenset({
    "p",
    "br",
    "h1",
    "h2",
    "h3",
    "h4",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "s",
    "span",
    "div",
    "ul",
    "ol",
    "li",
    "blockquote",
    "hr",
    "a",
})

VOID_TAGS = frozenset({"br", "hr"})

# Các thẻ nguy hiểm bị loại bỏ hoàn toàn cả thẻ lẫn nội dung bên trong
DROP_CONTENT_TAGS = frozenset({
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "applet",
    "svg",
    "math",
    "noscript",
    "template",
})

SAFE_HREF_RE = re.compile(r"^(?:/(?![/\\])|https://)", re.IGNORECASE)

# Chỉ cho phép các thuộc tính CSS inline dùng để định dạng văn bản.
ALLOWED_STYLE_PROPS = frozenset({"font-family", "font-size", "text-align", "color", "background-color"})
_QUILL_BLOCK_CLASSES = frozenset({
    "ql-align-center",
    "ql-align-right",
    "ql-align-justify",
    *(f"ql-indent-{level}" for level in range(1, 9)),
})
_QUILL_CLASS_TAGS = ("p", "h1", "h2", "h3", "h4", "div", "li", "blockquote")
_DANGEROUS_CSS_RE = re.compile(r"(?:url\s*\(|expression\s*\(|javascript:|vbscript:|data:|@import|<|>|\\|[;{}]|behavior\s*:)", re.IGNORECASE)
_SAFE_FONT_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,60}$")
_FONT_SIZE_RE = re.compile(r"^(?:\d{1,2}(?:\.\d{1,2})?(?:px|rem|em|%))$", re.IGNORECASE)
_TEXT_ALIGN_VALUES = frozenset({"left", "center", "right", "justify"})
_COLOR_RE = re.compile(
    r"^(?:#[0-9a-fA-F]{3,8}|rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\)|rgba\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*(?:0|1|0?\.\d+)\s*\)|[a-zA-Z]{3,20})$"
)
_EMPTY_INLINE_RE = re.compile(r"<(strong|b|em|i|u|s|span)(?:\s+[^>]*)?>\s*</\1>", re.IGNORECASE)
_STYLE_FONT_FAMILY_RE = re.compile(r"(?:^|;)\s*font-family\s*:\s*([^;]+)", re.IGNORECASE)

BUILTIN_NON_GOOGLE_FAMILIES = frozenset({
    "inter",
    "jetbrains mono",
    "georgia",
    "system-ui",
    "-apple-system",
    "blinkmacsystemfont",
    "segoe ui",
    "times new roman",
    "times",
    "arial",
    "helvetica",
    "helvetica neue",
    "sans-serif",
    "serif",
    "monospace",
    "ui-sans-serif",
    "ui-serif",
    "ui-monospace",
    "menlo",
    "consolas",
    "courier new",
    "sfmono-regular",
})


def _sanitize_font_family(val: str) -> str:
    """Làm sạch danh sách font-family: chỉ giữ tên phông chữ hợp lệ, chặn CSS injection và ngoặc không cân xứng."""
    cleaned = str(val or "").strip()
    if not cleaned or len(cleaned) > 160 or _DANGEROUS_CSS_RE.search(cleaned):
        return ""
    if cleaned.count("'") % 2 != 0 or cleaned.count('"') % 2 != 0:
        return ""
    safe_parts: list[str] = []
    for part in [p.strip() for p in cleaned.split(",") if p.strip()][:5]:
        if (part.startswith("'") and not part.endswith("'")) or (part.endswith("'") and not part.startswith("'")):
            return ""
        if (part.startswith('"') and not part.endswith('"')) or (part.endswith('"') and not part.startswith('"')):
            return ""
        unquoted = part.strip().strip('"').strip("'").strip()
        if not unquoted or not _SAFE_FONT_TOKEN_RE.fullmatch(unquoted):
            continue
        safe_parts.append(f"'{unquoted}'" if " " in unquoted else unquoted)
    return ", ".join(safe_parts)


def sanitize_inline_style(raw_style: Optional[str]) -> str:
    """Giữ các kiểu chữ, cỡ chữ, căn lề, màu chữ và màu nền hợp lệ."""
    if not raw_style:
        return ""
    text = str(raw_style).strip()
    if not text:
        return ""

    safe_parts: list[str] = []
    for declaration in text.split(";"):
        if ":" not in declaration:
            continue
        prop_raw, val_raw = declaration.split(":", 1)
        prop = prop_raw.strip().lower()
        val = " ".join(val_raw.strip().split())
        if prop not in ALLOWED_STYLE_PROPS or not val or _DANGEROUS_CSS_RE.search(val):
            continue

        if prop == "font-family":
            clean_fam = _sanitize_font_family(val)
            if clean_fam:
                safe_parts.append(f"font-family: {clean_fam}")
        elif prop == "font-size":
            if _FONT_SIZE_RE.fullmatch(val):
                # Hỗ trợ cỡ chữ tùy ý 10px - 72px
                if val.lower().endswith("px"):
                    try:
                        px = float(val[:-2])
                        if 10.0 <= px <= 72.0:
                            fmt = f"{int(px)}px" if px.is_integer() else f"{round(px, 1)}px"
                            safe_parts.append(f"font-size: {fmt}")
                    except ValueError:
                        pass
                else:
                    safe_parts.append(f"font-size: {val.lower()}")
        elif prop == "text-align":
            low = val.lower()
            if low in _TEXT_ALIGN_VALUES:
                safe_parts.append(f"text-align: {low}")
        elif prop in {"color", "background-color"}:
            if _COLOR_RE.fullmatch(val):
                safe_parts.append(f"{prop}: {val}")

    return "; ".join(safe_parts)


def sanitize_href(raw_href: Optional[str]) -> str:
    """Chỉ cho phép đường dẫn nội bộ `/...` hoặc liên kết ngoài `https://...`; chặn tuyệt đối `javascript:` / `data:`."""
    if not raw_href:
        return ""
    cleaned = "".join(ch for ch in str(raw_href).strip() if ord(ch) >= 32 and ord(ch) != 127)
    if not cleaned or not SAFE_HREF_RE.match(cleaned):
        return ""
    return cleaned[:512]


_EXTERNAL_ANCHOR_RE = re.compile(r'<a\s+([^>]*href="https://[^"]*"[^>]*)>', re.IGNORECASE)


def _filter_legal_attribute(tag: str, attr: str, value: str) -> Optional[str]:
    """Lọc style và liên kết, để nh3 áp dụng danh sách lớp CSS được phép."""
    if attr == "style":
        cleaned_style = sanitize_inline_style(value)
        return cleaned_style or None
    if tag == "a" and attr == "href":
        cleaned_href = sanitize_href(value)
        return cleaned_href or None
    if attr == "class":
        return value  # nh3 tiếp tục lọc từng lớp bằng allowed_classes.
    return None


def _ensure_external_link_rel(cleaned_html: str) -> str:
    """Gắn `target="_blank" rel="noopener noreferrer"` cho mọi liên kết `https://` đã được lọc."""
    def _add_rel(match: re.Match[str]) -> str:
        attrs = match.group(1).strip()
        if "target=" not in attrs.lower():
            attrs += ' target="_blank"'
        if "rel=" not in attrs.lower():
            attrs += ' rel="noopener noreferrer"'
        return f"<a {attrs}>"

    return _EXTERNAL_ANCHOR_RE.sub(_add_rel, cleaned_html)


def sanitize_legal_html(raw_html: Optional[str], *, max_length: int = 48000) -> str:
    """Làm sạch nội dung HTML Rich-Text chuẩn HTML5 bằng `nh3`; nếu là văn bản thuần thì bọc `<p>` an toàn."""
    text = str(raw_html or "").replace("\r\n", "\n").strip()
    if not text:
        return ""
    if len(text) > max_length:
        text = text[:max_length]

    # Nếu nội dung cũ là văn bản thuần không có thẻ HTML, tự động chuyển đoạn thành `<p>`
    if "<" not in text:
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        return "".join(
            "<p>" + "<br />".join(html.escape(line, quote=False) for line in p.split("\n")) + "</p>"
            for p in paragraphs
        )

    cleaned = nh3.clean(
        text,
        tags=set(ALLOWED_TAGS),
        clean_content_tags=set(DROP_CONTENT_TAGS),
        attributes={"*": {"style"}, "a": {"href"}},
        allowed_classes={tag: set(_QUILL_BLOCK_CLASSES) for tag in _QUILL_CLASS_TAGS},
        attribute_filter=_filter_legal_attribute,
        strip_comments=True,
        link_rel=None,
        url_schemes={"https"},
    )
    cleaned = _ensure_external_link_rel(cleaned)
    for _ in range(4):
        next_cleaned = _EMPTY_INLINE_RE.sub("", cleaned)
        if next_cleaned == cleaned:
            break
        cleaned = next_cleaned
    return cleaned.strip()


def extract_google_font_families(sanitized_html: Optional[str]) -> list[str]:
    """Trích xuất danh sách tên Google Font duy nhất xuất hiện trong HTML đã làm sạch."""
    if not sanitized_html:
        return []
    found: list[str] = []
    seen: set[str] = set()
    class FontParser(HTMLParser):
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            for attr, value in attrs:
                if attr != "style" or not value:
                    continue
                for match in _STYLE_FONT_FAMILY_RE.finditer(value):
                    safe_family = _sanitize_font_family(match.group(1))
                    for part in safe_family.split(","):
                        name = part.strip().strip('"').strip("'").strip()
                        low = name.lower()
                        if not name or low in BUILTIN_NON_GOOGLE_FAMILIES or low in seen:
                            continue
                        if len(found) >= 8:
                            return
                        seen.add(low)
                        found.append(name)

    # Parse đúng ranh giới thuộc tính, kể cả tên font được bao bằng &quot;.
    parser = FontParser(convert_charrefs=True)
    parser.feed(str(sanitized_html)[:48000])
    parser.close()
    return found


def build_google_fonts_stylesheet_urls(sanitized_html: Optional[str]) -> list[str]:
    """Tạo URL `<link>` Google Fonts CSS2 nhẹ (served trực tiếp bởi Google CDN, 0 MB RAM Northflank)."""
    families = extract_google_font_families(sanitized_html)
    if not families:
        return []
    query_parts = [f"family={quote_plus(name)}:wght@400;500;600;700" for name in families[:8]]
    return [f"https://fonts.googleapis.com/css2?{'&'.join(query_parts)}&display=swap"]

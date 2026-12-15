"""Kiểm tra dung lượng, định dạng và đọc tệp đính kèm ảnh/PDF từ Discord cho Gemini."""
from __future__ import annotations

import mimetypes

import discord
from google.genai import types

from app.core.errors import UserError

ALLOWED_ATTACHMENT_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
    "image/heic",
    "image/heif",
    "application/pdf",
})


def _has_valid_magic_bytes(data: bytes, mime: str) -> bool:
    """Xác thực chữ ký nhị phân (magic bytes) thực tế của tệp ảnh/PDF tránh giả mạo Content-Type."""
    if not data:
        return False
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime in ("image/jpeg", "image/jpg"):
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if mime == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if mime in ("image/heic", "image/heif"):
        return len(data) >= 12 and data[4:8] == b"ftyp"
    if mime == "application/pdf":
        return data.startswith(b"%PDF-")
    return False


async def read_attachment(attachment: discord.Attachment, max_file_mb: float) -> types.Part:
    """Xác thực chặt kích thước (trước và sau khi tải), kiểu MIME và magic bytes (chặn SVG/HTML) rồi chuyển thành `types.Part`."""
    max_bytes = int(max(1.0, min(25.0, float(max_file_mb))) * 1024 * 1024)
    if attachment.size > max_bytes:
        raise UserError(f"File quá lớn (tối đa {max_file_mb:g}MB).")
    mime = (
        (attachment.content_type or "").split(";")[0].strip().lower()
        or (mimetypes.guess_type(attachment.filename)[0] or "").lower()
    )
    if mime not in ALLOWED_ATTACHMENT_MIMES:
        raise UserError("Chỉ hỗ trợ file ảnh (png/jpg/webp/gif/heic) hoặc PDF.")
    data = await attachment.read()
    if len(data) > max_bytes:
        raise UserError(f"File quá lớn (tối đa {max_file_mb:g}MB).")
    if not _has_valid_magic_bytes(data, mime):
        raise UserError("Nội dung tệp không khớp định dạng ảnh hoặc PDF hợp lệ.")
    return types.Part.from_bytes(data=data, mime_type=mime)

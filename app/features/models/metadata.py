"""Hàm phân tích metadata model Gemini (phiên bản, phân khúc, tính ổn định, nhãn hiển thị)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

@dataclass
class ModelInfo:
    """Thông tin rút gọn của một model chat dùng cho danh sách gợi ý trên Discord."""

    id: str
    display: str
    badge: str = ""
    capabilities: tuple[str, ...] = ()


def format_model_display_name(model_id: str) -> str:
    """Create a readable label when the Models API omits `display_name`."""
    clean_id = str(model_id or "").strip()
    if clean_id.lower().startswith("models/"):
        clean_id = clean_id[7:]
    if clean_id.lower().startswith("gemini-"):
        return "Gemini " + clean_id[7:].replace("-", " ").replace("_", " ").title()
    return clean_id.replace("-", " ").replace("_", " ").title() or "Gemini model"


def auto_thinking_level_for(model_id: str) -> Optional[str]:
    """Pick a fast automatic level that is supported by the known Gemini model IDs."""
    lowered = model_id.lower()
    if lowered == "gemini-4-helium":
        lowered = "gemini-helium"
    if lowered in {
        "gemini-helium",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    }:
        return "minimal"
    if version_of(lowered) >= 3:
        return "low"
    return None


def version_of(model_id: str) -> float:
    """Trích xuất số phiên bản từ tên model (ví dụ `gemini-2.5-flash` -> `2.5`)."""
    match = re.search(r"gemini-(\d+(?:\.\d+)?)", model_id.lower())
    return float(match.group(1)) if match else 0.0


def tier_of(model_id: str) -> Optional[str]:
    """Phân loại phân khúc model (`lite`, `flash`, `pro` hoặc None)."""
    lowered = model_id.lower()
    if not lowered.startswith("gemini-"):
        return None
    if "lite" in lowered:
        return "lite"
    if "flash" in lowered:
        return "flash"
    if "pro" in lowered:
        return "pro"
    return None


def is_stable(model_id: str) -> bool:
    """Kiểm tra model có phải bản ổn định (không chứa `preview` hoặc `exp`) hay không."""
    lowered = model_id.lower()
    return "preview" not in lowered and "exp" not in lowered


def resolve_badge(_model_id: str, override: dict[str, Any]) -> str:
    """Return only a manually configured tag; model metadata has no billing tier."""
    if override.get("tag"):
        return str(override["tag"])
    if override.get("is_free") is True:
        return "🆓"
    if override.get("is_free") is False:
        return "💳"
    return ""


def resolve_display_name(model_id: str, override: dict[str, Any], api_display: str = "") -> str:
    """Ưu tiên tên hiển thị tùy chỉnh trên Dashboard, sau đó tới tên API hoặc mã model."""
    if override.get("display_name"):
        return str(override["display_name"])
    return api_display or model_id

"""Chuẩn hóa dữ liệu cấu hình Model Gemini trước khi lưu vào MongoDB."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from app.core.settings import DEFAULT_FALLBACK_MODELS
from app.features.models.schemas import ModelsConfigPayload

# Gemini model IDs are passed as one URL path segment. Keep this stricter than
# MongoDB's key rules: whitespace, slashes, query delimiters, and other URL
# punctuation must never reach google-genai as part of the model parameter.
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
LEGACY_MODEL_ID_ALIASES = {"gemini-4-helium": "gemini-helium"}


def normalize_model_id(value: Any) -> str:
    """Return a lower-case, URL-safe Gemini model ID from an ID or display label."""
    raw = str(value or "").strip()
    if raw.lower().startswith("models/"):
        raw = raw[7:].strip()
    if not raw:
        raise ValueError("Model ID cannot be empty")

    if MODEL_ID_RE.fullmatch(raw) and ".." not in raw:
        model_id = raw.lower()
        return LEGACY_MODEL_ID_ALIASES.get(model_id, model_id)

    # Labels such as "Gemini 4 Helium" become "gemini-4-helium". All URL
    # delimiters are treated as separators, then the result is validated again.
    ascii_value = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    model_id = re.sub(r"[^A-Za-z0-9._-]+", "-", ascii_value).strip("-._").lower()
    model_id = re.sub(r"-+", "-", model_id)
    if not MODEL_ID_RE.fullmatch(model_id) or ".." in model_id:
        raise ValueError("Model ID cannot be normalized to a URL-safe Gemini model ID")
    return LEGACY_MODEL_ID_ALIASES.get(model_id, model_id)


def _clean_model_value(raw: Any, display_names: dict[str, str]) -> str:
    original = str(raw or "").strip()
    if not original:
        return ""
    model_id = normalize_model_id(original)
    # Preserve a label separately for UI badges and usage displays whenever an
    # incoming value was not already a canonical model ID.
    if not MODEL_ID_RE.fullmatch(original) or ".." in original:
        display_names.setdefault(model_id, original[:80])
    return model_id


def _clean_model_list(
    items: list[str], display_names: dict[str, str], *, max_items: int = 100,
) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in (items or [])[:max_items]:
        if len(str(raw or "")) > 120:
            continue
        try:
            cleaned = _clean_model_value(raw, display_names)
        except ValueError:
            continue
        if cleaned and cleaned not in seen:
            result.append(cleaned)
            seen.add(cleaned)
    return result


def sanitize_models_config(payload: ModelsConfigPayload) -> dict[str, Any]:
    """Làm sạch danh sách model, chặn khóa MongoDB nguy hiểm (`$...`), giới hạn độ dài tên hiển thị/tag và chuẩn hóa overrides."""
    clean_overrides: dict[str, dict[str, Any]] = {}
    display_names: dict[str, str] = {}
    for model_id, override in list((payload.overrides or {}).items())[:200]:
        if len(str(model_id or "")) > 120 or not isinstance(override, dict):
            continue
        try:
            clean_id = _clean_model_value(model_id, display_names)
        except ValueError:
            continue
        if not clean_id:
            continue
        entry: dict[str, Any] = {}
        if "display_name" in override and str(override["display_name"]).strip():
            entry["display_name"] = str(override["display_name"]).strip()[:80]
        if "tag" in override and str(override["tag"]).strip():
            entry["tag"] = str(override["tag"]).strip()[:16]
        if "is_free" in override and override["is_free"] is not None:
            entry["is_free"] = bool(override["is_free"])
        if "hidden" in override and override["hidden"] is not None:
            entry["hidden"] = bool(override["hidden"])
        if entry:
            clean_overrides[clean_id] = entry

    default_text_model = _clean_model_value(payload.default_text_model, display_names) if payload.default_text_model.strip() else ""
    auto_last_model = _clean_model_value(payload.auto_last_model, display_names) if payload.auto_last_model.strip() else ""
    auto_model_chain = _clean_model_list(payload.auto_model_chain, display_names)
    fallback_text = _clean_model_list(payload.fallback_text, display_names) or list(DEFAULT_FALLBACK_MODELS)
    hidden_models = _clean_model_list(payload.hidden_models, display_names)
    extra_models = _clean_model_list(payload.extra_models, display_names)

    for model_id, display_name in display_names.items():
        entry = clean_overrides.setdefault(model_id, {})
        entry.setdefault("display_name", display_name)

    return {
        "default_text_model": default_text_model,
        "auto_model_chain": auto_model_chain,
        "auto_last_model": auto_last_model,
        "fallback_text": fallback_text,
        "hidden_models": hidden_models,
        "hide_pro_models": bool(payload.hide_pro_models),
        "extra_models": extra_models,
        "model_refresh_hours": max(0.25, min(168.0, float(payload.model_refresh_hours))),
        "overrides": clean_overrides,
    }

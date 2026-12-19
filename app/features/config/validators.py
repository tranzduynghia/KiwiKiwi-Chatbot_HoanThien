"""Kiểm tra biên giá trị và chuẩn hóa dữ liệu cấu hình /ask và phiên chat."""
from __future__ import annotations

from typing import Any

from app.core.security import validate_cloudflare_tunnel_token
from app.features.models.validators import normalize_model_id

ALLOWED_THINKING_LEVELS = ("", "auto", "low", "medium", "high", "xhigh")


def sanitize_thinking_budgets(raw: Any) -> dict[str, Any]:
    """Giữ mặc định chung và kiểm tra ngân sách nguyên dương ghi đè theo model."""
    if not isinstance(raw, dict):
        raise ValueError("Ngân sách Thinking phải là một đối tượng.")
    defaults = {"low": 1024, "medium": 8192, "high": 24576}
    minimums = {"low": 128, "medium": 256, "high": 512, "xhigh": 512}

    def clean_tiers(value: Any, label: str, *, per_model: bool = False) -> dict[str, int]:
        if not isinstance(value, dict):
            raise ValueError(f"Ngân sách Thinking {label} phải là một đối tượng.")
        result = {}
        for tier, minimum in minimums.items():
            if tier not in value:
                continue
            number = value[tier]
            if per_model:
                if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
                    raise ValueError(f"Thinking {label} · {tier}: cần số nguyên token dương.")
                result[tier] = number
                continue
            if (isinstance(number, bool) or not isinstance(number, (int, float, str))
                    or isinstance(number, str) and (len(number) > 10 or not number.isascii() or not number.isdecimal())):
                raise ValueError(f"Thinking {label} · {tier}: cần số nguyên token.")
            try:
                parsed = int(number)
                if isinstance(number, float) and number != parsed:
                    raise ValueError
            except (ValueError, OverflowError):
                raise ValueError(f"Thinking {label} · {tier}: cần số nguyên hữu hạn.") from None
            result[tier] = max(minimum, min(65536, parsed))
        return result

    result: dict[str, Any] = {**defaults, **clean_tiers(raw, "Chung")}
    models = raw.get("models", {})
    if not isinstance(models, dict) or len(models) > 256:
        raise ValueError("Thinking models phải là đối tượng chứa tối đa 256 model.")
    result["models"] = {}
    for model_id, tiers in models.items():
        if (not isinstance(model_id, str) or not model_id.strip() or len(model_id) > 200
                or model_id.startswith("$") or any(ord(char) < 32 for char in model_id)
                or model_id in ("__proto__", "constructor", "prototype", "default")):
            raise ValueError("ID model trong ngân sách Thinking không hợp lệ.")
        cleaned = clean_tiers(tiers, model_id, per_model=True)
        if cleaned:
            try:
                clean_model_id = normalize_model_id(model_id)
            except ValueError:
                clean_model_id = model_id
            # Merge aliases, with explicitly canonical values taking priority.
            existing = result["models"].get(clean_model_id, {})
            result["models"][clean_model_id] = (
                {**existing, **cleaned} if model_id == clean_model_id
                else {**cleaned, **existing}
            )
    return result


def sanitize_ask_and_session(
    ask_in: dict[str, Any],
    session_in: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Chuẩn hóa toàn bộ tham số `/ask` và `session`, kẹp chặt cận trên bảo vệ container 488MB RAM."""
    thinking_level = str(ask_in.get("default_thinking_level") or "").strip().lower()
    if thinking_level not in ALLOWED_THINKING_LEVELS:
        raise ValueError("default_thinking_level không hợp lệ.")

    budgets_in = ask_in.get("thinking_budgets", {})
    clean_ask = {
        "user_cooldown": max(0.0, min(3600.0, float(ask_in.get("user_cooldown", 5.0)))),
        "max_concurrent": max(1, min(20, int(ask_in.get("max_concurrent", 2)))),
        "max_file_mb": max(1.0, min(25.0, float(ask_in.get("max_file_mb", 10.0)))),
        "allow_file": bool(ask_in.get("allow_file", True)),
        "allow_ocr": bool(ask_in.get("allow_ocr", True)),
        "allow_web_search": bool(ask_in.get("allow_web_search", True)),
        "allow_thinking": bool(ask_in.get("allow_thinking", True)),
        "default_web_search": bool(ask_in.get("default_web_search", False)),
        "default_thinking_level": thinking_level,
        "thinking_budgets": sanitize_thinking_budgets(budgets_in),
        "gemini_timeout_seconds": max(15.0, min(600.0, float(ask_in.get("gemini_timeout_seconds", 170.0)))),
        "max_retries": max(1, min(10, int(ask_in.get("max_retries", 3)))),
        "chunk_char_limit": max(500, min(1950, int(ask_in.get("chunk_char_limit", 1900)))),
        "max_reply_chunks": max(1, min(20, int(ask_in.get("max_reply_chunks", 6)))),
        "show_thoughts_embed": bool(ask_in.get("show_thoughts_embed", True)),
        "show_sources": bool(ask_in.get("show_sources", True)),
    }

    raw_ram = session_in.get("ram_limit_mb")
    ram_limit = None
    if raw_ram not in (None, "", 0, "0"):
        ram_limit = max(32, min(65536, int(raw_ram)))

    clean_session = {
        "session_idle_hours": max(0.1, min(720.0, float(session_in.get("session_idle_hours", 2.0)))),
        "max_history_messages": max(2, min(200, int(session_in.get("max_history_messages", 20)))),
        "max_history_chars": max(1000, min(200000, int(session_in.get("max_history_chars", 24000)))),
        "max_stored_chars": max(500, min(20000, int(session_in.get("max_stored_chars", 4000)))),
        "session_max_turns": max(1, min(5000, int(session_in.get("session_max_turns", 500)))),
        "sweep_minutes": max(1.0, min(1440.0, float(session_in.get("sweep_minutes", 5.0)))),
        "mongodb_quota_mb": max(1.0, min(1048576.0, float(session_in.get("mongodb_quota_mb", 512.0)))),
        "ram_limit_mb": ram_limit,
    }

    return clean_ask, clean_session


ALLOWED_PRESENCE_STATUSES = ("online", "idle", "dnd", "invisible")
ALLOWED_ACTIVITY_TYPES = ("none", "playing", "listening", "watching", "competing")


def sanitize_presence_config(
    status: str,
    activity_type: str,
    activity_text: str,
    custom_status: str = "",
    auto_rotate: bool = False,
) -> dict[str, Any]:
    """Kiểm tra hợp lệ trạng thái trực tuyến, Custom Status (bong bóng chữ), hoạt động chính và chế độ luân phiên."""
    clean_status = str(status or "online").strip().lower()
    if clean_status not in ALLOWED_PRESENCE_STATUSES:
        raise ValueError("Trạng thái hiển thị không hợp lệ (chỉ nhận online, idle, dnd, invisible).")

    clean_type = str(activity_type or "none").strip().lower()
    clean_custom = str(custom_status or "").strip()[:128]
    clean_text = str(activity_text or "").strip()[:128]

    # Tương thích ngược nếu client cũ gửi activity_type="custom": chuyển nội dung sang custom_status
    if clean_type == "custom":
        if not clean_custom and clean_text:
            clean_custom = clean_text
        clean_type = "none"
        clean_text = ""

    if clean_type not in ALLOWED_ACTIVITY_TYPES:
        raise ValueError("Loại hoạt động chính không hợp lệ (none, playing, listening, watching, competing).")

    if clean_type == "none":
        clean_text = ""

    return {
        "status": clean_status,
        "custom_status": clean_custom,
        "activity_type": clean_type,
        "activity_text": clean_text,
        "auto_rotate": bool(auto_rotate),
    }


ALLOWED_TUNNEL_MODES = ("named", "quick")


def sanitize_tunnel_config(
    *,
    cf_tunnel_enabled: bool,
    cf_tunnel_mode: str,
    cf_tunnel_token: str | None,
    tunnel_only_inbound: bool,
    proxy_headers: bool = False,
    warp_outbound_enabled: bool | None = None,
    existing_warp_enabled: bool = True,
    existing_token: str = "",
    clear_token: bool = False,
) -> dict[str, Any]:
    """Chuẩn hóa cấu hình Cloudflare Tunnel & WARP Outbound; xác thực định dạng token an toàn và giữ nguyên token cũ nếu để trống."""
    clean_mode = str(cf_tunnel_mode or "named").strip().lower()
    if clean_mode not in ALLOWED_TUNNEL_MODES:
        raise ValueError("Chế độ Cloudflare Tunnel không hợp lệ (chỉ nhận 'named' hoặc 'quick').")

    incoming_token = (cf_tunnel_token or "").strip()
    if clear_token:
        final_token = ""
    elif incoming_token:
        final_token = validate_cloudflare_tunnel_token(incoming_token)
    else:
        final_token = (existing_token or "").strip()

    enabled = bool(cf_tunnel_enabled)
    if enabled and clean_mode == "named":
        if not final_token:
            raise ValueError("Vui lòng nhập Cloudflare Tunnel Token khi bật chế độ Named Tunnel.")
        final_token = validate_cloudflare_tunnel_token(final_token)

    effective_warp = bool(existing_warp_enabled) if warp_outbound_enabled is None else bool(warp_outbound_enabled)

    return {
        "cf_tunnel_enabled": enabled,
        "cf_tunnel_mode": clean_mode,
        "cf_tunnel_token": final_token,
        "tunnel_only_inbound": bool(tunnel_only_inbound),
        "proxy_headers": bool(proxy_headers),
        "warp_outbound_enabled": effective_warp,
    }

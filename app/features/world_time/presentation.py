"""Render backend-verified time values in localized Discord embeds."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

import discord
from babel import UnknownLocaleError
from babel.dates import format_date

from app.features.location_format import format_location_label

_WEEKDAYS = dict(zip(
    ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    ("Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"),
))
_ISSUES = {
    "ambiguous_location": ("Có nhiều nơi trùng tên. Bạn muốn chọn nơi nào?", "Several places share that name. Which one did you mean?"),
    "ambiguous_timezone": ("Chữ viết tắt không đủ rõ. Hãy dùng múi giờ IANA hoặc độ lệch UTC.", "That timezone abbreviation is ambiguous. Use an IANA name or UTC offset."),
    "ambiguous_reference": ("Địa điểm tham chiếu có nhiều múi giờ. Hãy chỉ rõ thành phố hoặc múi giờ.", "The reference location has multiple time zones. Specify a city or timezone."),
    "invalid_timezone": ("Múi giờ không hợp lệ. Hãy dùng tên IANA hoặc dạng UTC+05:30.", "That timezone is invalid. Use an IANA name or an offset such as UTC+05:30."),
    "not_found": ("Chưa tìm thấy địa điểm. Hãy thêm tỉnh/bang hoặc quốc gia.", "Location not found. Add a state, region, or country."),
    "region_needs_city": ("Chưa xác minh được múi giờ cho cả khu vực. Hãy chỉ rõ thành phố.", "A timezone could not be verified for this region. Specify a city."),
    "geocoding_unavailable": ("Dịch vụ tìm địa điểm tạm thời không khả dụng.", "Location lookup is temporarily unavailable."),
    "too_many_zones": ("Quá nhiều múi giờ cho một kết quả. Hãy chia câu hỏi thành vài lượt.", "Too many time zones for one result. Split the request into smaller questions."),
    "location_not_in_conversation": ("Hãy nêu rõ địa điểm trong câu hỏi.", "Name the location in your question."),
    "time_disabled": ("Tra cứu giờ hiện tại đang tắt.", "Current-time lookup is disabled."),
}


def _safe_label(text: str) -> str:
    cleaned = " ".join(text.split()).replace("@", "@\u200b")
    return discord.utils.escape_markdown(cleaned, ignore_links=False)


def _label(text: str) -> str:
    return _safe_label(format_location_label(*text.split(",")))


def _icon(code: str) -> str:
    if re.fullmatch(r"[A-Z]{2}", code):
        return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)
    return "🕒"


def _date_label(value: str, language: str) -> str:
    try:
        return format_date(date.fromisoformat(value), format="full", locale="vi_VN" if language == "vi" else "en_US")
    except (ValueError, UnknownLocaleError):
        return value


def _day_delta(delta: int, language: str) -> str:
    if not delta:
        return ""
    if language == "vi":
        return {-1: "hôm qua", 1: "ngày mai"}.get(delta, f"lệch {delta:+d} ngày")
    if delta == -1:
        return "yesterday"
    if delta == 1:
        return "tomorrow"
    count = abs(delta)
    return f"{count} day{'s' if count != 1 else ''} {'later' if delta > 0 else 'earlier'}"


def build_time_embeds(results: tuple[dict[str, Any], ...], *, language: str = "vi") -> list[discord.Embed]:
    """Keep verified place, local date/time, IANA zone, and current offset together."""
    language = "vi" if str(language).split("-", 1)[0].casefold() == "vi" else "en"
    embeds = []
    seen = set()
    for result in results:
        lines = []
        for group in result.get("groups", ()):
            signature = (result.get("reference_timezone"), group.get("place"), tuple(row["timezone"] for row in group.get("times", ())))
            if signature in seen:
                continue
            seen.add(signature)
            if len(group.get("times", ())) > 1 or group.get("representative"):
                suffix = " · múi giờ tiêu biểu" if language == "vi" else " · representative zones"
                lines.append(f"**🌐 {_label(group['place'])}{suffix}**")
            for row in group.get("times", ()):
                delta = _day_delta(row["day_delta"], language)
                date_text = _date_label(row["local_date"], language)
                label = _label(row["label"])
                if language == "vi":
                    lines.append(
                        f"{_icon(row['country'])} **{label}**\n"
                        f"Ngày: {date_text} · Giờ: {row['local_time']}\n"
                        f"Múi giờ: {_safe_label(row['timezone'])} · Độ lệch: {_safe_label(row['utc_offset'])}"
                        + (f" · *{delta}*" if delta else "")
                    )
                else:
                    lines.append(
                        f"{_icon(row['country'])} **{label}**\n"
                        f"Date: {date_text} · Time: {row['local_time']}\n"
                        f"Time zone: {_safe_label(row['timezone'])} · UTC offset: {_safe_label(row['utc_offset'])}"
                        + (f" · *{delta}*" if delta else "")
                    )
        for issue in result.get("issues", ()):
            message = _ISSUES.get(issue.get("code"), ("Chưa thể xác minh địa điểm.", "The location could not be verified."))
            text = f"⚠️ **{_label(issue['place'])}** — {message[0 if language == 'vi' else 1]}"
            choices = "; ".join(_label(label) for label in issue.get("choices", ()))
            lines.append(f"{text}\n{choices}" if choices else text)
        if error := result.get("error"):
            message = _ISSUES.get(error.get("code"), ("Không lấy được dữ liệu giờ hiện tại. Hãy thử lại.", "Current time could not be retrieved. Please try again."))
            lines.append("⚠️ " + message[0 if language == "vi" else 1])
        page = ""
        for line in lines:
            if page and len(page) + len(line) + 2 > 3500:
                embeds.append(_embed(page, result, language))
                page = ""
            page += ("\n\n" if page else "") + line
        if page:
            embeds.append(_embed(page, result, language))
    return embeds


def _embed(description: str, result: dict[str, Any], language: str) -> discord.Embed:
    title = "Giờ địa phương" if language == "vi" else "Local time"
    embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
    if result.get("timestamp_utc"):
        fallback = (
            " · Dùng đồng hồ máy chủ thay TimeAPI" if language == "vi" else " · Server clock used instead of TimeAPI"
        ) if result.get("source") == "system_fallback" else ""
        if language == "vi":
            footer = f"So với {result['reference_timezone']} ({_date_label(result['reference_date'], language)}){fallback}"
        else:
            footer = f"Relative to {result['reference_timezone']} ({_date_label(result['reference_date'], language)}){fallback}"
        embed.set_footer(text=footer)
    return embed

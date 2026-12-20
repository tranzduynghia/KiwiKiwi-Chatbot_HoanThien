"""Render verified values, not model-generated timestamps, in Discord."""
from __future__ import annotations

import re
from typing import Any

import discord

_WEEKDAYS = dict(zip(
    ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    ("Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"),
))
_ISSUES = {
    "ambiguous_location": "Có nhiều nơi trùng tên. Bạn muốn chọn nơi nào?",
    "ambiguous_timezone": "Chữ viết tắt không đủ rõ. Hãy dùng múi giờ IANA hoặc độ lệch UTC.",
    "ambiguous_reference": "Địa điểm tham chiếu có nhiều múi giờ. Hãy chỉ rõ thành phố hoặc múi giờ.",
    "invalid_timezone": "Múi giờ không hợp lệ. Hãy dùng tên IANA hoặc dạng UTC+05:30.",
    "not_found": "Chưa tìm thấy địa điểm. Hãy thêm tỉnh/bang hoặc quốc gia.",
    "region_needs_city": "Chưa xác minh được múi giờ cho cả khu vực. Hãy chỉ rõ thành phố.",
    "geocoding_unavailable": "Dịch vụ tìm địa điểm tạm thời không khả dụng.",
    "too_many_zones": "Quá nhiều múi giờ cho một kết quả. Hãy chia câu hỏi thành vài lượt.",
    "location_not_in_conversation": "Hãy nêu rõ địa điểm trong câu hỏi.",
    "time_disabled": "Tra cứu giờ hiện tại đang tắt.",
}


def _label(text: str) -> str:
    return discord.utils.escape_markdown(" ".join(text.split()), ignore_links=False)


def _icon(code: str) -> str:
    if re.fullmatch(r"[A-Z]{2}", code):
        return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)
    return "🕒"


def build_time_embeds(results: tuple[dict[str, Any], ...]) -> list[discord.Embed]:
    """Keep each paged embed comfortably within Discord's description limit."""
    embeds = []
    seen = set()
    for result in results:
        lines = []
        for group in result.get("groups", ()):
            signature = (result["reference_timezone"], group["place"], tuple(row["timezone"] for row in group["times"]))
            if signature in seen:
                continue
            seen.add(signature)
            if len(group["times"]) > 1 or group["representative"]:
                suffix = " · múi giờ tiêu biểu" if group["representative"] else ""
                lines.append(f"**🌐 {_label(group['place'])}{suffix}**")
            for row in group["times"]:
                delta = row["day_delta"]
                day = {-1: "hôm qua", 1: "ngày mai"}.get(delta, f"lệch {delta:+d} ngày" if delta else "")
                date = "/".join(reversed(row["local_date"].split("-")))
                lines.append(f"{_icon(row['country'])} **{_label(row['label'])} · {row['local_time']}**\n"
                             f"{_WEEKDAYS[row['weekday']]}, {date} · {row['timezone']} ({row['utc_offset']})"
                             + (f" · *{day}*" if day else ""))
        for issue in result.get("issues", ()):
            text = f"⚠️ **{_label(issue['place'])}** — {_ISSUES.get(issue['code'], 'Chưa thể xác minh địa điểm.')}"
            choices = "; ".join(_label(label) for label in issue.get("choices", ()))
            lines.append(f"{text}\n{choices}" if choices else text)
        if error := result.get("error"):
            lines.append("⚠️ " + _ISSUES.get(error.get("code"), "Không lấy được dữ liệu giờ hiện tại. Hãy thử lại."))
        page = ""
        for line in lines:
            if page and len(page) + len(line) + 2 > 3500:
                embeds.append(_embed(page, result))
                page = ""
            page += ("\n\n" if page else "") + line
        if page:
            embeds.append(_embed(page, result))
    return embeds


def _embed(description: str, result: dict[str, Any]) -> discord.Embed:
    embed = discord.Embed(title="Giờ hiện tại", description=description, color=discord.Color.blurple())
    if result.get("timestamp_utc"):
        fallback = " · Dùng đồng hồ máy chủ thay TimeAPI" if result.get("source") == "system_fallback" else ""
        embed.set_footer(text=f"So với {result['reference_timezone']} ({result['reference_date']}){fallback}")
    return embed

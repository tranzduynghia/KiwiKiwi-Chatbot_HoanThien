"""Shared display-only formatting for geocoder-provided location names."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable


def _key(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", value).casefold())
    chars = []
    for char in normalized:
        category = unicodedata.category(char)
        if category.startswith("M"):
            continue
        chars.append(char if category[0] in {"L", "N"} else " ")
    return " ".join("".join(chars).split())


def _identity_key(value: str) -> str:
    """Treat a trailing parenthesized initialism as an alias, not another admin level."""
    match = re.fullmatch(r"(.+?)\s*\(([A-Z]{2,10})\)\s*", value.strip())
    if match:
        base, acronym = match.groups()
        base_key = _key(base)
        initials = "".join(word[0] for word in base_key.split() if word)
        if acronym.casefold() == initials:
            return base_key
    return _key(value)


def format_location_parts(*parts: str | None) -> tuple[str, ...]:
    """Return distinct, non-empty place/admin/country labels in provider order.

    Only display strings are normalized for comparison. The original name spelling,
    coordinates, IDs, and timezone values are never touched.
    """
    formatted: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not isinstance(part, str):
            continue
        display = " ".join(part.split()).strip()
        key = _identity_key(display) if display else ""
        if key and key not in seen:
            seen.add(key)
            formatted.append(display)
    return tuple(formatted)


def format_location_label(*parts: str | None, separator: str = ", ") -> str:
    """Join distinct geocoder-provided place labels for display."""
    return separator.join(format_location_parts(*parts))

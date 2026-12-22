"""Weather-only geocoding validation, ranking, and disambiguating labels.

This module is intentionally not used by the shared `/ask` geocoding path.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.features.weather.schemas import GeocodingCandidate

MAX_WEATHER_CANDIDATES = 25
MAX_AUTOCOMPLETE_CHOICES = 8
LOCATION_VALUE_PREFIX = "wm1:"

_ANCILLARY_QUERY_WORDS = frozenset({"airport", "airports", "station", "stations", "railway"})
_ANCILLARY_FEATURE_PREFIXES = ("AIRP", "STN", "RSTN", "RSTP", "RAIL", "RSTA")


def normalized_place_key(value: str) -> str:
    """Case/diacritic/punctuation-insensitive key while retaining Unicode letters."""
    normalized = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", value).casefold())
    chars: list[str] = []
    for char in normalized:
        category = unicodedata.category(char)
        if category.startswith("M"):
            continue
        chars.append(char if category[0] in {"L", "N"} else " ")
    return " ".join("".join(chars).split())


def _is_single_cjk_script_letter(char: str) -> bool:
    """Use Unicode character names for Han, Hiragana, Katakana, and Hangul detection."""
    if unicodedata.category(char)[0] != "L":
        return False
    name = unicodedata.name(char, "")
    return name.startswith((
        "CJK UNIFIED IDEOGRAPH",
        "CJK COMPATIBILITY IDEOGRAPH",
        "HIRAGANA",
        "KATAKANA",
        "HANGUL",
    ))


def normalize_autocomplete_query(value: str) -> str | None:
    """Normalize before deciding whether a query has enough Unicode letters/digits."""
    if not isinstance(value, str):
        return None
    normalized = " ".join(unicodedata.normalize("NFKC", value).split())
    if not normalized or len(normalized) > 100:
        return None
    key = normalized_place_key(normalized)
    # Count base letters/numbers after compatibility normalization, not UTF-8 bytes.
    meaningful = [char for char in key if unicodedata.category(char)[0] in {"L", "N"}]
    if len(meaningful) >= 2:
        return normalized
    if len(meaningful) == 1 and _is_single_cjk_script_letter(meaningful[0]):
        return normalized
    return None


def _valid_candidate(candidate: object) -> bool:
    if not isinstance(candidate, GeocodingCandidate):
        return False
    if (not isinstance(candidate.name, str) or not candidate.name.strip() or len(candidate.name) > 128
            or not candidate.name.isprintable()):
        return False
    if (isinstance(candidate.latitude, bool) or not isinstance(candidate.latitude, (int, float))
            or isinstance(candidate.longitude, bool) or not isinstance(candidate.longitude, (int, float))):
        return False
    if (not math.isfinite(float(candidate.latitude)) or not math.isfinite(float(candidate.longitude))
            or not -90 <= candidate.latitude <= 90 or not -180 <= candidate.longitude <= 180):
        return False
    for value, limit in ((candidate.admin, 128), (candidate.country, 128),
                         (candidate.country_code, 3), (candidate.feature_code, 16),
                         (candidate.timezone, 64)):
        if value is not None and (
            not isinstance(value, str) or len(value) > limit or (value and not value.isprintable())
        ):
            return False
    if candidate.population is not None and (type(candidate.population) is not int or candidate.population < 0):
        return False
    if candidate.country_code is not None and (
        not candidate.country_code.isascii()
        or not candidate.country_code.isalpha()
        or len(candidate.country_code) not in {2, 3}
    ):
        return False
    if candidate.provider_id is not None and (type(candidate.provider_id) is not int or candidate.provider_id <= 0):
        return False
    if not isinstance(candidate.timezone, str) or not candidate.timezone or len(candidate.timezone) > 64:
        return False
    try:
        ZoneInfo(candidate.timezone)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return False
    return True


def _exact_key(candidate: GeocodingCandidate) -> tuple[object, ...]:
    return (
        normalized_place_key(candidate.name),
        normalized_place_key(candidate.admin or ""),
        normalized_place_key(candidate.country or ""),
        (candidate.country_code or "").upper(),
        float(candidate.latitude),
        float(candidate.longitude),
        (candidate.feature_code or "").upper(),
        candidate.timezone or "",
    )


def _distance_m(a: GeocodingCandidate, b: GeocodingCandidate) -> float:
    lat1, lat2 = math.radians(float(a.latitude)), math.radians(float(b.latitude))
    dlat = lat2 - lat1
    dlon = math.radians(float(b.longitude) - float(a.longitude))
    haversine = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6_371_000 * 2 * math.asin(min(1.0, math.sqrt(haversine)))


def _same_geographic_entity(a: GeocodingCandidate, b: GeocodingCandidate) -> bool:
    """Collapse only close records with matching name, administrative and country evidence."""
    if normalized_place_key(a.name) != normalized_place_key(b.name):
        return False
    if not a.country_code or not b.country_code or a.country_code.upper() != b.country_code.upper():
        return False
    if not a.admin or not b.admin or normalized_place_key(a.admin) != normalized_place_key(b.admin):
        return False
    if a.country and b.country and normalized_place_key(a.country) != normalized_place_key(b.country):
        return False
    code_a, code_b = (a.feature_code or "").upper(), (b.feature_code or "").upper()
    if code_a and code_b and code_a != code_b and not (code_a.startswith("P") and code_b.startswith("P")):
        return False
    # Nearby name matches are not enough on their own; all identity evidence above is required.
    return _distance_m(a, b) <= 500


def _relevance(query: str, candidate: GeocodingCandidate) -> tuple[int, int, int, int, int, int]:
    query_key = normalized_place_key(query)
    name_key = normalized_place_key(candidate.name)
    country_code = (candidate.country_code or "").casefold()
    detail_key = normalized_place_key(" ".join(x for x in (candidate.admin, candidate.country, country_code) if x))
    all_key = " ".join(part for part in (name_key, detail_key) if part)
    q_tokens = set(query_key.split())
    name_tokens = set(name_key.split())
    all_tokens = set(all_key.split())
    name_overlap = len(q_tokens & name_tokens) / max(1, len(q_tokens))
    admin_overlap = int(bool(q_tokens & set(normalized_place_key(candidate.admin or "").split())))
    country_tokens = set(normalized_place_key(candidate.country or "").split())
    if country_code:
        country_tokens.add(country_code)
    country_overlap = int(bool(q_tokens & country_tokens))
    detail_overlap = admin_overlap + country_overlap
    unaccounted_qualifier = q_tokens - name_tokens
    has_qualifier_evidence = bool(
        unaccounted_qualifier & set(normalized_place_key(candidate.admin or "").split())
        or unaccounted_qualifier & country_tokens
    )

    if unaccounted_qualifier and not has_qualifier_evidence:
        tier, exact = 0, 0
    elif query_key and name_key == query_key:
        tier, exact = 3, 1
    elif query_key and (name_key.startswith(query_key) or query_key.startswith(name_key)):
        tier, exact = 2, 0
    elif query_key and query_key in all_key:
        tier, exact = 2, 0
    elif name_overlap >= 0.5 or detail_overlap > 0:
        tier, exact = 1, 0
    else:
        tier, exact = 0, 0
    # Qualifier evidence is a stronger signal than popularity and provider ordering.
    complete_overlap = len(q_tokens & all_tokens)
    return tier, exact, complete_overlap, admin_overlap, country_overlap, int(name_overlap * 100)


def _is_ancillary(candidate: GeocodingCandidate) -> bool:
    feature = (candidate.feature_code or "").upper()
    return feature.startswith(_ANCILLARY_FEATURE_PREFIXES)


def rank_weather_candidates(
    query: str,
    candidates: Iterable[object],
    *,
    limit: int = MAX_WEATHER_CANDIDATES,
) -> tuple[GeocodingCandidate, ...]:
    """Validate, exact-deduplicate, geographically deduplicate, then rank relevant places."""
    if limit < 1:
        return ()

    valid = [candidate for candidate in candidates if _valid_candidate(candidate)]
    exact_indexes: dict[tuple[object, ...], int] = {}
    exact_unique: list[GeocodingCandidate] = []
    for candidate in valid:
        key = _exact_key(candidate)
        index = exact_indexes.get(key)
        if index is None:
            exact_indexes[key] = len(exact_unique)
            exact_unique.append(candidate)
        else:
            existing = exact_unique[index]
            existing_quality = (existing.population or -1, bool(existing.provider_id), bool(existing.feature_code))
            candidate_quality = (candidate.population or -1, bool(candidate.provider_id), bool(candidate.feature_code))
            if candidate_quality > existing_quality:
                exact_unique[index] = candidate

    geographic_unique: list[GeocodingCandidate] = []
    for candidate in exact_unique:
        duplicate_index = next(
            (index for index, existing in enumerate(geographic_unique)
             if _same_geographic_entity(existing, candidate)),
            None,
        )
        if duplicate_index is None:
            geographic_unique.append(candidate)
        else:
            existing = geographic_unique[duplicate_index]
            # Keep the record carrying more useful metadata as the representative.
            existing_quality = (bool(existing.admin), bool(existing.country), existing.population or -1,
                                bool(existing.feature_code))
            candidate_quality = (bool(candidate.admin), bool(candidate.country), candidate.population or -1,
                                 bool(candidate.feature_code))
            if candidate_quality > existing_quality:
                geographic_unique[duplicate_index] = candidate

    query_words = set(normalized_place_key(query).split())
    explicit_ancillary = bool(query_words & _ANCILLARY_QUERY_WORDS)
    ranked: list[tuple[tuple[object, ...], GeocodingCandidate]] = []
    for candidate in geographic_unique:
        tier, exact, overlap, admin_match, country_match, name_match = _relevance(query, candidate)
        if tier == 0:
            continue
        feature = (candidate.feature_code or "").upper()
        ancillary_penalty = 1 if not explicit_ancillary and _is_ancillary(candidate) else 0
        populated_place_bonus = 1 if feature.startswith("P") else 0
        # Preserve deterministic order across provider response permutations.
        sort_key: tuple[object, ...] = (
            -tier,
            -exact,
            -overlap,
            -admin_match,
            -country_match,
            -name_match,
            ancillary_penalty,
            -populated_place_bonus,
            -int(candidate.population or 0),
            normalized_place_key(candidate.name),
            normalized_place_key(candidate.admin or ""),
            normalized_place_key(candidate.country or ""),
            candidate.latitude,
            candidate.longitude,
            feature,
        )
        ranked.append((sort_key, candidate))
    ranked.sort(key=lambda item: item[0])
    return tuple(candidate for _, candidate in ranked[:min(limit, MAX_WEATHER_CANDIDATES)])


def weather_choice_labels(candidates: tuple[GeocodingCandidate, ...]) -> tuple[str, ...]:
    """Build useful labels within Discord's 100-character string-choice name cap."""
    raw_labels: list[str] = []
    for candidate in candidates:
        parts: list[str] = []
        seen: set[str] = set()
        for part in (candidate.name, candidate.admin, candidate.country):
            if not part:
                continue
            key = normalized_place_key(part)
            if key and key not in seen:
                seen.add(key)
                parts.append(" ".join(part.split()))
        if len(parts) == 1 and (candidate.admin or candidate.country):
            parts.extend(" ".join(part.split()) for part in (candidate.admin, candidate.country) if part)
        raw_labels.append(", ".join(parts) or "Location")

    counts: dict[str, int] = {}
    for label in raw_labels:
        key = normalized_place_key(label)
        counts[key] = counts.get(key, 0) + 1
    labels: list[str] = []
    for candidate, label in zip(candidates, raw_labels):
        if counts[normalized_place_key(label)] > 1:
            suffix = f" ({candidate.latitude:.2f}, {candidate.longitude:.2f})"
            budget = max(1, 100 - len(suffix))
            label = f"{label[:budget].rstrip(' ,')}{suffix}"
        # Truncate at a word boundary when possible; code point count equals Discord's length check.
        if len(label) > 100:
            label = label[:100].rsplit(" ", 1)[0].rstrip(" ,") or label[:100]
        labels.append(label)
    return tuple(labels)


def is_weather_location_value(value: str) -> bool:
    return isinstance(value, str) and value.startswith(LOCATION_VALUE_PREFIX)


def encode_weather_location_value(location_id: str) -> str:
    return f"{LOCATION_VALUE_PREFIX}{location_id}"


def decode_weather_location_value(value: str) -> str | None:
    if not is_weather_location_value(value):
        return None
    location_id = value[len(LOCATION_VALUE_PREFIX):]
    return location_id if location_id and len(location_id) <= 128 else None

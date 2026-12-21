"""One bounded UTC snapshot for every location in a Gemini /ask turn."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable

import httpx

from app.core.timezone import DEFAULT_IANA_TIMEZONE
from app.features.weather.errors import WeatherError, WeatherInputError
from app.features.world_time.geography import Geography, Place, Resolution, normalize_place, parse_zone

TOOL_NAME = "get_current_time"
TIMEAPI_URL = "https://timeapi.io/api/Time/current/zone"
MAX_TARGETS = 8
MAX_ROWS = 40
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TOOL_POLICY = (
    "For any request for the current time, today's date or weekday, or current local time comparisons, "
    "you MUST call get_current_time. Never infer live time from context, the system prompt, search, "
    "prior turns, or model knowledge. If the tool is unavailable, say you cannot verify the current time. "
    "Send all places together using the names written by the user (city, region, country, IANA, UTC or UTC offset); "
    "add comma-separated qualifiers only if the user provided them. Do not translate or guess a timezone. "
    "Omit places only when no location was given; omit reference unless the user specified a comparison baseline. "
    "Set all_zones for requests for all zones; only set include_territories if the user explicitly includes or excludes them. "
    "If an issue is returned, ask the user to clarify from the provided choices; never choose on their behalf. "
    "Use only tool values. Mention when the list is representative. The application renders verified values separately in an embed; "
    "keep your summary short, but still answer other parts of the question."
)
DISABLED_POLICY = (
    "Live time lookup is disabled. Do not guess or report the current hour, date or weekday from context, "
    "the system prompt, prior replies, search, or model knowledge; say live time lookup is disabled."
)

# Catch common direct questions without forcing a tool for e.g. “today's weather” or a historical date.
_DIRECT_TIME = re.compile(
    r"\b(?:may gio (?:roi|o|tai|hien tai)|bay gio (?:la )?(?:may gio|thu may)|dang la may gio|"
    r"gio hien tai|gio bay gio|gio dia phuong|so sanh gio giua|hom nay (?:la )?(?:thu may|ngay(?: may| bao nhieu| gi)?)(?! mai)|"
    r"ngay hom nay la|what time is it|current (?:local )?(?:date|time|weekday)|local time in|"
    r"what(?: s| is) the (?:date|time(?! difference))|what day (?:is it|is today)|"
    r"today s date|date today|day of the week today|time in [\w ]{1,96} now)\b|\bmay gio$|^thu may$|^ngay hom nay$"
)


def is_direct_time_request(text: str) -> bool:
    return bool(_DIRECT_TIME.search(normalize_place(text)))


def read_settings(config: dict[str, Any]) -> dict[str, Any]:
    node = config.get("time_integration", {})
    if not isinstance(node, dict):
        node = {"enabled": False}
    default = node.get("default_timezone")
    zone = parse_zone(default) if isinstance(default, str) else None
    return {
        "enabled": node.get("enabled", True) is True,
        "default_timezone": zone[0] if zone else DEFAULT_IANA_TIMEZONE,
        "provider": "timeapi" if node.get("provider") == "timeapi" else "system",
    }


@dataclass
class TimeTurn:
    timestamp: datetime | None = None
    source: str = "system"
    rows: int = 0
    results: list[dict[str, Any]] = field(default_factory=list)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _render_row(place: Place, instant: datetime, reference_date: date) -> dict[str, Any]:
    validated = parse_zone(place.timezone)
    if validated is None:
        raise ValueError("Invalid result timezone")
    _, zone = validated
    local = instant.astimezone(zone)
    offset = local.strftime("%z")
    return {
        "label": place.label,
        "country": place.country,
        "timezone": place.timezone,
        "local_date": local.date().isoformat(),
        "local_time": local.strftime("%H:%M:%S"),
        "weekday": _WEEKDAYS[local.weekday()],
        "utc_offset": f"UTC{offset[:3]}:{offset[3:5]}",
        "day_delta": (local.date() - reference_date).days,
    }


class TimeService:
    def __init__(self, geography: Geography, client: httpx.AsyncClient, *, clock: Callable[[], datetime] = _utc_now, timeout: float = 2.0):
        self._geography = geography
        self._client = client
        self._clock = clock
        self._timeout = timeout
        self._provider_slots = asyncio.Semaphore(2)

    async def _provider_time(self, key: str) -> datetime:
        # The URL is fixed. httpx params percent-encodes the validated IANA zone.
        async with asyncio.timeout(self._timeout), self._provider_slots:
            async with self._client.stream("GET", TIMEAPI_URL, params={"timeZone": key}, follow_redirects=False) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 4096:
                        raise ValueError("TimeAPI response too large")
                    body.extend(chunk)
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("timeZone") != key:
            raise ValueError("Unexpected TimeAPI timezone")
        value = data.get("dateTime")
        zone = parse_zone(key)
        if not zone or not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?", value, re.ASCII):
            raise ValueError("Unexpected TimeAPI dateTime")
        local = datetime.fromisoformat(value)
        candidates = {local.replace(tzinfo=zone[1], fold=fold).astimezone(timezone.utc) for fold in (0, 1)}
        valid = {utc for utc in candidates if utc.astimezone(zone[1]).replace(tzinfo=None) == local}
        if len(valid) != 1:
            # The endpoint returns a naive local time: the DST fold cannot be reliably decoded.
            raise ValueError("TimeAPI local time is ambiguous or nonexistent")
        instant = valid.pop()
        if abs((instant - self._clock()).total_seconds()) > 60:
            raise ValueError("TimeAPI response is stale or server clock is out of sync")
        return instant

    async def _snapshot(self, turn: TimeTurn, provider: str, key: str) -> datetime:
        if turn.timestamp is None:
            if provider == "timeapi" and "/" in key and parse_zone(key):
                try:
                    turn.timestamp = await self._provider_time(key)
                    turn.source = "timeapi"
                except (httpx.HTTPError, TimeoutError, ValueError, OverflowError):
                    turn.source = "system_fallback"
            if turn.timestamp is None:
                turn.timestamp = self._clock().astimezone(timezone.utc)
        return turn.timestamp

    def country_places(self, text: str) -> tuple[Place, ...]:
        code = self._geography.country_code(text)
        return self._geography.country(text, code, True, False).places if code else ()

    async def _resolve(self, text: str, all_zones: bool, territories: bool) -> Resolution:
        try:
            async with asyncio.timeout(4):
                return await self._geography.resolve(text, all_zones, territories)
        except WeatherInputError:
            return Resolution(issue="not_found")
        except (WeatherError, TimeoutError):
            return Resolution(issue="geocoding_unavailable")

    async def get_current_time(
        self, args: dict[str, Any], settings: dict[str, Any], turn: TimeTurn, *, verified: Place | None = None,
    ) -> dict[str, Any]:
        default = settings["default_timezone"]
        requested = [verified.label] if verified else args.get("places") or [default]
        all_zones = args.get("all_zones", False)
        territories = args.get("include_territories", all_zones)
        reference = None if verified else args.get("reference")
        resolutions = [Resolution(places=(verified,))] if verified else await asyncio.gather(
            *(self._resolve(text, all_zones, territories) for text in requested),
            *([self._resolve(reference, False, False)] if reference else []),
        )
        issues = []
        reference_zone = verified.timezone if verified else default
        if reference:
            ref = resolutions.pop()
            if len(ref.places) != 1:
                issues.append({"place": reference, "code": ref.issue or "ambiguous_reference", "choices": list(ref.choices)})
            else:
                reference_zone = ref.places[0].timezone
        groups = []
        row_count = 0
        for text, result in zip(requested, resolutions):
            if result.issue:
                issues.append({"place": text, "code": result.issue, "choices": list(result.choices)})
            elif turn.rows + row_count + len(result.places) > MAX_ROWS:
                issues.append({"place": text, "code": "too_many_zones", "choices": []})
            else:
                groups.append((text, result))
                row_count += len(result.places)

        primary = next((p.timezone for _, res in groups for p in res.places if "/" in p.timezone), reference_zone)
        instant = await self._snapshot(turn, settings["provider"] if groups else "system", primary) if groups else None
        if instant is None:
            return {"ok": False, "issues": issues}
        ref_zone = parse_zone(reference_zone)
        reference_date = instant.astimezone(ref_zone[1] if ref_zone else timezone.utc).date()
        turn.rows += row_count
        return {
            "ok": True,
            "timestamp_utc": instant.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "source": turn.source,
            "reference_timezone": reference_zone,
            "reference_date": reference_date.isoformat(),
            "groups": [
                {"place": text, "representative": result.representative,
                 "times": [_render_row(p, instant, reference_date) for p in result.places]}
                for text, result in groups
            ],
            "issues": issues,
        }

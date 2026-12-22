"""Bounded location resolution using IANA, CLDR and Open-Meteo/GeoNames."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from datetime import timedelta, timezone, tzinfo
from importlib.resources import files
from zoneinfo import available_timezones

from babel import Locale

from app.core.timezone import validate_iana_timezone
from app.features.location_format import format_location_label
from app.features.weather.schemas import LocationSearchResult

_OFFSET = re.compile(r"UTC([+-])(\d{1,2})(?::([0-5]\d))?", re.ASCII | re.I)

# Unqualified names explicitly documented by the product. A qualifier (e.g.
# Perth, Scotland) bypasses this table and is checked by the geocoder.
_CITIES = {
    "london": ("London", "Europe/London", "GB"),
    "luan don": ("London", "Europe/London", "GB"),
    "new york": ("New York", "America/New_York", "US"),
    "nyc": ("New York", "America/New_York", "US"),
    "sydney": ("Sydney", "Australia/Sydney", "AU"),
    "perth": ("Perth", "Australia/Perth", "AU"),
    "tokyo": ("Tokyo", "Asia/Tokyo", "JP"),
    "ho chi minh": ("TP. Hồ Chí Minh", "Asia/Ho_Chi_Minh", "VN"),
    "ho chi minh city": ("TP. Hồ Chí Minh", "Asia/Ho_Chi_Minh", "VN"),
    "tp ho chi minh": ("TP. Hồ Chí Minh", "Asia/Ho_Chi_Minh", "VN"),
    "tp hcm": ("TP. Hồ Chí Minh", "Asia/Ho_Chi_Minh", "VN"),
    "tphcm": ("TP. Hồ Chí Minh", "Asia/Ho_Chi_Minh", "VN"),
    "sai gon": ("TP. Hồ Chí Minh", "Asia/Ho_Chi_Minh", "VN"),
    "ha noi": ("Hà Nội", "Asia/Ho_Chi_Minh", "VN"),
    "hanoi": ("Hà Nội", "Asia/Ho_Chi_Minh", "VN"),
    "da nang": ("Đà Nẵng", "Asia/Ho_Chi_Minh", "VN"),
    "bac kinh": ("Bắc Kinh", "Asia/Shanghai", "CN"),
    "thuong hai": ("Thượng Hải", "Asia/Shanghai", "CN"),
    "moscow": ("Moscow", "Europe/Moscow", "RU"),
    "mat xcova": ("Moscow", "Europe/Moscow", "RU"),
    "mat xco va": ("Moscow", "Europe/Moscow", "RU"),
    "dai bac": ("Đài Bắc", "Asia/Taipei", "TW"),
}
_COUNTRY_ALIASES = {
    "hoa ky": "US", "my": "US", "usa": "US", "u s a": "US", "u s": "US",
    "nuoc my": "US", "united states of america": "US",
    "uc": "AU", "nuoc uc": "AU", "nga": "RU", "russian federation": "RU",
    "nhat": "JP", "uk": "GB", "anh": "GB", "nuoc anh": "GB",
    "viet nam": "VN", "vietnam": "VN", "south korea": "KR", "han quoc": "KR",
}
# Documented geographical groupings (not guesses based on an abbreviation).
_REGIONS = {
    "england": ("England", ("Europe/London",), "GB"),
    "scotland": ("Scotland", ("Europe/London",), "GB"),
    "california": ("California", ("America/Los_Angeles",), "US"),
    "hawaii": ("Hawaii", ("Pacific/Honolulu",), "US"),
    "alaska": ("Alaska", ("America/Anchorage", "America/Adak"), "US"),
    "western australia": ("Western Australia", ("Australia/Perth", "Australia/Eucla"), "AU"),
    "tay uc": ("Tây Úc", ("Australia/Perth", "Australia/Eucla"), "AU"),
}
_REPRESENTATIVE = {
    "US": ("America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
           "America/Anchorage", "Pacific/Honolulu"),
    "CA": ("America/St_Johns", "America/Halifax", "America/Toronto", "America/Winnipeg",
           "America/Edmonton", "America/Vancouver"),
    "AU": ("Australia/Sydney", "Australia/Brisbane", "Australia/Adelaide", "Australia/Darwin",
           "Australia/Perth", "Australia/Eucla", "Australia/Lord_Howe"),
    "RU": ("Europe/Kaliningrad", "Europe/Moscow", "Europe/Samara", "Asia/Yekaterinburg",
           "Asia/Novosibirsk", "Asia/Krasnoyarsk", "Asia/Irkutsk", "Asia/Yakutsk",
           "Asia/Vladivostok", "Asia/Magadan", "Asia/Kamchatka"),
    "BR": ("America/Noronha", "America/Sao_Paulo", "America/Manaus", "America/Rio_Branco"),
    "MX": ("America/Cancun", "America/Mexico_City", "America/Matamoros", "America/Hermosillo",
           "America/Ciudad_Juarez", "America/Tijuana"),
    "AR": ("America/Argentina/Buenos_Aires",),
    "KZ": ("Asia/Almaty", "Asia/Aqtobe"),
}
# Inhabited or IANA-listed overseas territories with their own ISO codes.
# Their time zones come from IANA, not inferred from the administering country.
_OVERSEAS = {
    "AU": ("CC", "CX", "NF"), "CN": ("HK", "MO"), "DK": ("FO", "GL"),
    "FI": ("AX",), "FR": ("BL", "GF", "GP", "MF", "MQ", "NC", "PF", "PM", "RE", "TF", "WF", "YT"),
    "GB": ("AI", "BM", "FK", "GG", "GI", "GS", "IM", "IO", "JE", "KY", "MS", "PN", "SH", "TC", "VG"),
    "NL": ("AW", "BQ", "CW", "SX"), "NO": ("SJ",), "NZ": ("CK", "NU", "TK"),
    "US": ("AS", "GU", "MP", "PR", "UM", "VI"),
}
_TIME_ABBREVIATIONS = frozenset((
    "gmt bst wet west cet cest eet eest msk cst cdt est edt mst mdt pst pdt "
    "akst akdt hst ast adt nst ndt ist jst kst hkt sgt ict wib wita wit aest "
    "aedt acst acdt awst nzst nzdt chst chadt"
).split())


def normalize_place(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold().replace("đ", "d"))
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in text if not unicodedata.combining(c))))


def parse_zone(text: str) -> tuple[str, tzinfo] | None:
    text = text.strip()
    if text.upper() == "UTC":
        return "UTC", timezone.utc
    if match := _OFFSET.fullmatch(text):
        sign, hours, minutes = match.groups()
        hh, mm = int(hours), int(minutes or 0)
        if hh <= 23:
            name = f"UTC{sign}{hh:02d}:{mm:02d}"
            return name, timezone(timedelta(minutes=(hh * 60 + mm) * (-1 if sign == "-" else 1)), name)
    # ZoneInfo also accepts legacy, ambiguous keys such as EST or CST6CDT.
    if (not text.startswith(("posix/", "right/"))
            and re.fullmatch(r"[A-Za-z][\w+\-]*(?:/[A-Za-z0-9_+\-]+)+", text, re.ASCII)):
        return validate_iana_timezone(text)
    return None


def zone_city(key: str) -> str:
    return key.rsplit("/", 1)[-1].replace("_", " ")


@dataclass(frozen=True)
class Place:
    label: str
    timezone: str
    country: str = ""


@dataclass(frozen=True)
class Resolution:
    places: tuple[Place, ...] = ()
    representative: bool = False
    issue: str = ""
    choices: tuple[str, ...] = ()


class Geography:
    def __init__(
        self,
        search_location: Callable[[str], Awaitable[LocationSearchResult]] | None = None,
        search_localized: Callable[[str], Awaitable[LocationSearchResult]] | None = None,
    ):
        self._search = search_location
        self._search_localized = search_localized
        table = files("tzdata.zoneinfo").joinpath("zone.tab").read_text(encoding="utf-8")
        countries = defaultdict(list)
        for line in table.splitlines():
            if line and not line.startswith("#"):
                code, _, zone, *_ = line.split("\t")
                countries[code].append(zone)
        self.countries = dict(countries)
        self.country_names: dict[str, str] = dict(Locale.parse("en").territories)
        self._names = {
            normalize_place(label): code
            for lang in ("en", "vi")
            for code, label in Locale.parse(lang).territories.items()
            if len(code) == 2 and code.isalpha()
        } | _COUNTRY_ALIASES

    def country_code(self, text: str) -> str | None:
        return self._names.get(normalize_place(text)) or (text if re.fullmatch(r"[A-Z]{2}", text) and text in self.country_names else None)


    def country(self, text: str, code: str, all_zones: bool, territories: bool) -> Resolution:
        codes = (code,) + (_OVERSEAS.get(code, ()) if territories else ())
        by_zone = {zone: cc for cc in reversed(codes) for zone in self.countries.get(cc, ())}
        if not by_zone:
            return Resolution(issue="not_found")
        keys = tuple(by_zone)
        if not all_zones:
            primary = tuple(self.countries.get(code, ()))
            keys = tuple(z for z in _REPRESENTATIVE.get(code, primary[:6]) if z in by_zone) + tuple(z for z in keys if by_zone[z] != code)
        return Resolution(
            tuple(Place(text if len(by_zone) == 1 else zone_city(z), z, by_zone[z]) for z in keys),
            representative=set(keys) != set(by_zone),
        )

    async def resolve(self, text: str, all_zones: bool, territories: bool) -> Resolution:
        if zone := parse_zone(text):
            return Resolution((Place(text if "/" in zone[0] else zone[0], zone[0]),))
        if "/" in text or re.match(r"^UTC[+-]", text, re.I):
            return Resolution(issue="invalid_timezone")
        name = normalize_place(text)
        if code := self.country_code(text):
            return self.country(text, code, all_zones, territories)
        if name in _TIME_ABBREVIATIONS:
            return Resolution(issue="ambiguous_timezone")
        if name in _CITIES:
            return Resolution((Place(*_CITIES[name]),))
        if name in _REGIONS:
            label, zones, code = _REGIONS[name]
            return Resolution(tuple(Place(label if len(zones) == 1 else zone_city(z), z, code) for z in zones))
        if name in {"america", "the americas", "chau my", "europe", "chau au", "asia", "chau a", "africa", "chau phi"}:
            return Resolution(issue="region_needs_city")
        if self._search is None:
            return Resolution(issue="not_found")
        city, *qualifiers = [part.strip() for part in text.split(",")]
        if not city or any(not part for part in qualifiers):
            return Resolution(issue="not_found")
        result = await self._search(city)
        if self._search_localized and not city.isascii() and not any(
            normalize_place(city) == normalize_place(candidate.name) for candidate in result.candidates
        ):
            result = await self._search_localized(city)
        matched = []
        for candidate in result.candidates:
            if normalize_place(city) != normalize_place(candidate.name):
                continue  # Never turn a fuzzy match into a precise clock reading.
            if any(
                normalize_place(q) not in {normalize_place(candidate.admin or ""), normalize_place(candidate.country or "")}
                and (self.country_code(q) or q.upper()) != candidate.country_code
                for q in qualifiers
            ):
                continue
            label = format_location_label(candidate.name, candidate.admin, candidate.country)
            matched.append((label, candidate))
        if len(matched) > 1:
            return Resolution(issue="ambiguous_location", choices=tuple(dict.fromkeys(label[:120] for label, _ in matched))[:5])
        if not matched:
            return Resolution(issue="not_found")
        label, candidate = matched[0]
        if not candidate.timezone or not parse_zone(candidate.timezone):
            return Resolution(issue="invalid_timezone")
        if (candidate.feature_code or "").startswith(("ADM", "PCL", "RGN")):
            return Resolution(issue="region_needs_city")
        return Resolution((Place(label[:120], candidate.timezone, candidate.country_code or ""),))


def available_zone_choices() -> list[str]:
    return ["UTC", *sorted(z for z in available_timezones() if "/" in z and not z.startswith(("posix/", "right/")))]

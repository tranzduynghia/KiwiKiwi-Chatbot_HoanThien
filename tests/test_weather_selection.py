from __future__ import annotations

from app.features.weather.schemas import GeocodingCandidate
from app.features.weather.selection import (
    MAX_AUTOCOMPLETE_CHOICES,
    normalize_autocomplete_query,
    rank_weather_candidates,
    weather_choice_labels,
)


def candidate(
    name: str,
    admin: str,
    country: str,
    latitude: float,
    longitude: float,
    *,
    country_code: str = "US",
    feature_code: str | None = "PPL",
    population: int | None = 10_000,
    timezone: str = "America/Chicago",
) -> GeocodingCandidate:
    return GeocodingCandidate(
        name, admin, country, latitude, longitude, timezone,
        country_code=country_code, feature_code=feature_code, population=population,
    )


def test_exact_then_evidence_based_geographic_dedup_preserves_real_same_name_towns():
    illinois = candidate("Springfield", "Illinois", "United States", 39.7817, -89.6501)
    illinois_duplicate = candidate(
        "SPRINGFIELD", "Illinois", "United States", 39.7818, -89.6502,
        feature_code="PPLA", population=110_000,
    )
    missouri = candidate("Springfield", "Missouri", "United States", 37.2090, -93.2923)
    massachusetts = candidate("Springfield", "Massachusetts", "United States", 42.1015, -72.5898)

    results = rank_weather_candidates(
        "Springfield",
        (illinois, illinois, illinois_duplicate, missouri, massachusetts),
    )

    assert len(results) == 3
    assert {item.admin for item in results} == {"Illinois", "Missouri", "Massachusetts"}
    assert next(item for item in results if item.admin == "Illinois").population == 110_000


def test_ranking_uses_query_match_admin_country_population_and_downranks_ancillary_features():
    airport = candidate(
        "Central", "North District", "Exampleland", 30.0100, 40.0100,
        country_code="EX", feature_code="AIRP", population=9_000_000, timezone="Etc/GMT-2",
    )
    populated = candidate(
        "Central", "North District", "Exampleland", 30.0200, 40.0200,
        country_code="EX", feature_code="PPL", population=15_000, timezone="Etc/GMT-2",
    )
    south = candidate(
        "Central", "South District", "Exampleland", 31.0, 41.0,
        country_code="EX", feature_code="PPL", population=800_000, timezone="Etc/GMT-2",
    )
    ranked = rank_weather_candidates("Central", (airport, populated, south))
    assert ranked[0] is south
    assert ranked[1] is populated
    assert ranked[2] is airport

    qualifier = rank_weather_candidates("Central North District", (south, populated))
    assert qualifier[0] is populated


def test_low_relevance_and_invalid_provider_candidates_are_filtered_before_choices():
    relevant = candidate("North Bay", "Coast", "Canada", 48.0, -123.0,
                         country_code="CA", timezone="America/Vancouver")
    unrelated = candidate("South City", "Inland", "Canada", 46.0, -120.0,
                          country_code="CA", timezone="America/Vancouver")
    invalid_coords = candidate("North Bay", "Coast", "Canada", 999, -123,
                               country_code="CA", timezone="America/Vancouver")
    invalid_timezone = candidate("North Bay", "Coast", "Canada", 48, -123,
                                 country_code="CA", timezone="Unknown/Zone")

    assert rank_weather_candidates("North Bay", (unrelated, invalid_coords, invalid_timezone, relevant)) == (relevant,)


def test_labels_include_admin_and_country_and_are_unique_bounded_disambiguators():
    candidates = (
        candidate("Springfield", "Illinois", "United States", 39.78, -89.64),
        candidate("Springfield", "Missouri", "United States", 37.21, -93.29),
    )
    labels = weather_choice_labels(candidates)
    assert labels == (
        "Springfield, Illinois, United States",
        "Springfield, Missouri, United States",
    )
    assert len(labels) == 2 <= MAX_AUTOCOMPLETE_CHOICES
    assert all(len(label) <= 100 for label in labels)

    identical_labels = (
        candidate("Same Name", "Same Region", "Same Country", 1, 2, country_code="EX", timezone="Etc/GMT-2"),
        candidate("Same Name", "Same Region", "Same Country", 2, 3, country_code="EX", timezone="Etc/GMT-2"),
    )
    disambiguated = weather_choice_labels(identical_labels)
    assert disambiguated[0] != disambiguated[1]
    assert all(len(label) <= 100 for label in disambiguated)

    duplicate_admin = candidate(
        "Ho Chi Minh City", "Ho Chi Minh City (HCMC)", "Vietnam", 10.82, 106.63,
        country_code="VN", timezone="Asia/Ho_Chi_Minh",
    )
    assert weather_choice_labels((duplicate_admin,)) == ("Ho Chi Minh City, Vietnam",)


def test_autocomplete_accepts_one_letter_from_cjk_scripts_but_not_one_latin_character():
    for query in ("東", "あ", "ア", "한"):
        assert normalize_autocomplete_query(query) == query

    assert normalize_autocomplete_query("A") is None
    assert normalize_autocomplete_query("NY") == "NY"
    assert normalize_autocomplete_query("   ") is None
    assert normalize_autocomplete_query("!?-") is None

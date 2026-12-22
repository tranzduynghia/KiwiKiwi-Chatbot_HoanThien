from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from app.features.weather import (
    GeocodingCandidate,
    TemperatureUnit,
    WeatherHTTPError,
    WeatherInputError,
    WeatherLocationError,
    WeatherPayloadError,
    WeatherResponseTooLarge,
    WeatherService,
    WeatherTimeoutError,
    default_timezone_for_location,
)
from app.features.weather.cache import BoundedTTLCache
from app.features.weather.service import (
    AIR_QUALITY_MAX_HOURLY_ROWS,
    AIR_QUALITY_URL,
    FORECAST_URL,
    GEOCODING_URL,
    HOURLY_WEATHER_API_FIELDS,
    MAX_GEOCODING_ADMIN_LENGTH,
    MAX_GEOCODING_COUNTRY_CODE_LENGTH,
    MAX_GEOCODING_COUNTRY_LENGTH,
    MAX_GEOCODING_NAME_LENGTH,
    MAX_GEOCODING_TIMEZONE_LENGTH,
)


def _json_response(payload: object, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


class _ChunkedBody(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


def _hcmc_geocoding_payload() -> dict[str, object]:
    return {
        "results": [
            {
                "name": "Ho Chi Minh City",
                "admin1": "Ho Chi Minh",
                "country": "Vietnam",
                "country_code": "VN",
                "latitude": 10.82,
                "longitude": 106.63,
                "timezone": "Asia/Ho_Chi_Minh",
            }
        ]
    }


async def _register_hcmc(service: WeatherService):
    result = await service.search_location("Ho Chi Minh City")
    assert result.candidates
    return await service.register_location(result.candidates[0])


@pytest.mark.asyncio
async def test_city_and_postcode_use_same_fixed_geocoder_and_preserve_ambiguity():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.params["name"] == "Springfield":
            return _json_response(
                {
                    "results": [
                        {"name": "Springfield", "admin1": "Illinois", "country": "United States", "latitude": 39.78, "longitude": -89.64, "timezone": "America/Chicago"},
                        {"name": "Springfield", "admin1": "Missouri", "country": "United States", "latitude": 37.21, "longitude": -93.29, "timezone": "America/Chicago"},
                    ]
                }
            )
        return _json_response(
            {
                "results": [
                    {"name": "10001", "admin1": "New York", "country": "United States", "latitude": 40.75, "longitude": -73.99, "timezone": "America/New_York"}
                ]
            }
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        city = await service.search_location("  Springfield  ")
        postcode = await service.search_location("10001")

    assert len(city.candidates) == 2
    assert [candidate.admin for candidate in city.candidates] == ["Illinois", "Missouri"]
    assert city.candidates[0].country == "United States"
    assert city.candidates[0].latitude == 39.78
    assert city.candidates[0].longitude == -89.64
    assert city.candidates[0].timezone == "America/Chicago"
    assert postcode.candidates[0].name == "10001"
    assert [request.url.path for request in requests] == ["/v1/search", "/v1/search"]
    assert all(str(request.url) .startswith(GEOCODING_URL) for request in requests)
    assert requests[1].url.params["name"] == "10001"
    assert "country" not in requests[1].url.params
    assert requests[0].url.params["count"] == "25"


@pytest.mark.asyncio
async def test_geocoder_provider_id_feature_and_population_are_validated_and_retained():
    def handler(_: httpx.Request) -> httpx.Response:
        return _json_response({"results": [{
            "id": 12345,
            "name": "Example City",
            "latitude": 12.5,
            "longitude": 45.5,
            "timezone": "Etc/GMT-3",
            "country_code": "EX",
            "country": "Exampleland",
            "admin1": "Example Region",
            "feature_code": "PPLA",
            "population": 24680,
        }]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        result = await service.search_location("Example City")
        candidate = result.candidates[0]
        location = await service.register_location(candidate)

    assert candidate.provider_id == 12345
    assert candidate.feature_code == "PPLA"
    assert candidate.population == 24680
    assert (await service.resolve_location_id(location.location_id)) is location


@pytest.mark.asyncio
async def test_empty_geocoding_result_is_preserved_and_cached():
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _json_response({"results": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        first = await service.search_location("Nowhere")
        second = await service.search_location("nowhere")

    assert first.candidates == ()
    assert second.candidates == ()
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,max_length",
    [
        ("name", MAX_GEOCODING_NAME_LENGTH),
        ("admin1", MAX_GEOCODING_ADMIN_LENGTH),
        ("country", MAX_GEOCODING_COUNTRY_LENGTH),
        ("country_code", MAX_GEOCODING_COUNTRY_CODE_LENGTH),
        ("timezone", MAX_GEOCODING_TIMEZONE_LENGTH),
    ],
)
async def test_geocoding_skips_oversized_string_fields_without_retaining_results(field, max_length):
    calls = 0
    oversized_candidate = {
        "name": "Hanoi",
        "admin1": "Hanoi",
        "country": "Vietnam",
        "country_code": "VN",
        "latitude": 21.03,
        "longitude": 105.85,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    oversized_candidate[field] = "x" * (max_length + 1)

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _json_response({"results": [oversized_candidate]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        first = await service.search_location("Hanoi")
        second = await service.search_location("Hanoi")

        assert first.candidates == ()
        assert second.candidates == ()
        assert calls == 2  # Oversized-only responses are not retained in the cache.
        assert await service._geocoding_cache.size() == 0
        assert service._verified_candidates == {}
        assert service._locations == {}


@pytest.mark.asyncio
async def test_geocoding_normalizes_whitespace_and_removes_control_characters_before_retention():
    def handler(_: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "results": [
                    {
                        "name": "  Ho\tChi Minh\nCity\x00 ",
                        "admin1": "  Đông\tNam\nBộ\u202e ",
                        "country": "  Việt\x00 Nam   ",
                        "country_code": "  VN  ",
                        "latitude": 10.82,
                        "longitude": 106.63,
                        "timezone": "  Asia/Ho_Chi_Minh  ",
                        "admin2": "z" * 100_000,
                        "feature_code": "z" * 100_000,
                    }
                ]
            }
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        result = await service.search_location("Ho Chi Minh City")
        assert len(result.candidates) == 1
        candidate = result.candidates[0]
        assert candidate.name == "Ho Chi Minh City"
        assert candidate.admin == "Đông Nam Bộ"
        assert candidate.country == "Việt Nam"
        assert candidate.country_code == "VN"
        assert candidate.timezone == "Asia/Ho_Chi_Minh"
        location = await service.register_location(candidate)
        assert location.name == "Ho Chi Minh City"
        assert location.admin == "Đông Nam Bộ"
        assert location.country == "Việt Nam"
        assert location.timezone == "Asia/Ho_Chi_Minh"
        assert all(
            len(value) <= cap
            for value, cap in (
                (candidate.name, MAX_GEOCODING_NAME_LENGTH),
                (candidate.admin, MAX_GEOCODING_ADMIN_LENGTH),
                (candidate.country, MAX_GEOCODING_COUNTRY_LENGTH),
                (candidate.country_code, MAX_GEOCODING_COUNTRY_CODE_LENGTH),
                (candidate.timezone, MAX_GEOCODING_TIMEZONE_LENGTH),
            )
            if value is not None
        )


@pytest.mark.asyncio
async def test_search_rejects_control_url_and_overlong_input_before_network():
    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("invalid query must not make a request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        for query in ("https://example.test", "Hanoi?x=1", "Ha\nNoi", "x" * 101):
            with pytest.raises(WeatherInputError):
                await service.search_location(query)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,expected_error",
    [
        (httpx.Response(503, json={"error": True}), WeatherHTTPError),
        (httpx.Response(200, content=b"not-json"), WeatherPayloadError),
        (httpx.Response(200, json=[]), WeatherPayloadError),
        (httpx.Response(200, json={"results": "bad-shape"}), WeatherPayloadError),
    ],
)
async def test_provider_http_and_malformed_response_errors_are_typed(response, expected_error):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        service = WeatherService(client)
        with pytest.raises(expected_error):
            await service.search_location("Hanoi")


@pytest.mark.asyncio
async def test_streamed_body_cap_and_timeout_are_typed():
    def large_stream(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_ChunkedBody([b'{"results":[', b" " * 80, b"]}"]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(large_stream)) as client:
        service = WeatherService(client, max_response_body_bytes=16)
        with pytest.raises(WeatherResponseTooLarge):
            await service.search_location("Hanoi")

    async def timeout_handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fake timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        service = WeatherService(client)
        with pytest.raises(WeatherTimeoutError):
            await service.search_location("Hanoi")


@pytest.mark.asyncio
async def test_location_ids_are_opaque_verified_bounded_and_expiring():
    clock = [10.0]

    def handler(_: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "results": [
                    {"name": "Hanoi", "country": "Vietnam", "country_code": "VN", "latitude": 21.03, "longitude": 105.85, "timezone": "Asia/Ho_Chi_Minh"},
                    {"name": "Da Nang", "country": "Vietnam", "country_code": "VN", "latitude": 16.05, "longitude": 108.2, "timezone": "Asia/Ho_Chi_Minh"},
                ]
            }
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(
            client,
            monotonic_fn=lambda: clock[0],
            location_ttl_seconds=5,
            location_registry_max_entries=1,
        )
        candidates = (await service.search_location("Vietnam cities")).candidates
        first = await service.register_location(candidates[0])
        assert len(first.location_id) > 20
        assert (await service.resolve_location_id(first.location_id)) is first
        with pytest.raises(WeatherLocationError):
            await service.current(_clone_location(first), unit="C")  # forged object, even with copied ID

        second = await service.register_location(candidates[1])
        with pytest.raises(WeatherLocationError):
            await service.resolve_location_id(first.location_id)
        clock[0] += 6
        with pytest.raises(WeatherLocationError):
            await service.resolve_location_id(second.location_id)
        with pytest.raises(WeatherLocationError):
            await service.register_location(GeocodingCandidate("Hanoi", None, "Vietnam", 21.03, 105.85, "Asia/Ho_Chi_Minh"))


def _clone_location(location):
    """Construct a structurally valid but unregistered DTO to exercise the verification seam."""
    from app.features.weather.schemas import WeatherLocation

    return WeatherLocation(
        location_id=location.location_id,
        name=location.name,
        admin=location.admin,
        country=location.country,
        latitude=location.latitude,
        longitude=location.longitude,
        timezone=location.timezone,
    )


@pytest.mark.asyncio
async def test_weather_current_forecast_and_air_quality_parse_fields_missing_values_and_local_time():
    seen: list[httpx.Request] = []
    fixed_now = datetime(2026, 12, 19, 12, 48, tzinfo=timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/search":
            return _json_response(_hcmc_geocoding_payload())
        if request.url.path == FORECAST_URL.removeprefix("https://api.open-meteo.com"):
            if request.url.params.get("current"):
                return _json_response(
                    {
                        "timezone": "Asia/Ho_Chi_Minh",
                        "current": {
                            "time": "2026-12-19T19:45",
                            "temperature_2m": 31.2,
                            "apparent_temperature": 36.1,
                            "relative_humidity_2m": 70,
                            "wind_speed_10m": 8.5,
                            "weather_code": 61,
                            "uv_index": None,
                            "precipitation": 0.0,
                            "pressure_msl": 1008.4,
                        },
                        "daily": {"sunrise": ["2026-12-19T06:05"], "sunset": ["2026-12-19T17:40"]},
                    }
                )
            return _json_response(
                {
                    "timezone": "Asia/Ho_Chi_Minh",
                    "daily": {
                        "time": [f"2026-12-{day:02d}" for day in range(19, 29)],
                        "weather_code": [3, 61, None],
                        "temperature_2m_min": [22.0, None],
                        "temperature_2m_max": [30.0, 29.0],
                        "precipitation_sum": [0, 12.4],
                        "precipitation_probability_max": [10, 65],
                        "uv_index_max": [7.2],
                        "sunrise": ["2026-12-19T06:05"],
                        "sunset": ["2026-12-19T17:40"],
                    },
                }
            )
        if request.url.path == AIR_QUALITY_URL.removeprefix("https://air-quality-api.open-meteo.com"):
            return _json_response(
                {
                    "timezone": "Asia/Ho_Chi_Minh",
                    "hourly": {
                        "time": ["2026-12-19T18:00", "2026-12-19T19:00", "2026-12-19T20:00"],
                        "us_aqi": [15, 27, 90],
                        "pm2_5": [4.0, 8.5, 40.0],
                        "pm10": [7.0, None, 60.0],
                        "ozone": [10.0, 13.0, 20.0],
                    },
                }
            )
        raise AssertionError(f"unexpected endpoint: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client, now_fn=lambda: fixed_now)
        location = await _register_hcmc(service)
        current = await service.current(location, unit="C")
        forecast = await service.forecast(location, days=7, unit=TemperatureUnit.CELSIUS)
        air = await service.air_quality(location)

    assert current.time is not None and current.time.isoformat() == "2026-12-19T19:45:00+07:00"
    assert current.temperature == 31.2
    assert current.apparent_temperature == 36.1
    assert current.humidity == 70
    assert current.wind_speed == 8.5
    assert current.weather_description == "Mưa nhẹ"
    assert current.weather_emoji == "🌦️"
    assert current.uv_index is None
    assert current.precipitation == 0.0
    assert current.pressure == 1008.4
    assert current.sunrise is not None and current.sunrise.utcoffset().total_seconds() == 7 * 3600
    assert len(forecast.days) == 7
    assert forecast.days[0].weather_description == "Nhiều mây"
    assert forecast.days[0].precipitation_probability_max == 10
    assert forecast.days[1].temperature_min is None
    assert forecast.days[1].temperature_max == 29.0
    assert forecast.days[2].weather_code is None
    assert air.us_aqi == 27
    assert air.pm2_5 == 8.5
    assert air.pm10 is None
    assert air.ozone == 13.0
    assert air.time is not None and air.time.isoformat() == "2026-12-19T19:00:00+07:00"
    weather_requests = [request for request in seen if request.url.path != "/v1/search"]
    assert all(request.url.params["timezone"] == "auto" for request in weather_requests)
    assert all(request.url.path in {"/v1/forecast", "/v1/air-quality"} for request in weather_requests)


@pytest.mark.asyncio
async def test_current_and_forecast_request_bounded_real_hourly_rows_and_parse_units_by_index():
    requests: list[httpx.Request] = []
    fields = tuple(HOURLY_WEATHER_API_FIELDS)
    hourly_units = {
        "temperature_2m": "°C",
        "apparent_temperature": "°C",
        "relative_humidity_2m": "%",
        "precipitation_probability": "%",
        "precipitation": "mm",
        "weather_code": "wmo code",
        "wind_speed_10m": "km/h",
        "wind_gusts_10m": "km/h",
        "uv_index": "index",
    }

    def make_hourly(start_day: int, count: int):
        return {
            "time": [f"2026-12-{start_day + index // 24:02d}T{index % 24:02d}:00" for index in range(count)],
            "temperature_2m": [20 + index for index in range(count)],
            "apparent_temperature": [21 + index for index in range(count)],
            "relative_humidity_2m": [50 + index for index in range(count)],
            "precipitation_probability": [10 + index for index in range(count)],
            "precipitation": [0.0 if index != 1 else None for index in range(count)],
            "weather_code": [0 if index != 2 else None for index in range(count)],
            "wind_speed_10m": [5 + index for index in range(count)],
            "wind_gusts_10m": [8 + index for index in range(count)],
            "uv_index": [2 + index for index in range(count)],
        }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/search":
            return _json_response(_hcmc_geocoding_payload())
        is_current = request.url.params.get("current") is not None
        payload: dict[str, object] = {
            "timezone": "Asia/Ho_Chi_Minh",
            "hourly": make_hourly(19, 24 if is_current else 48),
            "hourly_units": hourly_units,
        }
        if is_current:
            payload["current"] = {"time": "2026-12-19T18:00", "temperature_2m": 32}
            payload["daily"] = {"time": ["2026-12-19"], "sunrise": ["2026-12-19T06:00"], "sunset": ["2026-12-19T17:00"]}
        else:
            payload["daily"] = {
                "time": ["2026-12-19", "2026-12-20"],
                "temperature_2m_min": [20, 21],
                "temperature_2m_max": [30, 31],
            }
        return _json_response(payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client, now_fn=lambda: datetime(2026, 12, 19, 12, tzinfo=timezone.utc))
        location = await _register_hcmc(service)
        current = await service.current(location)
        forecast = await service.forecast(location, days=2)

    current_request, forecast_request = [request for request in requests if request.url.path == "/v1/forecast"]
    assert current_request.url.params["hourly"] == ",".join(fields)
    assert current_request.url.params["forecast_days"] == "1"
    assert forecast_request.url.params["hourly"] == ",".join(fields)
    assert forecast_request.url.params["forecast_days"] == "2"
    assert len(current.hourly) == 24
    assert len(forecast.hourly) == 48
    assert current.hourly[1].index == 1 and current.hourly[1].time.isoformat() == "2026-12-19T01:00:00+07:00"
    assert current.hourly[1].precipitation is None and current.hourly[1].null_fields == ("precipitation",)
    assert current.hourly[2].weather_code is None and current.hourly[2].null_fields == ("weather_code",)
    assert forecast.hourly[24].time.isoformat() == "2026-12-20T00:00:00+07:00"
    assert dict(forecast.hourly_units)["temperature_2m"] == "°C"
    assert forecast.hourly_units_verified is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "day,expected_count,expected_duplicate",
    [
        ("2026-10-25", 25, "2026-10-25T02:00"),
        ("2026-03-29", 23, None),
    ],
)
async def test_hourly_rows_preserve_real_dst_fall_back_and_spring_forward_day_lengths(
    day, expected_count, expected_duplicate,
):
    if expected_count == 25:
        wall_hours = ["00", "01", "02", "02", *[f"{hour:02d}" for hour in range(3, 24)]]
    else:
        wall_hours = ["00", "01", *[f"{hour:02d}" for hour in range(3, 24)]]
    hourly = {
        "time": [f"{day}T{hour}:00" for hour in wall_hours],
        "temperature_2m": [10 + index for index in range(expected_count)],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return _json_response({"results": [{
                "name": "Berlin", "country": "Germany", "latitude": 52.5, "longitude": 13.4,
                "timezone": "Europe/Berlin",
            }]})
        return _json_response({
            "timezone": "Europe/Berlin",
            "current": {"time": f"{day}T00:00", "temperature_2m": 10},
            "hourly": hourly,
            "hourly_units": {"temperature_2m": "°C"},
            "daily": {"time": [day], "sunrise": [None], "sunset": [None]},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        location = (await service.search_location("Berlin")).candidates[0]
        registered = await service.register_location(location)
        current = await service.current(registered)

    assert len(current.hourly) == expected_count
    local_times = [row.time.isoformat(timespec="minutes") if row.time else None for row in current.hourly]
    if expected_duplicate is not None:
        repeated = [value for value in local_times if value.startswith(expected_duplicate)]
        assert len(repeated) == 2
        assert current.hourly[2].time.utcoffset() != current.hourly[3].time.utcoffset()
    else:
        assert all(value != "2026-03-29T02:00+01:00" for value in local_times)


@pytest.mark.asyncio
async def test_air_quality_hourly_window_has_its_own_fifty_row_cap():
    local_times = [
        f"2026-12-{20 + index // 24:02d}T{index % 24:02d}:00"
        for index in range(AIR_QUALITY_MAX_HOURLY_ROWS)
    ]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/search":
            return _json_response(_hcmc_geocoding_payload())
        return _json_response({
            "timezone": "Asia/Ho_Chi_Minh",
            "hourly": {
                "time": local_times,
                "us_aqi": list(range(AIR_QUALITY_MAX_HOURLY_ROWS)),
                "pm2_5": list(range(AIR_QUALITY_MAX_HOURLY_ROWS)),
                "pm10": list(range(AIR_QUALITY_MAX_HOURLY_ROWS)),
                "ozone": list(range(AIR_QUALITY_MAX_HOURLY_ROWS)),
            },
            "hourly_units": {"us_aqi": "US AQI", "pm2_5": "µg/m³", "pm10": "µg/m³", "ozone": "µg/m³"},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(
            client,
            now_fn=lambda: datetime(2026, 12, 21, 12, tzinfo=timezone.utc),
        )
        location = await _register_hcmc(service)
        air = await service.air_quality(location)

    request = next(request for request in requests if request.url.path == "/v1/air-quality")
    assert request.url.params["past_days"] == "1"
    assert request.url.params["forecast_days"] == "1"
    assert air.us_aqi == 43
    assert air.time is not None and air.time.isoformat() == "2026-12-21T19:00:00+07:00"


@pytest.mark.asyncio
async def test_current_missing_fields_and_unknown_timezone_fail_without_zero_substitution():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return _json_response(_hcmc_geocoding_payload())
        return _json_response({"timezone": "Asia/Ho_Chi_Minh", "current": {"time": None}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        location = await _register_hcmc(service)
        current = await service.current(location)
    assert current.temperature is None
    assert current.apparent_temperature is None
    assert current.humidity is None
    assert current.precipitation is None
    assert current.time is None

    async def invalid_tz(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return _json_response(_hcmc_geocoding_payload())
        return _json_response({"timezone": "Not/A_Real_Zone", "current": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(invalid_tz)) as client:
        service = WeatherService(client)
        location = await _register_hcmc(service)
        with pytest.raises(WeatherPayloadError):
            await service.current(location)


@pytest.mark.asyncio
async def test_actual_response_units_and_unknown_wmo_code_are_preserved_without_zero_or_unit_guessing():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return _json_response(_hcmc_geocoding_payload())
        if request.url.params.get("current"):
            return _json_response({
                "timezone": "Asia/Ho_Chi_Minh",
                "current": {
                    "time": "2026-12-21T19:00", "temperature_2m": None,
                    "apparent_temperature": 20, "relative_humidity_2m": 65,
                    "wind_speed_10m": 12, "wind_gusts_10m": 18,
                    "is_day": 0, "weather_code": 888, "uv_index": None,
                    "precipitation": 0, "pressure_msl": 1008,
                },
                "current_units": {
                    "temperature_2m": "°F", "apparent_temperature": "°F",
                    "relative_humidity_2m": "%", "wind_speed_10m": "mph",
                    "wind_gusts_10m": "mph", "precipitation": "inch", "pressure_msl": "hPa",
                },
                "daily": {"time": ["2026-12-21"], "sunrise": [None], "sunset": [None]},
                "daily_units": {"sunrise": "iso8601", "sunset": "iso8601"},
            })
        return _json_response({
            "timezone": "Asia/Ho_Chi_Minh",
            "daily": {
                "time": ["2026-12-21", "2026-12-22"],
                "weather_code": [888, None],
                "temperature_2m_min": [40, None],
                "temperature_2m_max": [60],
                "wind_speed_10m_max": [20, 30],
                "wind_gusts_10m_max": [30, 45],
            },
            "daily_units": {
                "time": "iso8601", "weather_code": "wmo code",
                "temperature_2m_min": "°F", "temperature_2m_max": "°F",
                "wind_speed_10m_max": "mph", "wind_gusts_10m_max": "mph",
            },
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        location = await _register_hcmc(service)
        current = await service.current(location)
        forecast = await service.forecast(location, days=2)

    assert current.temperature is None
    assert current.precipitation == 0
    assert current.weather_code == 888
    assert current.weather_description == "Unknown WMO code (888)"
    assert current.is_day is False
    assert dict(current.units)["wind_speed_10m"] == "mph"
    assert dict(current.units)["precipitation"] == "inch"
    assert current.units_verified is False  # The provider omitted one requested variable's unit.
    assert forecast.days[0].temperature_min == 40
    assert forecast.days[0].temperature_max == 60
    assert forecast.days[1].temperature_min is None  # Missing/null stays missing, never shifted or set to zero.
    assert forecast.days[1].temperature_max is None
    assert forecast.days[1].wind_speed_max == 30
    assert dict(forecast.units)["temperature_2m_min"] == "°F"
    assert dict(forecast.units)["wind_speed_10m_max"] == "mph"


@pytest.mark.asyncio
async def test_hcmc_hanoi_default_timezone_is_explicit_and_no_other_place_is_guessed():
    assert default_timezone_for_location("Ho Chi Minh City", "VN", "Vietnam") == "Asia/Ho_Chi_Minh"
    assert default_timezone_for_location("Hà Nội", "VN", "Vietnam") == "Asia/Ho_Chi_Minh"
    assert default_timezone_for_location("Da Nang", "VN", "Vietnam") is None
    assert default_timezone_for_location("Hanoi", "US", "United States") is None
    assert default_timezone_for_location("Hanoi") is None


@pytest.mark.asyncio
async def test_missing_country_metadata_uses_provider_timezone_or_rejects_missing_timezone():
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.params["name"]
        result = {
            "name": name,
            "latitude": 21.03,
            "longitude": 105.85,
        }
        if name == "Springfield":
            result["timezone"] = "America/Chicago"
        return _json_response({"results": [result]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        springfield = (await service.search_location("Springfield")).candidates[0]
        location = await service.register_location(springfield)
        hanoi = (await service.search_location("Hanoi")).candidates[0]
        with pytest.raises(WeatherLocationError, match="missing a usable timezone"):
            await service.register_location(hanoi)

    assert location.timezone == "America/Chicago"


@pytest.mark.asyncio
async def test_cache_ttl_and_entry_bound_and_location_ids_have_expiration():
    monotonic = [0.0]
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["name"])
        return _json_response({"results": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client, monotonic_fn=lambda: monotonic[0], cache_max_entries=1)
        await service.search_location("Paris")
        await service.search_location("Rome")
        await service.search_location("Paris")
        monotonic[0] += 24 * 60 * 60 + 1
        await service.search_location("Paris")

    assert calls == ["Paris", "Rome", "Paris", "Paris"]

    clock = [1.0]
    cache: BoundedTTLCache[str, int] = BoundedTTLCache(max_entries=2, monotonic_fn=lambda: clock[0])
    await cache.set("a", 1, ttl_seconds=5)
    await cache.set("b", 2, ttl_seconds=5)
    await cache.set("c", 3, ttl_seconds=5)
    assert await cache.size() == 2
    assert await cache.get("a") is None
    clock[0] += 6
    assert await cache.size() == 0


@pytest.mark.asyncio
async def test_current_cache_key_includes_unit_and_expires_after_ten_minutes():
    clock = [0.0]
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        if request.url.path == "/v1/search":
            return _json_response(_hcmc_geocoding_payload())
        requests += 1
        unit = request.url.params["temperature_unit"]
        return _json_response(
            {
                "timezone": "Asia/Ho_Chi_Minh",
                "current": {"time": "2026-12-19T19:00", "temperature_2m": 30 if unit == "celsius" else 86},
            }
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client, monotonic_fn=lambda: clock[0])
        location = await _register_hcmc(service)
        celsius = await service.current(location, unit="C")
        await service.current(location, unit="C")
        fahrenheit = await service.current(location, unit="F")
        clock[0] += 10 * 60 + 1
        await service.current(location, unit="C")

    assert celsius.temperature == 30
    assert fahrenheit.temperature == 86
    assert requests == 3


@pytest.mark.asyncio
async def test_request_concurrency_is_bounded_and_service_does_not_close_injected_client():
    active = 0
    peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return _json_response({"results": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client, max_concurrent_requests=2)
        await asyncio.gather(*(service.search_location(f"City {index}") for index in range(8)))
        assert client.is_closed is False

    assert 1 < peak <= 2


@pytest.mark.asyncio
async def test_provider_admission_caps_active_and_pending_requests():
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        entered.set()
        try:
            await release.wait()
            return _json_response({"ok": True})
        finally:
            active -= 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client, max_concurrent_requests=1, max_admitted_requests=3)
        requests = [
            asyncio.create_task(service._request_json(FORECAST_URL, {}))
            for _ in range(5)
        ]
        await entered.wait()
        await asyncio.sleep(0)

        assert service._admitted_requests == 3
        rejected = [task for task in requests if task.done()]
        assert len(rejected) == 2
        assert all(isinstance(task.exception(), WeatherTransportError) for task in rejected)

        release.set()
        results = await asyncio.gather(*requests, return_exceptions=True)

    assert sum(isinstance(result, dict) for result in results) == 3
    assert peak == 1
    assert service._admitted_requests == 0


@pytest.mark.asyncio
async def test_provider_admission_cleans_up_cancelled_active_and_waiting_requests():
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(_: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return _json_response({"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client, max_concurrent_requests=1, max_admitted_requests=2)
        active = asyncio.create_task(service._request_json(FORECAST_URL, {}))
        await entered.wait()
        waiting = asyncio.create_task(service._request_json(FORECAST_URL, {}))
        await asyncio.sleep(0)
        assert service._admitted_requests == 2

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert service._admitted_requests == 1

        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert service._admitted_requests == 0
        release.set()


@pytest.mark.asyncio
async def test_provider_deadline_includes_waiting_for_semaphore_slot():
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(_: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return _json_response({"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(
            client, request_timeout_seconds=1.0, max_concurrent_requests=1, max_admitted_requests=2,
        )
        active = asyncio.create_task(service._request_json(FORECAST_URL, {}, timeout_seconds=0.5))
        await entered.wait()
        started = asyncio.get_running_loop().time()
        with pytest.raises(WeatherTimeoutError):
            await service._request_json(FORECAST_URL, {}, timeout_seconds=0.02)
        assert asyncio.get_running_loop().time() - started < 0.15
        assert service._admitted_requests == 1

        release.set()
        assert await active == {"ok": True}
        assert service._admitted_requests == 0


@pytest.mark.asyncio
async def test_same_geocoding_query_is_coalesced_across_concurrent_waiters():
    active = 0
    calls = 0
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, calls
        active += 1
        calls += 1
        entered.set()
        await release.wait()
        active -= 1
        return _json_response({"results": [{
            "name": request.url.params["name"], "admin1": "Region", "country": "Example",
            "country_code": "EX", "latitude": 12.0, "longitude": 34.0, "timezone": "Etc/GMT-2",
        }]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        first = asyncio.create_task(service.search_location("Café", language="fr"))
        await entered.wait()
        second = asyncio.create_task(service.search_location("Cafe\u0301", language="fr"))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, second)

    assert calls == 1
    assert active == 0
    assert results[0] == results[1]
    assert results[0].candidates[0].provider_id is None


@pytest.mark.asyncio
async def test_geocoding_total_timeout_is_short_and_keeps_typed_error():
    async def handler(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.1)
        return _json_response({"results": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client, geocoding_timeout_seconds=0.01)
        started = asyncio.get_running_loop().time()
        with pytest.raises(WeatherTimeoutError):
            await service.search_location("Slow City")
        assert asyncio.get_running_loop().time() - started < 0.08


@pytest.mark.asyncio
async def test_forecast_rejects_more_than_seven_days():
    # Keep setup geocoding distinct from the forecast request being rejected.
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return _json_response(_hcmc_geocoding_payload())
        return _json_response({})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = WeatherService(client)
        location = await _register_hcmc(service)
        with pytest.raises(WeatherInputError):
            await service.forecast(location, days=8)

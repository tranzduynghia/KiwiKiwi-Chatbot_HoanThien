"""Weather data, advisory, and presentation components used by bot integrations."""

from app.features.weather.errors import (
    WeatherError,
    WeatherHTTPError,
    WeatherInputError,
    WeatherLocationError,
    WeatherPayloadError,
    WeatherResponseTooLarge,
    WeatherTimeoutError,
    WeatherTransportError,
)
from app.features.weather.schemas import (
    AirQuality,
    GeocodingCandidate,
    LocationSearchResult,
    TemperatureUnit,
    WeatherCurrent,
    WeatherDay,
    WeatherForecast,
    WeatherHour,
    WeatherLocation,
)
from app.features.weather.service import (
    WeatherService,
    default_timezone_for_location,
    describe_weather_code,
)
from app.features.weather.repository import WeatherConfigRepository

__all__ = [
    "AirQuality",
    "GeocodingCandidate",
    "LocationSearchResult",
    "TemperatureUnit",
    "WeatherCurrent",
    "WeatherConfigRepository",
    "WeatherDay",
    "WeatherError",
    "WeatherForecast",
    "WeatherHour",
    "WeatherHTTPError",
    "WeatherInputError",
    "WeatherLocation",
    "WeatherLocationError",
    "WeatherPayloadError",
    "WeatherResponseTooLarge",
    "WeatherService",
    "WeatherTimeoutError",
    "WeatherTransportError",
    "default_timezone_for_location",
    "describe_weather_code",
]

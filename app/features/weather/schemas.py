"""Immutable, typed DTOs used by the weather core and later integration seams."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum


class TemperatureUnit(str, Enum):
    CELSIUS = "celsius"
    FAHRENHEIT = "fahrenheit"


@dataclass(frozen=True, slots=True)
class GeocodingCandidate:
    """A normalized record returned by the fixed Open-Meteo geocoder."""

    name: str
    admin: str | None
    country: str | None
    latitude: float
    longitude: float
    timezone: str | None
    country_code: str | None = None
    feature_code: str | None = None
    population: int | None = None


@dataclass(frozen=True, slots=True)
class LocationSearchResult:
    """All valid geocoder candidates; ambiguity is intentionally not collapsed."""

    query: str
    candidates: tuple[GeocodingCandidate, ...]
    source: str = "Open-Meteo"


@dataclass(frozen=True, slots=True)
class WeatherLocation:
    """An opaque-ID location issued and retained by a WeatherService registry."""

    location_id: str
    name: str
    admin: str | None
    country: str | None
    latitude: float
    longitude: float
    timezone: str


@dataclass(frozen=True, slots=True)
class WeatherCurrent:
    location_id: str
    timezone: str
    unit: TemperatureUnit
    time: datetime | None
    temperature: float | None
    apparent_temperature: float | None
    humidity: float | None
    wind_speed: float | None
    weather_code: int | None
    weather_description: str | None
    weather_emoji: str | None
    uv_index: float | None
    precipitation: float | None
    pressure: float | None
    sunrise: datetime | None
    sunset: datetime | None
    retrieved_at: datetime
    source: str = "Open-Meteo"


@dataclass(frozen=True, slots=True)
class WeatherDay:
    date: date
    temperature_min: float | None
    temperature_max: float | None
    precipitation_sum: float | None
    uv_index_max: float | None
    weather_code: int | None
    weather_description: str | None
    weather_emoji: str | None
    sunrise: datetime | None
    sunset: datetime | None
    precipitation_probability_max: float | None = None


@dataclass(frozen=True, slots=True)
class WeatherForecast:
    location_id: str
    timezone: str
    unit: TemperatureUnit
    days: tuple[WeatherDay, ...]
    retrieved_at: datetime
    source: str = "Open-Meteo"


@dataclass(frozen=True, slots=True)
class AirQuality:
    location_id: str
    timezone: str
    time: datetime | None
    us_aqi: float | None
    pm2_5: float | None
    pm10: float | None
    ozone: float | None
    retrieved_at: datetime
    source: str = "Open-Meteo"

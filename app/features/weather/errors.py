"""Typed failures for the isolated weather integration."""


class WeatherError(Exception):
    """Base class for expected weather-service failures."""


class WeatherInputError(WeatherError, ValueError):
    """A caller supplied invalid search, unit, or forecast-day input."""


class WeatherLocationError(WeatherError, ValueError):
    """A location ID is unknown/expired or a value is not a verified location."""


class WeatherTransportError(WeatherError):
    """HTTP transport failed before a usable provider response was received."""


class WeatherTimeoutError(WeatherTransportError, TimeoutError):
    """The bounded provider request exceeded its configured deadline."""


class WeatherHTTPError(WeatherTransportError):
    """The provider returned a non-success HTTP status."""

    def __init__(self, status_code: int):
        self.status_code = int(status_code)
        super().__init__(f"Weather provider returned HTTP {self.status_code}.")


class WeatherPayloadError(WeatherError):
    """The response was not valid JSON or did not match the expected shape."""


class WeatherResponseTooLarge(WeatherPayloadError):
    """The streamed response exceeded the configured in-memory body cap."""

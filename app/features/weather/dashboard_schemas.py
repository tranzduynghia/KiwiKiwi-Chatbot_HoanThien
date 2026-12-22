"""Bounded Pydantic contracts for the authenticated weather-advisory Dashboard."""
from __future__ import annotations

import math
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator, model_validator

MAX_CUSTOM_RULES = 32
MAX_CONDITIONS_PER_RULE = 8
MAX_RULE_TEXT_LENGTH = 320
MAX_RULE_NAME_LENGTH = 80
MAX_RULE_EMOJI_LENGTH = 16
MAX_RULE_PRIORITY = 100

TEMPLATE_VARIABLES = frozenset({
    "value", "threshold", "unit", "field", "scope", "window_hours", "window_days", "rule_name",
})

# These combinations are the server-side contract. The browser receives this same table
# from the capabilities endpoint, but it is never trusted to enforce it.
FIELD_CAPABILITIES: dict[str, dict[str, Any]] = {
    "temperature": {
        "label": "Temperature", "units": ["celsius", "fahrenheit"], "scopes": ["current", "hourly"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [-100, 100],
    },
    "temperature_max": {
        "label": "Daily high", "units": ["celsius", "fahrenheit"], "scopes": ["daily"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [-100, 100],
    },
    "temperature_min": {
        "label": "Daily low", "units": ["celsius", "fahrenheit"], "scopes": ["daily"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [-100, 100],
    },
    "precipitation": {
        "label": "Precipitation", "units": ["mm", "inch"], "scopes": ["current", "hourly", "daily"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [0, 1000],
    },
    "precipitation_probability": {
        "label": "Rain probability", "units": ["percent"], "scopes": ["hourly", "daily"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [0, 100],
    },
    "humidity": {
        "label": "Humidity", "units": ["percent"], "scopes": ["current", "hourly"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [0, 100],
    },
    "wind_speed": {
        "label": "Wind speed", "units": ["kmh", "mph", "mps"], "scopes": ["current", "hourly", "daily"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [0, 1000],
    },
    "wind_gust": {
        "label": "Wind gust", "units": ["kmh", "mph", "mps"], "scopes": ["current", "hourly", "daily"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [0, 1000],
    },
    "uv_index": {
        "label": "UV index", "units": ["index"], "scopes": ["current", "hourly", "daily"],
        "aggregations": ["latest", "max", "min", "mean", "any", "all"],
        "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "between"], "bounds": [0, 50],
    },
    "weather_code": {
        "label": "WMO weather code", "units": ["code"], "scopes": ["current", "hourly", "daily"],
        "aggregations": ["latest", "any", "all"], "operators": ["eq", "neq"], "bounds": [0, 999],
    },
}


def _plain_text(value: str, *, field_name: str, max_length: int) -> str:
    text = " ".join(value.split())
    if not text or len(text) > max_length:
        raise ValueError(f"{field_name} must contain 1..{max_length} characters")
    if any(ord(char) < 32 for char in text) or "<" in text or ">" in text:
        raise ValueError(f"{field_name} must be plain text without markup or control characters")
    return re.sub(r"@(?!\u200b)", "@\u200b", text)


def _validate_template(value: str, field_name: str) -> str:
    text = _plain_text(value, field_name=field_name, max_length=MAX_RULE_TEXT_LENGTH)
    for match in re.finditer(r"\{([^{}]*)\}", text):
        if match.group(1) not in TEMPLATE_VARIABLES:
            raise ValueError(f"{field_name} contains an unsupported template variable")
    without_placeholders = re.sub(r"\{[^{}]*\}", "", text)
    if "{" in without_placeholders or "}" in without_placeholders:
        raise ValueError(f"{field_name} contains invalid template braces")
    return text


class LocalizedRuleText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vi: StrictStr = Field(min_length=1, max_length=MAX_RULE_TEXT_LENGTH)
    en: StrictStr = Field(min_length=1, max_length=MAX_RULE_TEXT_LENGTH)

    @field_validator("vi", "en")
    @classmethod
    def safe_templates(cls, value: str, info):
        return _validate_template(value, info.field_name)


class AdvisoryCondition(BaseModel):
    """One flat condition; nesting is intentionally not part of the accepted schema."""

    model_config = ConfigDict(extra="forbid")

    field: StrictStr
    operator: Literal["gt", "gte", "lt", "lte", "eq", "neq", "between"]
    value: float
    value_to: float | None = None
    unit: StrictStr
    scope: Literal["current", "hourly", "daily"]
    aggregation: Literal["latest", "max", "min", "mean", "any", "all"]
    window_hours: StrictInt = Field(default=0, ge=0, le=48)
    window_days: StrictInt = Field(default=0, ge=0, le=7)

    @field_validator("value", "value_to", mode="before")
    @classmethod
    def finite_numeric_values(cls, value: Any):
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError("condition values must be finite numbers")
        return float(value)

    @model_validator(mode="after")
    def validate_field_combination(self):
        capabilities = FIELD_CAPABILITIES.get(self.field)
        if capabilities is None:
            raise ValueError("unsupported weather field")
        if self.scope not in capabilities["scopes"]:
            raise ValueError("weather field is not supported for this scope")
        if self.unit not in capabilities["units"]:
            raise ValueError("unit is not supported for this weather field")
        if self.operator not in capabilities["operators"]:
            raise ValueError("operator is not supported for this weather field")
        if self.aggregation not in capabilities["aggregations"]:
            raise ValueError("aggregation is not supported for this weather field")
        low, high = capabilities["bounds"]
        if not low <= self.value <= high or (self.value_to is not None and not low <= self.value_to <= high):
            raise ValueError("condition threshold is outside the supported range")
        if self.operator == "between":
            if self.value_to is None or self.value_to < self.value:
                raise ValueError("between requires an upper value not lower than its first value")
        elif self.value_to is not None:
            raise ValueError("value_to is only accepted by the between operator")
        if self.field == "weather_code" and any(
            not number.is_integer() for number in (self.value, self.value_to) if number is not None
        ):
            raise ValueError("weather codes must be whole numbers")
        if self.scope == "current":
            if self.aggregation != "latest" or self.window_hours or self.window_days:
                raise ValueError("current conditions only support latest with no window")
        elif self.scope == "hourly":
            if not 1 <= self.window_hours <= 48 or self.window_days:
                raise ValueError("hourly conditions require a 1..48 hour window")
        elif self.scope == "daily":
            if not 1 <= self.window_days <= 7 or self.window_hours:
                raise ValueError("daily conditions require a 1..7 day window")
        return self


class AdvisoryRuleDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr = Field(min_length=1, max_length=MAX_RULE_NAME_LENGTH)
    enabled: StrictBool = True
    severity: Literal["critical", "high", "moderate", "low", "info"] = "moderate"
    priority: StrictInt = Field(default=50, ge=0, le=MAX_RULE_PRIORITY)
    tags: list[StrictStr] = Field(default_factory=list, max_length=4)
    emoji: StrictStr = Field(default="ℹ️", min_length=1, max_length=MAX_RULE_EMOJI_LENGTH)
    condition_mode: Literal["all", "any"] = "all"
    conditions: list[AdvisoryCondition] = Field(min_length=1, max_length=MAX_CONDITIONS_PER_RULE)
    text: LocalizedRuleText

    @field_validator("name")
    @classmethod
    def safe_name(cls, value: str):
        return _plain_text(value, field_name="name", max_length=MAX_RULE_NAME_LENGTH)

    @field_validator("tags")
    @classmethod
    def safe_tags(cls, values: list[str]):
        allowed = {"rain", "precipitation", "thunder", "thunderstorm", "hail", "snow", "fog", "freezing",
                   "heat", "temperature", "uv", "wind", "humidity", "cold", "cloud", "mild", "clear"}
        clean: list[str] = []
        for value in values:
            tag = value.casefold()
            if tag not in allowed:
                raise ValueError("unsupported weather tag")
            if tag not in clean:
                clean.append(tag)
        return clean

    @field_validator("emoji")
    @classmethod
    def safe_emoji(cls, value: str):
        if not value.strip() or any(ord(char) < 32 for char in value) or any(char in value for char in "<>@"):
            raise ValueError("emoji must be a mention-safe plain glyph")
        return value.strip()


class VersionedRuleDraft(AdvisoryRuleDraft):
    version: StrictInt = Field(ge=1)


class DefaultAdvisoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: StrictInt = Field(ge=1)
    enabled: StrictBool | None = None
    severity: Literal["critical", "high", "moderate", "low", "info"] | None = None
    priority: StrictInt | None = Field(default=None, ge=0, le=MAX_RULE_PRIORITY)
    tags: list[StrictStr] | None = Field(default=None, max_length=4)
    emoji: StrictStr | None = Field(default=None, min_length=1, max_length=MAX_RULE_EMOJI_LENGTH)
    text: LocalizedRuleText | None = None

    @model_validator(mode="after")
    def require_change(self):
        if all(getattr(self, key) is None for key in ("enabled", "severity", "priority", "tags", "emoji", "text")):
            raise ValueError("at least one default advisory field is required")
        return self


class RuleStateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: StrictInt = Field(ge=1)
    enabled: StrictBool | None = None
    priority: StrictInt | None = Field(default=None, ge=0, le=MAX_RULE_PRIORITY)

    @model_validator(mode="after")
    def require_change(self):
        if self.enabled is None and self.priority is None:
            raise ValueError("enabled or priority is required")
        return self


class RuleRestorePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictInt = Field(ge=1)


class SampleWeatherValues(BaseModel):
    model_config = ConfigDict(extra="forbid")

    temperature: float | None = None
    temperature_max: float | None = None
    temperature_min: float | None = None
    precipitation: float | None = None
    precipitation_probability: float | None = None
    humidity: float | None = None
    wind_speed: float | None = None
    wind_gust: float | None = None
    uv_index: float | None = None
    weather_code: StrictInt | None = Field(default=None, ge=0, le=999)

    @field_validator(
        "temperature", "temperature_max", "temperature_min", "precipitation", "precipitation_probability",
        "humidity", "wind_speed", "wind_gust", "uv_index", mode="before",
    )
    @classmethod
    def finite_sample_values(cls, value: Any):
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError("sample values must be finite numbers")
        return float(value)


class RuleTestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selected_rule_id: StrictStr = Field(min_length=1, max_length=80)
    draft: AdvisoryRuleDraft | None = None
    current: SampleWeatherValues | None = None
    hourly: list[SampleWeatherValues] = Field(default_factory=list, max_length=48)
    daily: list[SampleWeatherValues] = Field(default_factory=list, max_length=7)

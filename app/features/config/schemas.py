"""Các schema Pydantic xác thực đầu vào cho API cấu hình /ask và System Instruction."""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr


class AskConfigPayload(BaseModel):
    """Payload cập nhật đồng thời cấu hình `/ask` và cấu hình phiên chat."""

    ask: dict[str, Any]
    session: dict[str, Any]
    changes: Optional[dict[str, dict[str, Any]]] = None


class PromptConfigPayload(BaseModel):
    """Payload cập nhật System Instruction và OCR Instruction."""

    system_prompt: str = Field(..., min_length=1, max_length=20000)
    ocr_instruction: str = Field(..., min_length=1, max_length=10000)
    append_current_date: bool = True
    changes: Optional[dict[str, dict[str, Any]]] = None


class PresenceConfigPayload(BaseModel):
    """Payload cập nhật trạng thái trực tuyến, Custom Status (bong bóng chữ), hoạt động chính và chế độ luân phiên."""

    status: str = Field(default="online", max_length=20)
    custom_status: str = Field(default="", max_length=128)
    activity_type: str = Field(default="listening", max_length=20)
    activity_text: str = Field(default="", max_length=128)
    auto_rotate: bool = False
    changes: Optional[dict[str, dict[str, Any]]] = None


class TunnelConfigPayload(BaseModel):
    """Payload bật/tắt hoặc cập nhật nóng cấu hình Cloudflare Tunnel (Named Token hoặc Quick Tunnel)."""

    cf_tunnel_enabled: bool = False
    cf_tunnel_mode: str = Field(default="named", max_length=20)
    cf_tunnel_token: Optional[str] = Field(default=None, max_length=4096)
    tunnel_only_inbound: bool = False
    proxy_headers: bool = False
    warp_outbound_enabled: Optional[bool] = None
    clear_token: bool = False
    changes: Optional[dict[str, dict[str, Any]]] = None


class WarpConfigPayload(BaseModel):
    """Payload bật/tắt nhanh định tuyến Outbound qua Cloudflare WARP User-Space Proxy (127.0.0.1:<port>)."""

    warp_outbound_enabled: bool
    warp_proxy_port: Optional[int] = Field(default=None, ge=1, le=65535)
    changes: Optional[dict[str, dict[str, Any]]] = None


class WarpActionPayload(BaseModel):
    """Payload cho các endpoint điều khiển trực tiếp `/api/warp/start`, `/api/warp/update` và `/api/warp/stop`."""

    warp_outbound_enabled: Optional[bool] = None
    warp_proxy_port: Optional[int] = Field(default=None, ge=1, le=65535)
    changes: Optional[dict[str, dict[str, Any]]] = None


class DashboardSettingsPayload(BaseModel):
    """Payload cấu hình tập trung bảo mật Step-up Auth & chu kỳ luân phiên Discord Presence."""

    locked_sections: list[str] = Field(default_factory=lambda: ["perms", "sessions", "temp"])
    step_up_cooldown_sec: int = Field(default=60, ge=15, le=300)
    presence_interval_sec: int = Field(default=20, ge=15, le=3600)
    presence_auto_rotate: Optional[bool] = None
    changes: Optional[dict[str, dict[str, Any]]] = None


class WeatherFeaturePatch(BaseModel):
    """Partial whitelist for the ASK weather tool-function availability switches."""

    current: Optional[StrictBool] = None
    forecast: Optional[StrictBool] = None
    air_quality: Optional[StrictBool] = None

    class Config:
        extra = "forbid"


class TimeIntegrationPayload(BaseModel):
    """Only these global Time Integration settings may be edited."""

    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool | None = None
    default_timezone: StrictStr | None = Field(default=None, min_length=1, max_length=64)
    provider: Literal["system", "timeapi"] | None = None


class WeatherConfigPayload(BaseModel):
    """Partial update for global ASK weather policy; location is an opaque selected candidate ID."""

    enabled: Optional[StrictBool] = None
    features: Optional[WeatherFeaturePatch] = None
    language: Optional[Literal["vi", "en", "follow_user"]] = None
    unit: Optional[Literal["celsius", "fahrenheit"]] = None
    forecast_days: Optional[Literal[1, 3, 5, 7]] = None
    fallback_city: Optional[Literal["ho_chi_minh", "hanoi"]] = None
    default_location_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=128)

    class Config:
        # In particular, no client-supplied guild_id or coordinate fields are accepted.
        extra = "forbid"


class WeatherLocationSearchPayload(BaseModel):
    """Bounded plain-text location query. Search results are kept in the server-side candidate registry."""

    query: StrictStr = Field(..., min_length=1, max_length=100)

    class Config:
        extra = "forbid"


class WeatherLocationResolvePayload(BaseModel):
    """Opaque candidate token returned by the most recent bounded location search."""

    candidate_id: StrictStr = Field(..., min_length=1, max_length=128)

    class Config:
        extra = "forbid"

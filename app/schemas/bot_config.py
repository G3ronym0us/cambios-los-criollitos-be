from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


MonitorMode = Literal["allowlist", "all"]
BotCommand = Literal["reconnect", "reset_session"]
BotConnectionStatus = Literal["CONNECTED", "QR_READY", "CONNECTING", "DISCONNECTED", "OFFLINE"]


class AllowedPhoneEntry(BaseModel):
    phone: str = Field(..., min_length=6, max_length=32)
    label: Optional[str] = Field(default=None, max_length=100)


class BotRuntimeConfigResponse(BaseModel):
    is_paused: bool
    monitor_mode: MonitorMode
    allowed_phones: list[str]
    monitor_groups: bool
    pending_command: Optional[BotCommand] = None


class BotStatusReportRequest(BaseModel):
    connection_status: BotConnectionStatus
    qr_code: Optional[str] = None
    connected_phone: Optional[str] = None
    ack_command: Optional[BotCommand] = None


class BotStatusReportResponse(BaseModel):
    ok: bool = True


class PartnerExtraPhoneResponse(BaseModel):
    uuid: str
    phone: str
    label: Optional[str] = None


class PartnerSummaryResponse(BaseModel):
    user_uuid: str
    username: str
    group_name: str
    primary_phone: Optional[str] = None
    extra_phones: list[PartnerExtraPhoneResponse] = Field(default_factory=list)


class MonitoredClientPhoneSummary(BaseModel):
    uuid: str
    phone: str
    label: Optional[str] = None
    is_primary: bool = False


class MonitoredClientSummary(BaseModel):
    uuid: str
    display_name: Optional[str] = None
    primary_phone: str
    phones: list[MonitoredClientPhoneSummary] = Field(default_factory=list)
    preferred_pair_symbol: Optional[str] = None
    partner_username: Optional[str] = None
    partner_group_name: Optional[str] = None


class AdminBotConfigResponse(BaseModel):
    is_paused: bool
    monitor_mode: MonitorMode
    allowed_phones: list[AllowedPhoneEntry]
    monitored_clients: list[MonitoredClientSummary] = Field(default_factory=list)
    monitor_groups: bool
    connection_status: BotConnectionStatus
    effective_status: BotConnectionStatus
    qr_code: Optional[str] = None
    qr_updated_at: Optional[datetime] = None
    connected_phone: Optional[str] = None
    last_heartbeat_at: Optional[datetime] = None
    pending_command: Optional[BotCommand] = None
    updated_at: Optional[datetime] = None
    partners: list[PartnerSummaryResponse] = Field(default_factory=list)


class AdminBotConfigUpdateRequest(BaseModel):
    is_paused: Optional[bool] = None
    monitor_mode: Optional[MonitorMode] = None
    allowed_phones: Optional[list[AllowedPhoneEntry]] = None
    monitor_groups: Optional[bool] = None


class AdminBotActionRequest(BaseModel):
    action: BotCommand


class AdminBotActionResponse(BaseModel):
    pending_command: BotCommand


class PartnerExtraPhoneCreateRequest(BaseModel):
    phone: str = Field(..., min_length=6, max_length=32)
    label: Optional[str] = Field(default=None, max_length=100)

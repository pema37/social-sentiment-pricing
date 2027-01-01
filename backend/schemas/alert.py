# backend/schemas/alert.py
"""Alert schemas for API request/response validation.

CHANGED (2026-12-16, BUG-390): what the scheduled alert evaluator reads from a configuration
is checked when it is written, and nothing is stored when it is refused: a cooldown of at most
a week, at most 100 alerts a day, conditions that are the two numeric thresholds the evaluator
knows (threshold_value, threshold_percent), and no e-mail address in the channel settings
(alert e-mails go to the account's own address only). The read schema checks none of this, for
the rows written before. A threshold must be finite as a float: an int such as 10**400 is
refused too (the evaluator falls back to the type's default for one stored before).
The answer is a 422 with the field and the reason, not the value (NoInputInErrorsRoute). Only an
integer of more than 4300 digits is a 400: the body cannot be read.

CHANGED (2026-12-24): a null for conditions or channel_settings, and in an update for channels,
says that there are none, and is stored as {} or []; the read schema reads a stored null the
same way. An update stored the null, which the read schema refused: that request and then every
list of the merchant's configurations answered 500. An update refuses a null for a setting that
cannot be empty (its column refused it: a 503).

CHANGED (2026-12-30): an address that Slack never takes is refused when it is written, no longer only at
each alert, where nobody saw it. An empty list of products is refused too: null means every product, and
an empty list is what is left of an alert whose products were deleted (services/notification/alert_scope.py).
"""

import math
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from models.alert import AlertChannel, AlertSeverity, AlertStatus, AlertType
from services.notification.slack_service import is_slack_webhook_url

# ============== AlertConfiguration Schemas ==============

MAX_COOLDOWN_MINUTES = 10080  # a week
MAX_ALERTS_PER_DAY = 100
CONDITION_KEYS = frozenset({"threshold_value", "threshold_percent"})


def _null_as_empty(value: Any) -> Any:
    """A null for conditions or channel_settings: there are none."""
    return {} if value is None else value


def _null_as_no_channel(value: Any) -> Any:
    """A null for channels: there is none."""
    return [] if value is None else value


def _refuse_null(value: Any) -> Any:
    """A setting that cannot be empty: an update leaves it out to keep it."""
    if value is None:
        raise ValueError("cannot be empty; leave it out to keep its value")
    return value


def _check_conditions(conditions: dict[str, Any]) -> dict[str, Any]:
    """Only threshold_value and threshold_percent, each a finite number (an int that fits a float)."""
    for key, value in conditions.items():
        if key not in CONDITION_KEYS:
            raise ValueError("conditions may hold only threshold_value and threshold_percent")
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{key} must be a number")
        try:
            finite = math.isfinite(value)
        except OverflowError:  # an int too large for a float, such as 10**400
            finite = False
        if not finite:
            raise ValueError(f"{key} must be a finite number")
    return conditions


def _check_channel_settings(channel_settings: dict[str, Any]) -> dict[str, Any]:
    """No e-mail address (alert e-mails go to the account's own), and for Slack only a webhook of Slack."""
    if "email" in channel_settings:
        raise ValueError("alert e-mails go to the account's own address; channel_settings cannot name another")
    if "slack_webhook_url" in channel_settings and not is_slack_webhook_url(channel_settings["slack_webhook_url"]):
        raise ValueError("slack_webhook_url must be the address of a Slack webhook (https://hooks.slack.com/...)")
    return channel_settings


class AlertConfigurationCreate(BaseModel):
    """Create a new alert configuration."""

    name: str = Field(..., max_length=255)
    description: str | None = None
    alert_type: AlertType
    is_active: bool = True
    product_ids: list[UUID] | None = Field(default=None, min_length=1, fail_fast=True)
    conditions: dict[str, Any] = Field(default_factory=dict)
    channels: list[AlertChannel] = Field(default=[AlertChannel.IN_APP], fail_fast=True)
    channel_settings: dict[str, Any] = Field(default_factory=dict)
    cooldown_minutes: int = Field(default=60, ge=1, le=MAX_COOLDOWN_MINUTES)
    max_per_day: int = Field(default=10, ge=1, le=MAX_ALERTS_PER_DAY)

    null_as_empty = field_validator("conditions", "channel_settings", mode="before")(_null_as_empty)
    validate_conditions = field_validator("conditions")(_check_conditions)
    validate_channel_settings = field_validator("channel_settings")(_check_channel_settings)


class AlertConfigurationUpdate(BaseModel):
    """Update an existing alert configuration."""

    name: str | None = Field(None, max_length=255)
    description: str | None = None
    is_active: bool | None = None
    product_ids: list[UUID] | None = Field(default=None, min_length=1, fail_fast=True)
    conditions: dict[str, Any] | None = None
    channels: list[AlertChannel] | None = Field(default=None, fail_fast=True)
    channel_settings: dict[str, Any] | None = None
    cooldown_minutes: int | None = Field(None, ge=1, le=MAX_COOLDOWN_MINUTES)
    max_per_day: int | None = Field(None, ge=1, le=MAX_ALERTS_PER_DAY)

    null_as_empty = field_validator("conditions", "channel_settings", mode="before")(_null_as_empty)
    null_as_no_channel = field_validator("channels", mode="before")(_null_as_no_channel)
    refuse_null = field_validator("name", "is_active", "cooldown_minutes", "max_per_day", mode="before")(_refuse_null)
    validate_conditions = field_validator("conditions")(_check_conditions)
    validate_channel_settings = field_validator("channel_settings")(_check_channel_settings)


class AlertConfigurationRead(BaseModel):
    """Alert configuration response."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID
    name: str
    description: str | None
    alert_type: AlertType
    is_active: bool
    product_ids: list[UUID] | None
    conditions: dict[str, Any]
    channels: list[AlertChannel]
    channel_settings: dict[str, Any]
    cooldown_minutes: int
    max_per_day: int
    created_at: datetime
    updated_at: datetime
    last_triggered_at: datetime | None

    # Rows stored with a null before 2026-12-24.
    null_as_empty = field_validator("conditions", "channel_settings", mode="before")(_null_as_empty)
    null_as_no_channel = field_validator("channels", mode="before")(_null_as_no_channel)


# ============== Alert Schemas ==============


class AlertCreate(BaseModel):
    """Create a new alert (usually system-generated)."""

    alert_type: AlertType
    severity: AlertSeverity = AlertSeverity.MEDIUM
    title: str = Field(..., max_length=255)
    message: str
    product_id: UUID | None = None
    competitor_id: UUID | None = None
    recommendation_id: UUID | None = None
    configuration_id: UUID | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class AlertRead(BaseModel):
    """Alert response."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID
    configuration_id: UUID | None
    alert_type: AlertType
    severity: AlertSeverity
    title: str
    message: str
    product_id: UUID | None
    competitor_id: UUID | None
    recommendation_id: UUID | None
    data: dict[str, Any]
    status: AlertStatus
    channels_sent: list[str]
    channels_failed: list[str]
    created_at: datetime
    sent_at: datetime | None
    acknowledged_at: datetime | None
    acknowledged_by: UUID | None
    resolved_at: datetime | None


class AlertAcknowledge(BaseModel):
    """Acknowledge an alert."""

    pass  # No body needed, user comes from auth


class AlertResolve(BaseModel):
    """Resolve an alert."""

    resolution_note: str | None = None


# ============== Stats/Summary Schemas ==============


class AlertStats(BaseModel):
    """Alert statistics for dashboard."""

    total_unread: int
    by_severity: dict[str, int]  # {"critical": 2, "high": 5, ...}
    by_type: dict[str, int]  # {"sentiment_drop": 3, ...}
    recent_24h: int


class AlertListResponse(BaseModel):
    """Paginated alert list response."""

    alerts: list[AlertRead]
    total: int
    page: int
    per_page: int
    has_more: bool

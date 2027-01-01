"""
The address of an alert's Slack webhook is checked when it is saved (2026-12-30).

Any text was taken. The sender (services/notification/slack_service.py) refuses every address that is not a
Slack webhook, so such an alert never reached Slack, and only the server's log said so.
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from schemas.alert import AlertConfigurationCreate, AlertConfigurationRead, AlertConfigurationUpdate
from services.notification.slack_service import is_slack_webhook_url

WEBHOOK = "https://hooks.slack.com/services/T0/B0/made-up"
# As in frontend/lib/domain/__tests__/alerts.test.ts: the form and the sender agree.
ADDRESSES = [
    (WEBHOOK, True),
    (" https://HOOKS.slack.com:443/services/T0/B0/made-up ", True),
    ("https://hooks.slack-gov.com/services/T0/B0/made-up", True),
    ("http://hooks.slack.com/services/T0/B0/made-up", False),
    ("https://hooks.slack.com:8443/services/T0/B0/made-up", False),
    ("https://someone@hooks.slack.com/services/T0/B0/made-up", False),
    ("https://team.slack.com/archives/C0123", False),
    ("https://hooks.slack.com.example.com/services/T0/B0/made-up", False),
    ("hooks.slack.com/services/T0/B0/made-up", False),
    ("", False),
    (None, False),
]


@pytest.mark.parametrize(("address", "is_one"), ADDRESSES)
def test_what_is_a_slack_webhook(address, is_one):
    assert is_slack_webhook_url(address) is is_one


def saved(request_model, **channel_settings):
    return request_model(name="Moves", alert_type="price_applied", channel_settings=channel_settings)


@pytest.mark.parametrize("request_model", [AlertConfigurationCreate, AlertConfigurationUpdate])
def test_an_address_that_slack_never_takes_is_refused_when_it_is_saved(request_model):
    assert saved(request_model, slack_webhook_url=WEBHOOK).channel_settings == {"slack_webhook_url": WEBHOOK}
    assert saved(request_model, webhook_url="https://example.com/hook").channel_settings

    with pytest.raises(ValidationError) as refused:
        saved(request_model, slack_webhook_url="https://team.slack.com/archives/C0123")

    [error] = refused.value.errors()
    assert error["loc"] == ("channel_settings",)
    assert "slack_webhook_url must be the address of a Slack webhook" in error["msg"]
    assert "C0123" not in error["msg"]  # a webhook's address is a secret


def test_an_alert_saved_with_another_address_can_be_read_and_changed():
    now = datetime.now(UTC)
    stored = {
        "id": uuid4(),
        "user_id": uuid4(),
        "name": "Moves",
        "description": None,
        "alert_type": "price_applied",
        "is_active": True,
        "product_ids": None,
        "conditions": {},
        "channels": ["slack"],
        "channel_settings": {"slack_webhook_url": "https://team.slack.com/archives/C0123"},
        "cooldown_minutes": 60,
        "max_per_day": 10,
        "created_at": now,
        "updated_at": now,
        "last_triggered_at": None,
    }

    assert AlertConfigurationRead.model_validate(stored).channel_settings == stored["channel_settings"]
    assert AlertConfigurationUpdate(name="Price moves").model_dump(exclude_unset=True) == {"name": "Price moves"}

"""
Tests for the "Lead captured" log line of services/prospect_lead_capture.py.

POST /prospect/audit/pdf is public, and its store URL and company name are logged for
every lead. With LOG_FORMAT=console a value is printed as it is, so an escape sequence in
either reached the terminal of whoever reads the logs. HubSpot is switched off in every
test here: nothing is sent anywhere.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import services.prospect_lead_capture as lead_capture


async def captured(**lead) -> dict:
    """The fields of the "Lead captured" line for this lead."""
    with (
        patch.object(lead_capture, "logger", MagicMock()) as logger,
        patch.object(lead_capture, "settings", SimpleNamespace(HUBSPOT_API_KEY=None)),
    ):
        assert await lead_capture.capture_lead(email="lead@example.com", **lead) is True

    (call,) = [call for call in logger.info.call_args_list if call.args == ("Lead captured",)]
    return call.kwargs


class TestLeadCapturedLogLine:
    @pytest.mark.asyncio
    async def test_control_characters_from_the_caller_are_logged_escaped(self):
        fields = await captured(
            company_name="Acme\x1b[2J\r\nFAKE log line",
            store_url="shop.example\x1b]0;owned\x07",
        )

        assert fields["company"] == "Acme\\x1b[2J\\r\\nFAKE log line"
        assert fields["store_url"] == "shop.example\\x1b]0;owned\\x07"
        assert all(value is None or str(value).isprintable() for value in fields.values())

    @pytest.mark.asyncio
    async def test_printable_text_is_logged_as_it_is(self):
        fields = await captured(
            company_name="Caf\u00e9 Z\u00fcrich \u2013 Shop", store_url="https://shop.example/x?y=1"
        )

        assert fields["company"] == "Caf\u00e9 Z\u00fcrich \u2013 Shop"
        assert fields["store_url"] == "https://shop.example/x?y=1"
        assert (fields["email"], fields["source"]) == ("lead@example.com", "free_pricing_audit")

    @pytest.mark.asyncio
    async def test_missing_values_stay_missing(self):
        fields = await captured()

        assert (fields["company"], fields["store_url"]) == (None, None)

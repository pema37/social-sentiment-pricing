"""
Tests for the "Lead captured" log line of services/prospect_lead_capture.py.

POST /prospect/audit/pdf is public, and its store URL and company name are logged for
every lead. With LOG_FORMAT=console a value is printed as it is, so an escape sequence in
either reached the terminal of whoever reads the logs. HubSpot is switched off there, and a
stand-in in the tests of BUG-1093: nothing is sent anywhere.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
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


class TestTheAddressIsLoggedOnlyWhenHubSpotDoesNotHaveIt:
    """BUG-1093: every line about a lead held the visitor's e-mail address, also when HubSpot had it."""

    @staticmethod
    async def lines(*answers: httpx.Response | Exception) -> tuple[bool, list[str]]:
        """capture_lead's result, and what it logs, for these answers of HubSpot."""
        given = list(answers)

        def answer(request: httpx.Request) -> httpx.Response:
            now = given.pop(0)
            if isinstance(now, Exception):
                raise now
            return now

        client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        with (
            patch.object(lead_capture, "logger", MagicMock()) as logger,
            patch.object(lead_capture, "settings", SimpleNamespace(HUBSPOT_API_KEY="key")),
            patch.object(lead_capture.httpx, "AsyncClient", lambda **_: client),
        ):
            done = await lead_capture.capture_lead("lead@example.com", "Acme", "shop.example")
        assert given == []
        return done, [f"{call.args} {call.kwargs}" for call in logger.method_calls]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answers",
        [
            [httpx.Response(201, json={"id": "77"})],
            [
                httpx.Response(409, json={"message": "Contact already exists. Existing ID: 77"}),
                httpx.Response(200, json={}),
            ],
        ],
        ids=["created", "updated"],
    )
    async def test_a_lead_hubspot_took_is_logged_without_the_address(self, answers):
        done, lines = await self.lines(*answers)

        assert done is True
        assert any("Lead captured" in line and "Acme" in line for line in lines)
        assert any("77" in line for line in lines)
        assert "lead@example.com" not in "".join(lines)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "why"),
        [
            (httpx.Response(500), {"error_type": "HTTPStatusError", "status_code": 500}),
            (httpx.ConnectError("no route"), {"error_type": "ConnectError", "status_code": None}),
        ],
        ids=["refused", "not reached"],
    )
    async def test_a_lead_hubspot_did_not_take_is_kept_in_the_log_once(self, answer, why):
        """The exception's text is in no line (BUG-711)."""
        done, lines = await self.lines(answer)

        assert done is False
        (line,) = [line for line in lines if "lead@example.com" in line]
        assert "Lead not in HubSpot" in line and "Acme" in line and "shop.example" in line
        assert [line for line in lines if "HubSpot CRM push failed" in line] == [f"('HubSpot CRM push failed',) {why}"]

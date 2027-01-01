"""
EmailService (alert e-mails) and AuditEmailService ("Share via Email") send through SendGrid's
HTTP API (BUG-353).

Both imported the `sendgrid` package, which is in neither requirements file: configured or not,
they answered "Failed to initialize SendGrid client" and sent nothing. They now hand the message
to services/notification/sendgrid_client.py (httpx), keep their public methods and result types,
and log neither the recipient nor the message.

The network is an httpx.MockTransport (sendgrid_client._TRANSPORT); `import sendgrid` fails here
whatever is installed. No network, no e-mail.
"""

import base64
import json
import logging
import sys
from types import SimpleNamespace

import httpx
import pytest

from services.notification import sendgrid_client
from services.notification.audit_email_service import AuditEmailResult, AuditEmailService
from services.notification.email_service import EmailResult, EmailService

API_KEY = "SG.test-key-never-real"
FROM_ADDRESS = "alerts@actualprice.test"
MERCHANT = "merchant@example.com"
PROSPECT = "prospect@example.com"
PDF = b"%PDF-1.4 audit \x00\xff"
NOTE = "Thought you would like to see this."


class Provider:
    """Stands in for SendGrid's API: records each request and answers as told (202 by default)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answer = lambda request: httpx.Response(202, headers={"X-Message-Id": "msg-1"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)

    def payload(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


@pytest.fixture
def provider(monkeypatch):
    """SendGrid configured, its API replaced, and the `sendgrid` package impossible to import."""
    monkeypatch.setattr(
        sendgrid_client, "settings", SimpleNamespace(SENDGRID_API_KEY=API_KEY, SENDGRID_FROM_EMAIL=FROM_ADDRESS)
    )
    provider = Provider()
    monkeypatch.setattr(sendgrid_client, "_TRANSPORT", httpx.MockTransport(provider))
    monkeypatch.setitem(sys.modules, "sendgrid", None)  # not a dependency (BUG-353): never needed
    return provider


@pytest.fixture
def not_configured(monkeypatch, provider):
    monkeypatch.setattr(sendgrid_client, "settings", SimpleNamespace(SENDGRID_API_KEY=None, SENDGRID_FROM_EMAIL=None))
    return provider


@pytest.fixture
def logs(caplog, capfd):
    """Everything logged or printed while the test runs, as one text."""
    caplog.set_level(logging.DEBUG)

    def text() -> str:
        out, err = capfd.readouterr()
        return "\n".join([caplog.text, out, err, *(repr(record.args) for record in caplog.records)])

    return text


def _timeout(request):
    raise httpx.ReadTimeout(f"timed out sending to {MERCHANT}", request=request)


async def _alert(**changes) -> EmailResult:
    arguments = {
        "to_email": MERCHANT,
        "subject": "[SSP Alert] Desk Lamp undercut",
        "alert_title": "Desk Lamp undercut",
        "alert_message": "A competitor sells Desk Lamp 12% below your price.",
        "alert_data": {"product": "Desk Lamp", "change": "-12%"},
        "severity": "high",
        **changes,
    }
    return await EmailService().send_alert_email(**arguments)


async def _audit(**changes) -> AuditEmailResult:
    arguments = {
        "to_email": PROSPECT,
        "pdf_bytes": PDF,
        "store_name": "Cool Store",
        "headline_impact": "$12,400",
        "assumed_daily_units": 4,
        "lookback_days": 30,
        "sender_name": "Pat Merchant",
        "personal_note": NOTE,
        **changes,
    }
    return await AuditEmailService().send_audit_pdf(**arguments)


# ---------------------------------------------------------------------------
# Alert e-mails
# ---------------------------------------------------------------------------


async def test_alert_email_is_sent_through_the_http_api(provider):
    result = await _alert()

    assert result == EmailResult(success=True, message_id="msg-1")
    assert len(provider.requests) == 1
    assert provider.requests[0].headers["Authorization"] == f"Bearer {API_KEY}"
    payload = provider.payload()
    assert payload["personalizations"] == [{"to": [{"email": MERCHANT}]}]
    assert payload["from"] == {"email": FROM_ADDRESS, "name": "ActualPrice Alerts"}
    assert payload["subject"] == "[SSP Alert] Desk Lamp undercut"
    plain, html = payload["content"]
    assert plain["type"] == "text/plain"
    assert "=== Desk Lamp undercut ===" in plain["value"]
    assert "product: Desk Lamp" in plain["value"]
    assert html["type"] == "text/html"
    assert "HIGH PRIORITY" in html["value"]
    assert payload["categories"] == ["alert"]
    assert payload["tracking_settings"]["click_tracking"]["enable"] is False


async def test_alert_values_are_escaped_in_the_html_and_kept_in_the_text(provider):
    await _alert(alert_title="<b>Lamp</b>", alert_message='<a href="https://evil.example">x</a>')

    plain, html = (part["value"] for part in provider.payload()["content"])
    assert "&lt;b&gt;Lamp&lt;/b&gt;" in html
    assert 'href="https://evil.example"' not in html
    assert "<b>Lamp</b>" in plain


async def test_alert_footer_names_the_product(provider):
    await _alert()

    for part in provider.payload()["content"]:
        assert "This alert was generated by ActualPrice." in part["value"]
        assert "Social Sentiment Pricing" not in part["value"]


async def test_alert_without_a_message_id_still_succeeds(provider):
    provider.answer = lambda request: httpx.Response(202)

    assert await _alert() == EmailResult(success=True, message_id="unknown")


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (lambda request: httpx.Response(400, text=f"bad address {MERCHANT}"), "Email provider returned HTTP 400"),
        (lambda request: httpx.Response(500, text="internal"), "Email provider returned HTTP 500"),
        (_timeout, "Email provider timed out"),
    ],
    ids=["400", "500", "timeout"],
)
async def test_alert_failure_is_an_email_result_with_a_fixed_text(provider, logs, answer, error):
    provider.answer = answer

    result = await _alert()

    assert result == EmailResult(success=False, error=error)
    logged = logs()
    for secret in (MERCHANT, API_KEY, "Desk Lamp"):
        assert secret not in logged


async def test_alert_not_configured_sends_nothing(not_configured):
    assert EmailService().is_configured is False

    result = await _alert()

    assert result == EmailResult(success=False, error="Email is not configured")
    assert not_configured.requests == []


async def test_alert_service_is_configured_when_sendgrid_is(provider):
    assert EmailService().is_configured is True


async def test_alert_success_logs_neither_the_address_nor_the_message(provider, logs):
    result = await _alert()

    assert result.success is True
    logged = logs()
    assert "msg-1" in logged  # the success is logged, with the message id ...
    for secret in (MERCHANT, API_KEY, "Desk Lamp", "competitor"):  # ... and nothing else
        assert secret not in logged


async def test_alert_that_cannot_be_built_is_a_failure_not_an_exception(provider, logs):
    result = await _alert(severity=None)  # not a text: the HTML builder cannot use it

    assert result == EmailResult(success=False, error="Email could not be sent")
    assert provider.requests == []
    assert MERCHANT not in logs()


# ---------------------------------------------------------------------------
# The audit e-mail
# ---------------------------------------------------------------------------


async def test_audit_email_is_sent_with_the_pdf_attached(provider):
    result = await _audit()

    assert result == AuditEmailResult(success=True, message_id="msg-1")
    payload = provider.payload()
    assert payload["personalizations"] == [{"to": [{"email": PROSPECT}]}]
    assert payload["subject"] == "Your Free Pricing Audit: an estimated $12,400 left on the table"
    [attachment] = payload["attachments"]
    assert base64.b64decode(attachment["content"]) == PDF
    assert (attachment["filename"], attachment["type"], attachment["disposition"]) == (
        "pricing-audit-30d.pdf",
        "application/pdf",
        "attachment",
    )
    plain, html = payload["content"]
    assert (plain["type"], html["type"]) == ("text/plain", "text/html")
    for part in (plain, html):
        assert "Cool Store" in part["value"]
        assert "assuming 4 sales a day of each product" in part["value"]  # what the amount rests on
        assert NOTE in part["value"]
        assert "Pat Merchant" in part["value"]  # the sign-off
    assert payload["categories"] == ["audit"]
    assert payload["tracking_settings"]["click_tracking"]["enable"] is False


@pytest.mark.parametrize(
    "sender_name",
    ["Pat Merchant", "PayPal Security", "Shopify Support Team", None, ""],
    ids=["a merchant", "a brand", "another brand", "none", "empty"],
)
async def test_audit_from_name_is_always_actualprice(provider, sender_name):
    """The display name of the From header is ours, whatever the sender's profile says (BUG-366)."""
    await _audit(sender_name=sender_name)

    assert provider.payload()["from"] == {"email": FROM_ADDRESS, "name": "ActualPrice"}


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (
            lambda request: httpx.Response(403, text=f"sender not verified, to {PROSPECT}"),
            "Email provider returned HTTP 403",
        ),
        (lambda request: httpx.Response(503), "Email provider returned HTTP 503"),
        (_timeout, "Email provider timed out"),
    ],
    ids=["403", "503", "timeout"],
)
async def test_audit_failure_is_an_audit_result_with_a_fixed_text(provider, logs, answer, error):
    provider.answer = answer

    result = await _audit()

    assert result == AuditEmailResult(success=False, error=error)
    logged = logs()
    for secret in (PROSPECT, API_KEY, NOTE, "sender not verified"):
        assert secret not in logged


async def test_audit_not_configured_sends_nothing(not_configured):
    assert AuditEmailService().is_configured is False

    result = await _audit()

    assert result == AuditEmailResult(success=False, error="Email is not configured")
    assert not_configured.requests == []


async def test_audit_success_logs_neither_the_address_nor_the_note(provider, logs):
    result = await _audit()

    assert result.success is True
    logged = logs()
    assert "msg-1" in logged
    for secret in (PROSPECT, API_KEY, NOTE, "Cool Store"):
        assert secret not in logged

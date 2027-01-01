"""
services/notification/sendgrid_client.py: the one way e-mail leaves the application (BUG-353).

EmailService (alert e-mails) and AuditEmailService ("Share via Email") imported the `sendgrid`
package, which neither requirements file lists: in any image built from them both answered
"Failed to initialize SendGrid client" and sent nothing. Both now send through this module,
which calls SendGrid's v3 Mail Send API with httpx (already a dependency), as core/alerting.py
does. No new dependency.

Checked here with an httpx.MockTransport in place of the network (sendgrid_client._TRANSPORT):
the request (URL, auth, JSON), each kind of answer (2xx, 4xx, 5xx, a redirect), a timeout, an
unreachable provider, an unexpected error, no configuration, a bad recipient, header text kept
on one line, and that neither the API key nor an address nor a message body reaches the logs
or the error text. No network, no e-mail.
"""

import base64
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from services.notification import sendgrid_client

API_KEY = "SG.test-key-never-real"
FROM_ADDRESS = "alerts@actualprice.test"
RECIPIENT = "merchant@example.com"
SUBJECT = "Price alert for Desk Lamp"
TEXT = "Plain body: Desk Lamp is now 12% below the market"
HTML = "<p>HTML body: Desk Lamp is now 12% below the market</p>"
PROVIDER_BODY = f'{{"errors": [{{"message": "rejected {RECIPIENT}", "field": "personalizations"}}]}}'

# What must never be logged or handed back as error text.
SECRETS = (API_KEY, RECIPIENT, SUBJECT, TEXT, HTML, "Desk Lamp", "rejected")


@pytest.fixture
def configured(monkeypatch):
    """SendGrid configured: an API key and a From address (no real values)."""
    fake = SimpleNamespace(SENDGRID_API_KEY=API_KEY, SENDGRID_FROM_EMAIL=FROM_ADDRESS)
    monkeypatch.setattr(sendgrid_client, "settings", fake)
    return fake


class Provider:
    """Stands in for SendGrid's API: records each request and answers as told (202 by default)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answer = lambda request: httpx.Response(202, headers={"X-Message-Id": "msg-123"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)

    def payload(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


@pytest.fixture
def provider(monkeypatch):
    provider = Provider()
    monkeypatch.setattr(sendgrid_client, "_TRANSPORT", httpx.MockTransport(provider))
    return provider


@pytest.fixture
def logs(caplog, capfd):
    """Everything logged or printed while the test runs: text() as one text, records() the log records."""
    caplog.set_level(logging.DEBUG)

    def text() -> str:
        out, err = capfd.readouterr()
        return "\n".join([caplog.text, out, err, *(repr(record.args) for record in caplog.records)])

    # caplog.records is the list of the phase that reads it: read it during the test, not now.
    return SimpleNamespace(text=text, records=lambda: caplog.records)


async def _send(**changes) -> sendgrid_client.SendResult:
    arguments = {"to": RECIPIENT, "subject": SUBJECT, "text": TEXT, "html": HTML, **changes}
    return await sendgrid_client.send_mail(**arguments)


def _assert_nothing_secret_in(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked"


# ---------------------------------------------------------------------------
# The module
# ---------------------------------------------------------------------------


def test_the_v3_api_over_https_and_the_network_by_default():
    assert sendgrid_client.SENDGRID_SEND_URL == "https://api.sendgrid.com/v3/mail/send"
    assert sendgrid_client._TRANSPORT is None  # production: httpx's own transport


@pytest.mark.parametrize(
    ("api_key", "from_address", "expected"),
    [
        (API_KEY, FROM_ADDRESS, True),
        (None, FROM_ADDRESS, False),
        ("", FROM_ADDRESS, False),
        (API_KEY, None, False),
        (API_KEY, "", False),
        ("   ", FROM_ADDRESS, False),
        (API_KEY, " \t", False),
        # Not text: a test's MagicMock settings, say. Taken for configured, it would reach the network.
        (MagicMock(), MagicMock(), False),
    ],
    ids=["both", "no key", "empty key", "no From", "empty From", "blank key", "blank From", "not text"],
)
def test_is_configured_needs_a_key_and_a_from_address(monkeypatch, api_key, from_address, expected):
    monkeypatch.setattr(
        sendgrid_client, "settings", SimpleNamespace(SENDGRID_API_KEY=api_key, SENDGRID_FROM_EMAIL=from_address)
    )

    assert sendgrid_client.is_configured() is expected


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


async def test_success_posts_the_message_to_the_v3_api_with_the_key(configured, provider):
    result = await _send()

    assert result == sendgrid_client.SendResult(success=True, message_id="msg-123", status_code=202)
    assert len(provider.requests) == 1
    request = provider.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.sendgrid.com/v3/mail/send"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert request.headers["Content-Type"] == "application/json"

    payload = provider.payload()
    assert payload["personalizations"] == [{"to": [{"email": RECIPIENT}]}]
    assert payload["from"] == {"email": FROM_ADDRESS, "name": "ActualPrice"}
    assert payload["subject"] == SUBJECT
    # SendGrid requires text/plain before text/html.
    assert payload["content"] == [{"type": "text/plain", "value": TEXT}, {"type": "text/html", "value": HTML}]
    assert "reply_to" not in payload
    assert "attachments" not in payload


async def test_text_only_message_has_one_part(configured, provider):
    await _send(html=None)

    assert provider.payload()["content"] == [{"type": "text/plain", "value": TEXT}]


async def test_attachments_go_base64_encoded_with_their_name_and_type(configured, provider):
    pdf = b"%PDF-1.4 \x00\xff binary content"

    await _send(
        attachments=[sendgrid_client.MailAttachment(filename="audit.pdf", content=pdf, mime_type="application/pdf")]
    )

    [attachment] = provider.payload()["attachments"]
    assert base64.b64decode(attachment["content"]) == pdf
    assert attachment == {
        "content": attachment["content"],
        "filename": "audit.pdf",
        "type": "application/pdf",
        "disposition": "attachment",
    }


async def test_reply_to_and_categories_are_passed_on(configured, provider):
    await _send(reply_to="owner@example.com", categories=["alert"])

    payload = provider.payload()
    assert payload["reply_to"] == {"email": "owner@example.com"}
    assert payload["categories"] == ["alert"]


async def test_tracking_is_off_unless_asked_for(configured, provider):
    await _send()
    await _send(disable_tracking=False)

    assert provider.payload(0)["tracking_settings"] == {
        "click_tracking": {"enable": False, "enable_text": False},
        "open_tracking": {"enable": False},
    }
    assert "tracking_settings" not in provider.payload(1)


async def test_redirects_are_not_followed(configured, provider):
    provider.answer = lambda request: httpx.Response(302, headers={"Location": "https://elsewhere.example/"})

    result = await _send()

    assert len(provider.requests) == 1
    assert result == sendgrid_client.SendResult(
        success=False, error="Email provider returned HTTP 302", status_code=302
    )


# ---------------------------------------------------------------------------
# Header text: one line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("from_name", "expected"),
    [
        ("ActualPrice Alerts", "ActualPrice Alerts"),
        ("Mallory\r\nBcc: victim@example.com", "Mallory Bcc: victim@example.com"),
        ("Pat\N{LINE SEPARATOR}Merchant\x00", "Pat Merchant"),
        ("  \t ", "ActualPrice"),  # nothing left: the default name
        ("N" * 100, "N" * 64),
    ],
    ids=["ordinary", "CRLF", "U+2028 and NUL", "blank", "too long"],
)
async def test_from_name_is_one_line_of_at_most_64_characters(configured, provider, from_name, expected):
    await _send(from_name=from_name)

    assert provider.payload()["from"]["name"] == expected


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Alert\r\nBcc: victim@example.com", "Alert Bcc: victim@example.com"),
        ("Alert\N{PARAGRAPH SEPARATOR}second\x85third", "Alert second third"),
        ("Alert\ton  two   spaces", "Alert on two spaces"),
    ],
    ids=["CRLF", "U+2029 and NEL", "tabs and runs of spaces"],
)
async def test_subject_is_one_line(configured, provider, subject, expected):
    await _send(subject=subject)

    assert provider.payload()["subject"] == expected


# ---------------------------------------------------------------------------
# The answers
# ---------------------------------------------------------------------------


async def test_success_without_a_message_id(configured, provider):
    provider.answer = lambda request: httpx.Response(202)

    result = await _send()

    assert result == sendgrid_client.SendResult(success=True, message_id=None, status_code=202)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 429, 500, 502, 503, 504])
async def test_an_error_answer_is_a_failure_that_names_the_status_only(configured, provider, logs, status):
    provider.answer = lambda request: httpx.Response(status, text=PROVIDER_BODY)

    result = await _send()

    assert result == sendgrid_client.SendResult(
        success=False,
        error=f"Email provider returned HTTP {status}",
        status_code=status,
        may_have_gone_out=status in (502, 504),  # a gateway between: SendGrid may have it
    )
    logged = logs.text()
    assert f"HTTP {status}" in logged  # the failure is logged ...
    _assert_nothing_secret_in(logged)  # ... without the provider's body, the address or the key
    assert [record.levelno for record in logs.records() if record.name == sendgrid_client.__name__] == [logging.WARNING]


@pytest.mark.parametrize(
    ("exception", "may_have_gone_out"),
    [(httpx.ReadTimeout, True), (httpx.WriteTimeout, True), (httpx.ConnectTimeout, False), (httpx.PoolTimeout, False)],
)
async def test_a_timeout_is_a_failure_and_does_not_raise(configured, provider, logs, exception, may_have_gone_out):
    def answer(request):
        raise exception(f"timed out sending to {RECIPIENT}", request=request)

    provider.answer = answer

    result = await _send()

    assert result == sendgrid_client.SendResult(
        success=False, error="Email provider timed out", may_have_gone_out=may_have_gone_out
    )
    logged = logs.text()
    assert exception.__name__ in logged
    _assert_nothing_secret_in(logged)


@pytest.mark.parametrize(
    ("exception", "may_have_gone_out"),
    [(httpx.ConnectError, False), (httpx.ReadError, True), (httpx.RemoteProtocolError, True)],
)
async def test_an_unreachable_provider_is_a_failure_and_does_not_raise(
    configured, provider, logs, exception, may_have_gone_out
):
    def answer(request):
        raise exception(f"cannot reach the provider for {RECIPIENT}", request=request)

    provider.answer = answer

    result = await _send()

    assert result == sendgrid_client.SendResult(
        success=False, error="Email provider unreachable", may_have_gone_out=may_have_gone_out
    )
    logged = logs.text()
    assert exception.__name__ in logged
    _assert_nothing_secret_in(logged)


async def test_an_unexpected_error_is_a_failure_and_does_not_raise(configured, provider, logs):
    def answer(request):
        raise RuntimeError(f"something odd with {RECIPIENT} and {API_KEY}")

    provider.answer = answer

    result = await _send()

    assert result == sendgrid_client.SendResult(success=False, error="Email could not be sent", may_have_gone_out=True)
    logged = logs.text()
    assert "RuntimeError" in logged
    _assert_nothing_secret_in(logged)


# ---------------------------------------------------------------------------
# Nothing is sent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("api_key", "from_address"),
    [(None, FROM_ADDRESS), ("", FROM_ADDRESS), (API_KEY, None), (API_KEY, ""), (None, None)],
    ids=["no key", "empty key", "no From", "empty From", "nothing"],
)
async def test_not_configured_sends_nothing(monkeypatch, provider, api_key, from_address):
    monkeypatch.setattr(
        sendgrid_client, "settings", SimpleNamespace(SENDGRID_API_KEY=api_key, SENDGRID_FROM_EMAIL=from_address)
    )

    result = await _send()

    assert result == sendgrid_client.SendResult(success=False, error="Email is not configured")
    assert provider.requests == []


@pytest.mark.parametrize(
    "to",
    [
        "",
        "   ",
        "merchant",
        f"{RECIPIENT}, other@example.com",
        f"{RECIPIENT},other@example.com",
        f"{RECIPIENT};other@example.com",
        f"Pat <{RECIPIENT}>",
        f"{RECIPIENT}\r\nBcc: victim@example.com",
        "a b@example.com",
        "@example.com",
        "merchant@",
        f"merchant@{RECIPIENT}",
        None,  # e.g. an alert configuration without an address
    ],
    ids=[
        "empty",
        "blank",
        "no @",
        "two addresses",
        "comma",
        "semicolon",
        "display name",
        "CRLF",
        "space",
        "no local part",
        "no domain",
        "two @",
        "none",
    ],
)
async def test_anything_but_one_plain_address_sends_nothing(configured, provider, logs, to):
    result = await _send(to=to)

    assert result == sendgrid_client.SendResult(success=False, error="Invalid recipient address")
    assert provider.requests == []
    _assert_nothing_secret_in(logs.text())


async def test_surrounding_white_space_of_the_address_is_dropped(configured, provider):
    result = await _send(to=f"  {RECIPIENT}  ")

    assert result.success is True
    assert provider.payload()["personalizations"] == [{"to": [{"email": RECIPIENT}]}]


# ---------------------------------------------------------------------------
# Logs and error text on success
# ---------------------------------------------------------------------------


async def test_success_logs_nothing_secret(configured, provider, logs):
    result = await _send(reply_to="owner@example.com")

    assert result.success is True
    logged = logs.text()
    _assert_nothing_secret_in(logged)
    assert "owner@example.com" not in logged

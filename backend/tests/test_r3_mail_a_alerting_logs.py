"""
core/alerting.py send_email_alert, the operations e-mail alert (2026-12-11): its log lines no
longer carry an e-mail address, SendGrid's answer or an exception's text.

It logged the recipient when a mail went out (to=recipient: settings.ALERT_EMAIL or the
to_email given), SendGrid's response body when SendGrid refused it (that body can quote the
addresses it was sent), and an exception's text when sending failed. The project rule: never log
an e-mail address, a token or an API key. Now the success line keeps the subject, the refusal
line the HTTP status, and the exception line the exception's class name. What it sends and what
it returns are unchanged.

core/alerting.py is loaded from its file on the stand-in core.config and core.logging of
tests/conftest.py. Its logger is replaced by a recorder, and httpx by one whose AsyncClient
always uses an httpx.MockTransport. No network, no e-mail.
"""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ALERTING_PY = Path(__file__).resolve().parents[1] / "core" / "alerting.py"

API_KEY = "SG.test-key-never-real"
FROM_ADDRESS = "alerts@actualprice.test"
OPS_ADDRESS = "ops-team@example.com"
OTHER_ADDRESS = "someone-else@example.com"
SUBJECT = "Database Error"


class LogRecorder:
    """Stands in for the module's structlog logger: keeps every call."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, level):
        def log(event, *args, **kwargs):
            self.calls.append((level, str(event), args, kwargs))

        return log

    def text(self) -> str:
        return "\n".join(repr(call) for call in self.calls)


class Provider:
    """Stands in for SendGrid's API: records each request and answers as told (202 by default)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answer = lambda request: httpx.Response(202)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)


class _Httpx:
    """httpx as core/alerting.py sees it: every AsyncClient goes through the given transport."""

    def __init__(self, transport: httpx.AsyncBaseTransport):
        self._transport = transport

    def AsyncClient(self, *args, **kwargs):  # httpx's own name
        return httpx.AsyncClient(*args, transport=self._transport, **kwargs)

    def __getattr__(self, name):
        return getattr(httpx, name)


@pytest.fixture
def alerting(mock_core_config):
    settings = mock_core_config.settings
    settings.SENDGRID_API_KEY = API_KEY
    settings.SENDGRID_FROM_EMAIL = FROM_ADDRESS
    settings.ALERT_EMAIL = OPS_ADDRESS
    settings.ENVIRONMENT = "test"
    settings.APP_NAME = "ActualPrice"

    spec = importlib.util.spec_from_file_location("r3_mail_a_core_alerting", ALERTING_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # a module of its own, not core.alerting: nothing to restore

    provider = Provider()
    module.httpx = _Httpx(httpx.MockTransport(provider))
    module.logger = LogRecorder()
    return SimpleNamespace(module=module, provider=provider, logs=module.logger, settings=settings)


async def _send(alerting, **changes) -> bool:
    return await alerting.module.send_email_alert(**{"subject": SUBJECT, "message": "It failed", **changes})


def _assert_no_secret_in(text: str) -> None:
    for secret in (OPS_ADDRESS, OTHER_ADDRESS, FROM_ADDRESS, API_KEY):
        assert secret not in text, f"{secret!r} logged"


# ---------------------------------------------------------------------------
# What is logged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("to_email", "recipient"), [(None, OPS_ADDRESS), (OTHER_ADDRESS, OTHER_ADDRESS)])
async def test_a_sent_alert_is_logged_with_its_subject_and_without_the_address(alerting, to_email, recipient):
    sent = await _send(alerting, to_email=to_email)

    assert sent is True
    [request] = alerting.provider.requests
    assert json.loads(request.content)["personalizations"] == [{"to": [{"email": recipient}]}]
    [(level, event, _args, fields)] = alerting.logs.calls
    assert (level, event) == ("info", "Email alert sent")
    assert fields["subject"] == SUBJECT
    _assert_no_secret_in(alerting.logs.text())


@pytest.mark.parametrize("status", [400, 401, 403, 413, 429, 500, 503])
async def test_a_refused_alert_logs_the_status_and_not_sendgrids_answer(alerting, status):
    answer = {
        "errors": [
            {"message": f"The from address {FROM_ADDRESS} may not send to {OPS_ADDRESS}", "field": "from"},
        ]
    }
    alerting.provider.answer = lambda request: httpx.Response(status, json=answer)

    sent = await _send(alerting)

    assert sent is False
    [(level, event, _args, fields)] = alerting.logs.calls
    assert (level, event) == ("error", "Email alert failed")
    assert fields["status_code"] == status
    logged = alerting.logs.text()
    assert "may not send to" not in logged  # nothing of SendGrid's answer
    _assert_no_secret_in(logged)


def _connect_error(request):
    raise httpx.ConnectError(f"could not reach SendGrid for {OPS_ADDRESS}", request=request)


def _timeout(request):
    raise httpx.ReadTimeout(f"timed out sending to {OPS_ADDRESS}", request=request)


def _unexpected(request):
    raise RuntimeError(f"failed sending to {OPS_ADDRESS} with {API_KEY}")


@pytest.mark.parametrize(
    ("answer", "error_type"),
    [(_connect_error, "ConnectError"), (_timeout, "ReadTimeout"), (_unexpected, "RuntimeError")],
    ids=["connect error", "timeout", "unexpected"],
)
async def test_an_alert_that_fails_with_an_exception_logs_its_class_and_not_its_text(alerting, answer, error_type):
    alerting.provider.answer = answer

    sent = await _send(alerting)

    assert sent is False
    [(level, event, _args, fields)] = alerting.logs.calls
    assert (level, event) == ("error", "Failed to send email alert")
    assert fields["error_type"] == error_type
    logged = alerting.logs.text()
    assert "sending to" not in logged and "could not reach" not in logged  # nothing of the exception's text
    _assert_no_secret_in(logged)


# ---------------------------------------------------------------------------
# What is sent and returned: unchanged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [200, 202])
async def test_the_alert_sent_is_unchanged(alerting, status):
    alerting.provider.answer = lambda request: httpx.Response(status)

    sent = await _send(alerting, severity=alerting.module.AlertSeverity.CRITICAL)

    assert sent is True
    [request] = alerting.provider.requests
    assert str(request.url) == "https://api.sendgrid.com/v3/mail/send"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert json.loads(request.content) == {
        "personalizations": [{"to": [{"email": OPS_ADDRESS}]}],
        "from": {"email": FROM_ADDRESS},
        "subject": f"\N{FIRE} [CRITICAL] {SUBJECT}",
        "content": [{"type": "text/plain", "value": "It failed\n\n---\nEnvironment: test\nApp: ActualPrice"}],
    }


@pytest.mark.parametrize("missing", ["SENDGRID_API_KEY", "ALERT_EMAIL", "SENDGRID_FROM_EMAIL"])
async def test_nothing_is_sent_without_the_configuration(alerting, missing):
    setattr(alerting.settings, missing, None)

    sent = await _send(alerting)

    assert sent is False
    assert alerting.provider.requests == []
    _assert_no_secret_in(alerting.logs.text())

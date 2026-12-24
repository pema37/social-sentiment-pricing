"""
core/alerting.py, the operations alerts by Slack and e-mail (round 3d, step misc, 2026-12-23).

  * The alert e-mail goes out through services/notification/sendgrid_client.py, the one way
    e-mail leaves the application (what BUG-588 left; docs finding F13). send_email_alert() had
    an httpx call to SendGrid of its own, without the client's checks of the address and the
    header text. What it returns, and the lines it logs, are what they were.
  * A Slack alert that fails is logged by its HTTP status or its exception's type. The line had
    the exception's text, which can name the address the alert was sent to, and with a Slack
    webhook the address is the secret; a refusal's line had the text of Slack's answer.

core/alerting.py is loaded from its file on the stand-in core.config and core.logging of
tests/conftest.py, with a recorder for its logger. The SendGrid client is a stand-in that
records what it is asked to send (tests/test_r3_mail_a_alerting_logs.py has the real client on
a mocked transport); Slack is an httpx.MockTransport. No network, no message.
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from services.notification import sendgrid_client
from tests.test_r3_mail_a_alerting_logs import LogRecorder, Provider

ALERTING_PY = Path(__file__).resolve().parents[1] / "core" / "alerting.py"

OPS_ADDRESS = "ops-team@example.com"
OTHER_ADDRESS = "someone-else@example.com"
SUBJECT = "Celery worker restarted"
WEBHOOK_SECRET = "B0SECRET/xoxSecretPartOfTheAddress"
WEBHOOK = f"https://hooks.slack.test/services/T0TEAM/{WEBHOOK_SECRET}"


class _Httpx:
    """httpx as core/alerting.py sees it: every AsyncClient goes through the given transport."""

    def __init__(self, transport: httpx.AsyncBaseTransport):
        self._transport = transport

    def AsyncClient(self, *args, **kwargs):  # httpx's own name
        return httpx.AsyncClient(*args, transport=self._transport, **kwargs)

    def __getattr__(self, name):
        return getattr(httpx, name)


class Client:
    """Stands in for sendgrid_client.send_mail: records what it is asked to send, and answers as told."""

    def __init__(self):
        self.asked: list[dict] = []
        self.answer = sendgrid_client.SendResult(success=True, message_id="msg-1", status_code=202)

    async def send_mail(self, **message):
        self.asked.append(message)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def alerting(mock_core_config, monkeypatch):
    settings = mock_core_config.settings
    settings.SENDGRID_API_KEY = "SG.test-key-never-real"
    settings.SENDGRID_FROM_EMAIL = "alerts@actualprice.test"
    settings.ALERT_EMAIL = OPS_ADDRESS
    settings.SLACK_WEBHOOK_URL = WEBHOOK
    settings.ENVIRONMENT = "test"
    settings.APP_NAME = "ActualPrice"

    spec = importlib.util.spec_from_file_location("r3b_misc_core_alerting", ALERTING_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # a module of its own, not core.alerting: nothing to restore

    slack, client = Provider(), Client()
    slack.answer = lambda request: httpx.Response(200, text="ok")
    module.httpx = _Httpx(httpx.MockTransport(slack))
    module.logger = LogRecorder()
    monkeypatch.setattr(sendgrid_client, "send_mail", client.send_mail)
    return SimpleNamespace(module=module, slack=slack, client=client, logs=module.logger, settings=settings)


# ---------------------------------------------------------------------------
# E-mail: through the shared client
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("to_email", "recipient"), [(None, OPS_ADDRESS), (OTHER_ADDRESS, OTHER_ADDRESS)])
async def test_the_alert_e_mail_goes_through_the_shared_client(alerting, to_email, recipient):
    sent = await alerting.module.send_email_alert(
        SUBJECT, "It took no job for 20 minutes.", alerting.module.AlertSeverity.ERROR, to_email=to_email
    )

    assert sent is True
    assert alerting.client.asked == [
        {
            "to": recipient,
            "subject": f"\N{POLICE CARS REVOLVING LIGHT} [ERROR] {SUBJECT}",
            "text": "It took no job for 20 minutes.\n\n---\nEnvironment: test\nApp: ActualPrice",
        }
    ]
    assert alerting.slack.requests == []  # core/alerting.py sends no request of its own for it


REFUSED = sendgrid_client.SendResult(success=False, error="Email provider returned HTTP 403", status_code=403)


def _not_sent(error: str) -> sendgrid_client.SendResult:
    return sendgrid_client.SendResult(success=False, error=error)


@pytest.mark.parametrize(
    ("answer", "sent", "line"),
    [
        pytest.param(None, True, ("info", "Email alert sent", {"subject": SUBJECT}), id="sent"),
        pytest.param(REFUSED, False, ("error", "Email alert failed", {"status_code": 403}), id="refused"),
        *(
            pytest.param(
                _not_sent(error), False, ("error", "Failed to send email alert", {"error": error}), id=error.lower()
            )
            for error in (
                sendgrid_client.TIMED_OUT,
                sendgrid_client.UNREACHABLE,
                sendgrid_client.NOT_SENT,
                sendgrid_client.INVALID_RECIPIENT,
                sendgrid_client.NOT_CONFIGURED,
            )
        ),
        pytest.param(
            RuntimeError(f"failed sending to {OPS_ADDRESS}"),
            False,
            ("error", "Failed to send email alert", {"error_type": "RuntimeError"}),
            id="a client that raises",
        ),
    ],
)
async def test_what_became_of_the_mail_is_returned_and_logged(alerting, answer, sent, line):
    if answer is not None:
        alerting.client.answer = answer

    assert await alerting.module.send_email_alert(SUBJECT, "It failed") is sent

    assert len(alerting.client.asked) == 1
    [(level, event, _args, fields)] = alerting.logs.calls
    assert (level, event, fields) == line
    assert OPS_ADDRESS not in alerting.logs.text()


async def test_a_client_that_cannot_be_loaded_is_a_mail_not_sent(alerting, monkeypatch):
    """The client is imported when a mail goes out; whoever sends an alert does not wait on an exception."""
    monkeypatch.setitem(sys.modules, "services.notification", None)

    assert await alerting.module.send_email_alert(SUBJECT, "It failed") is False

    [(level, event, _args, fields)] = alerting.logs.calls
    assert (level, event) == ("error", "Failed to send email alert")
    assert fields["error_type"] in ("ImportError", "ModuleNotFoundError")


@pytest.mark.parametrize("missing", ["SENDGRID_API_KEY", "ALERT_EMAIL", "SENDGRID_FROM_EMAIL"])
async def test_without_the_configuration_the_client_is_not_asked(alerting, missing):
    setattr(alerting.settings, missing, None)

    assert await alerting.module.send_email_alert(SUBJECT, "It failed") is False

    assert alerting.client.asked == []
    assert [level for level, *_ in alerting.logs.calls] == ["debug"]


# ---------------------------------------------------------------------------
# Slack: the address of the webhook is a secret
# ---------------------------------------------------------------------------


def _assert_nothing_of_the_webhook_in(text: str) -> None:
    for part in (WEBHOOK, WEBHOOK_SECRET, "hooks.slack.test"):
        assert part not in text, f"{part!r} logged"


def _connect_error(request):
    raise httpx.ConnectError(f"All connection attempts to {request.url} failed", request=request)


def _timeout(request):
    raise httpx.ReadTimeout(f"POST {request.url} timed out", request=request)


def _unexpected(request):
    raise RuntimeError(f"cannot reach {request.url}")


@pytest.mark.parametrize(
    ("answer", "error_type"),
    [(_connect_error, "ConnectError"), (_timeout, "ReadTimeout"), (_unexpected, "RuntimeError")],
    ids=["connect error", "timeout", "unexpected"],
)
async def test_a_slack_alert_that_fails_logs_its_exceptions_type_only(alerting, answer, error_type):
    alerting.slack.answer = answer

    assert await alerting.module.send_slack_alert("Database Error", "It failed") is False

    [(level, event, _args, fields)] = alerting.logs.calls
    assert (level, event, fields) == ("error", "Failed to send Slack alert", {"error_type": error_type})
    _assert_nothing_of_the_webhook_in(alerting.logs.text())


@pytest.mark.parametrize("status", [400, 403, 404, 410, 429, 500])
async def test_a_slack_alert_that_is_refused_logs_the_status_only(alerting, status):
    alerting.slack.answer = lambda request: httpx.Response(status, text=f"invalid_token for {request.url}")

    assert await alerting.module.send_slack_alert("Database Error", "It failed") is False

    [(level, event, _args, fields)] = alerting.logs.calls
    assert (level, event, fields) == ("error", "Slack alert failed", {"status_code": status})
    _assert_nothing_of_the_webhook_in(alerting.logs.text())


async def test_a_slack_alert_that_goes_out_is_as_before(alerting):
    sent = await alerting.module.send_slack_alert(
        "Database Error", "It failed", alerting.module.AlertSeverity.CRITICAL, fields={"Path": "/api/v1/products"}
    )

    assert sent is True
    [request] = alerting.slack.requests
    assert str(request.url) == WEBHOOK
    [attachment] = json.loads(request.content)["attachments"]
    assert attachment["title"] == "\N{FIRE} Database Error"
    assert attachment["text"] == "It failed"
    assert attachment["fields"] == [{"title": "Path", "value": "/api/v1/products", "short": True}]
    [(level, event, _args, fields)] = alerting.logs.calls
    assert (level, event, fields) == ("info", "Slack alert sent", {"title": "Database Error", "severity": "critical"})
    _assert_nothing_of_the_webhook_in(alerting.logs.text())


async def test_an_alert_reports_what_became_of_it_on_each_channel(alerting):
    alerting.client.answer = REFUSED

    results = await alerting.module.send_alert("Database Error", "It failed", alerting.module.AlertSeverity.CRITICAL)

    assert results == {"slack": True, "email": False}

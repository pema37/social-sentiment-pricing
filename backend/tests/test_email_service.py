"""
Tests for services/notification/email_service.py

EmailService — EmailResult dataclass, configuration checks, send_alert_email,
HTML/plain text builders.

Updated 2026-12-11 (BUG-353): the service no longer uses the `sendgrid` package (never a
dependency, so it never sent anything); it sends through SendGrid's v3 HTTP API with httpx
(services/notification/sendgrid_client.py). The tests of its SendGrid client object
(_client, _get_client), of the API key it held and of the exception text it returned as the
error are replaced by tests of the same cases through an httpx.MockTransport. The footer names
the product, ActualPrice. No network, no e-mail.
"""

import sys
from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

# ── Import isolation ──────────────────────────────────────────────
_saved = {}
_to_mock = ["core.config"]

for _m in _to_mock:
    _saved[_m] = sys.modules.get(_m)

# Fake settings
_settings = MagicMock()
_settings.SENDGRID_API_KEY = "SG.fake-key"
_settings.SENDGRID_FROM_EMAIL = "alerts@actualprice.com"

_config_mod = MagicMock()
_config_mod.settings = _settings
sys.modules["core.config"] = _config_mod

from services.notification import sendgrid_client
from services.notification.email_service import EmailResult, EmailService

# ── Restore ──────────────────────────────────────────────────────
for _m in _to_mock:
    if _saved[_m] is None:
        sys.modules.pop(_m, None)
    else:
        sys.modules[_m] = _saved[_m]
del _m, _saved

CLIENT_MOD = "services.notification.sendgrid_client"


def _configured(api_key="SG.test", from_email="from@test.com"):
    """SendGrid's settings as the client reads them."""
    return patch(f"{CLIENT_MOD}.settings", SimpleNamespace(SENDGRID_API_KEY=api_key, SENDGRID_FROM_EMAIL=from_email))


@pytest.fixture
def answer(monkeypatch):
    """
    SendGrid's API replaced: answer(...) sets what it answers (a status and headers, or an
    exception to raise). Returns the list of requests it received.
    """
    requests = []
    state = {"status": 202, "headers": {"X-Message-Id": "msg-abc"}, "raise": None}

    def handler(request):
        requests.append(request)
        if state["raise"] is not None:
            raise state["raise"]
        return httpx.Response(state["status"], headers=state["headers"])

    monkeypatch.setattr(sendgrid_client, "_TRANSPORT", httpx.MockTransport(handler))

    def set_answer(status=202, headers=None, raises=None):
        state.update({"status": status, "headers": headers or {}, "raise": raises})
        return requests

    return set_answer


# ──────────────────────────────────────────────
# EmailResult dataclass
# ──────────────────────────────────────────────
class TestEmailResult:
    def test_success_result(self):
        r = EmailResult(success=True, message_id="msg-123")
        assert r.success is True
        assert r.message_id == "msg-123"
        assert r.error is None

    def test_failure_result(self):
        r = EmailResult(success=False, error="SendGrid down")
        assert r.success is False
        assert r.error == "SendGrid down"
        assert r.message_id is None

    def test_defaults(self):
        r = EmailResult(success=True)
        assert r.message_id is None
        assert r.error is None

    def test_field_count(self):
        assert len(fields(EmailResult)) == 3

    def test_all_fields_set(self):
        r = EmailResult(success=False, message_id="m-1", error="err")
        assert r.success is False
        assert r.message_id == "m-1"
        assert r.error == "err"


# ──────────────────────────────────────────────
# EmailService — init
# ──────────────────────────────────────────────
class TestEmailServiceInit:
    def test_holds_no_api_key(self):
        with _configured(api_key="key-123"):
            svc = EmailService()
            assert "key-123" not in repr(vars(svc))
            assert not hasattr(svc, "api_key")

    def test_has_no_sendgrid_client(self):
        svc = EmailService()
        assert not hasattr(svc, "_client")
        assert not hasattr(svc, "_get_client")


# ──────────────────────────────────────────────
# EmailService — is_configured
# ──────────────────────────────────────────────
class TestIsConfigured:
    def test_true_when_both_set(self):
        with _configured(api_key="key", from_email="from@test.com"):
            assert EmailService().is_configured is True

    def test_false_when_no_api_key(self):
        with _configured(api_key="", from_email="from@test.com"):
            assert EmailService().is_configured is False

    def test_false_when_no_from_email(self):
        with _configured(api_key="key", from_email=""):
            assert EmailService().is_configured is False

    def test_false_when_none_api_key(self):
        with _configured(api_key=None, from_email="from@test.com"):
            assert EmailService().is_configured is False

    def test_false_when_both_empty(self):
        with _configured(api_key="", from_email=""):
            assert EmailService().is_configured is False


# ──────────────────────────────────────────────
# EmailService — no sendgrid package (BUG-353)
# ──────────────────────────────────────────────
class TestNoSendgridPackage:
    @pytest.mark.asyncio
    async def test_sends_without_the_sendgrid_package(self, answer, monkeypatch):
        monkeypatch.setitem(sys.modules, "sendgrid", None)  # `import sendgrid` raises ImportError
        requests = answer(202, {"X-Message-Id": "msg-1"})

        with _configured():
            result = await EmailService().send_alert_email(
                to_email="user@test.com", subject="S", alert_title="T", alert_message="M"
            )

        assert result == EmailResult(success=True, message_id="msg-1")
        assert len(requests) == 1


# ──────────────────────────────────────────────
# EmailService — send_alert_email
# ──────────────────────────────────────────────
class TestSendAlertEmail:
    async def _send(self, **changes):
        arguments = {"to_email": "u@t.com", "subject": "S", "alert_title": "T", "alert_message": "M", **changes}
        with _configured():
            return await EmailService().send_alert_email(**arguments)

    @pytest.mark.asyncio
    async def test_not_configured_returns_failure(self, answer):
        requests = answer()
        with _configured(api_key="", from_email=""):
            result = await EmailService().send_alert_email(
                to_email="user@test.com",
                subject="Test",
                alert_title="Alert",
                alert_message="Message",
            )
        assert result.success is False
        assert "not configured" in result.error
        assert requests == []

    @pytest.mark.asyncio
    async def test_unreachable_provider_returns_failure(self, answer):
        answer(raises=httpx.ConnectError("connection refused"))

        result = await self._send()

        assert result.success is False
        assert result.error == "Email provider unreachable"

    @pytest.mark.asyncio
    async def test_successful_send(self, answer):
        requests = answer(202, {"X-Message-Id": "msg-abc"})

        result = await self._send(
            to_email="user@test.com",
            subject="Price Alert",
            alert_title="Sentiment Drop",
            alert_message="Product X dropped",
        )

        assert result.success is True
        assert result.message_id == "msg-abc"
        assert len(requests) == 1
        assert str(requests[0].url) == "https://api.sendgrid.com/v3/mail/send"

    @pytest.mark.asyncio
    async def test_status_200_success(self, answer):
        answer(200, {"X-Message-Id": "msg-200"})

        result = await self._send()

        assert result.success is True

    @pytest.mark.asyncio
    async def test_status_201_success(self, answer):
        answer(201, {"X-Message-Id": "msg-201"})

        result = await self._send()

        assert result.success is True

    @pytest.mark.asyncio
    async def test_non_success_status_returns_failure(self, answer):
        answer(400)

        result = await self._send()

        assert result.success is False
        assert "400" in result.error

    @pytest.mark.asyncio
    async def test_exception_returns_failure_without_its_text(self, answer):
        # The error was f"Email send error: {e!s}": the exception's own text went to the caller.
        answer(raises=Exception("Network error"))

        result = await self._send()

        assert result.success is False
        assert "Network error" not in result.error
        assert result.error == "Email could not be sent"

    @pytest.mark.asyncio
    async def test_missing_message_id_header(self, answer):
        answer(202, {})  # No X-Message-Id

        result = await self._send()

        assert result.success is True
        assert result.message_id == "unknown"

    @pytest.mark.asyncio
    async def test_default_severity_is_medium(self, answer):
        requests = answer(202, {"X-Message-Id": "msg-1"})

        # Just verify it doesn't crash with default severity
        result = await self._send()

        assert result.success is True
        assert "MEDIUM PRIORITY" in requests[0].content.decode()


# ──────────────────────────────────────────────
# EmailService — _build_alert_html
# ──────────────────────────────────────────────
class TestBuildAlertHtml:
    def _make_service(self):
        return EmailService()

    def test_contains_title(self):
        svc = self._make_service()
        html = svc._build_alert_html("My Alert", "body", None, "medium")
        assert "My Alert" in html

    def test_contains_message(self):
        svc = self._make_service()
        html = svc._build_alert_html("Title", "Alert body text", None, "medium")
        assert "Alert body text" in html

    def test_contains_severity_label(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "high")
        assert "HIGH PRIORITY" in html

    def test_severity_color_low(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "low")
        assert "#6B7280" in html

    def test_severity_color_medium(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "medium")
        assert "#F59E0B" in html

    def test_severity_color_high(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "high")
        assert "#EF4444" in html

    def test_severity_color_critical(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "critical")
        assert "#DC2626" in html

    def test_unknown_severity_uses_default_gray(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "unknown")
        assert "#6B7280" in html

    def test_case_insensitive_severity(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "HIGH")
        assert "#EF4444" in html

    def test_with_alert_data(self):
        svc = self._make_service()
        data = {"product": "Widget", "change": "-25%"}
        html = svc._build_alert_html("T", "M", data, "medium")
        assert "product" in html
        assert "Widget" in html
        assert "change" in html
        assert "-25%" in html

    def test_without_alert_data(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "medium")
        assert "<table" not in html or "Details" not in html

    def test_contains_footer(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "medium")
        assert "This alert was generated by ActualPrice." in html
        assert "Social Sentiment Pricing" not in html

    def test_is_valid_html(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", None, "medium")
        assert "<!DOCTYPE html>" in html
        assert "</html>" in html

    def test_empty_alert_data_dict(self):
        svc = self._make_service()
        html = svc._build_alert_html("T", "M", {}, "medium")
        # Empty dict should produce empty data section
        assert isinstance(html, str)


# ──────────────────────────────────────────────
# EmailService — _build_alert_plain
# ──────────────────────────────────────────────
class TestBuildAlertPlain:
    def _make_service(self):
        return EmailService()

    def test_contains_title(self):
        svc = self._make_service()
        text = svc._build_alert_plain("My Alert", "body", None)
        assert "My Alert" in text

    def test_contains_message(self):
        svc = self._make_service()
        text = svc._build_alert_plain("T", "Alert body text", None)
        assert "Alert body text" in text

    def test_contains_footer(self):
        svc = self._make_service()
        text = svc._build_alert_plain("T", "M", None)
        assert "This alert was generated by ActualPrice." in text
        assert "Social Sentiment Pricing" not in text

    def test_with_alert_data(self):
        svc = self._make_service()
        data = {"product": "Widget", "change": "-25%"}
        text = svc._build_alert_plain("T", "M", data)
        assert "product: Widget" in text
        assert "change: -25%" in text
        assert "Details:" in text

    def test_without_alert_data(self):
        svc = self._make_service()
        text = svc._build_alert_plain("T", "M", None)
        assert "Details:" not in text

    def test_title_wrapped_in_equals(self):
        svc = self._make_service()
        text = svc._build_alert_plain("My Alert", "M", None)
        assert "=== My Alert ===" in text

    def test_separator_line(self):
        svc = self._make_service()
        text = svc._build_alert_plain("T", "M", None)
        assert "---" in text

    def test_returns_string(self):
        svc = self._make_service()
        text = svc._build_alert_plain("T", "M", None)
        assert isinstance(text, str)

    def test_empty_alert_data_dict(self):
        svc = self._make_service()
        text = svc._build_alert_plain("T", "M", {})
        # Empty dict — "Details:" header appears but no items
        assert isinstance(text, str)

    def test_multiple_data_items(self):
        svc = self._make_service()
        data = {"a": 1, "b": 2, "c": 3}
        text = svc._build_alert_plain("T", "M", data)
        assert "a: 1" in text
        assert "b: 2" in text
        assert "c: 3" in text

"""
The password-reset e-mail and its per-address quota (BUG-352).

POST /api/v1/auth/forgot-password signed a reset token and threw it away: no e-mail was ever
sent, so a user who had forgotten their password could not get back into the account. The link
now goes out by e-mail through services/notification/password_reset_email.py, on the one
SendGrid client (services/notification/sendgrid_client.py, BUG-353), and each address gets at
most three such e-mails in half an hour (core.rate_limit.reset_mail_quota_ok).

Checked here, with an httpx.MockTransport in place of the network (no e-mail is sent):

  * when a reset e-mail can be sent at all (reset_mail_available): SendGrid configured, and
    FRONTEND_URL an https URL of a deployed frontend (http and localhost in development only);
  * the message: one request, to the one address, a link to FRONTEND_URL/reset-password with the
    token quoted, how long it works, what to do when the reader did not ask, no click or open
    tracking (click tracking would send the link through SendGrid's redirect host);
  * nothing at all for no recipient;
  * a failure (an error answer, a timeout, the provider unreachable, anything unexpected) raises
    nothing and logs one warning, with neither the address nor the token nor the link: an
    exception raised in a background task reaches Sentry with its frames' local variables;
  * the quota: three in half an hour per address, kept under a keyed hash of the address (never the
    address itself), and no e-mail when its store cannot be reached.
"""

import hashlib
import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from slowapi import Limiter

from core import rate_limit
from services.notification import password_reset_email, sendgrid_client

API_KEY = "SG.test-key-never-real"
FROM_ADDRESS = "no-reply@actualprice.test"
FRONTEND_URL = "https://app.actualprice.test"
RECIPIENT = "forgetful.user@example.com"
# A reset token's shape (three base64url parts). Not a real token: none is needed here.
TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLW5vdC1yZWFs"
LINK = f"{FRONTEND_URL}/reset-password?token={TOKEN}"


@pytest.fixture
def settings(monkeypatch):
    """SendGrid configured and a deployed frontend (test values only), as both modules read them."""
    values = SimpleNamespace(
        SENDGRID_API_KEY=API_KEY,
        SENDGRID_FROM_EMAIL=FROM_ADDRESS,
        FRONTEND_URL=FRONTEND_URL,
        ENVIRONMENT="production",
    )
    monkeypatch.setattr(sendgrid_client, "settings", values)
    monkeypatch.setattr(password_reset_email, "settings", values)
    return values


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
    provider = Provider()
    monkeypatch.setattr(sendgrid_client, "_TRANSPORT", httpx.MockTransport(provider))
    return provider


@pytest.fixture
def logs(caplog, capfd):
    """Everything logged or printed while the test runs, as one text."""
    caplog.set_level(logging.DEBUG)

    def text() -> str:
        out, err = capfd.readouterr()
        return "\n".join([caplog.text, out, err, *(f"{record.args!r} {vars(record)!r}" for record in caplog.records)])

    return SimpleNamespace(text=text, records=lambda: caplog.records)


def _contents(payload: dict) -> dict[str, str]:
    return {part["type"]: part["value"] for part in payload["content"]}


def _assert_nothing_secret_in(text: str, *, token: str = TOKEN, recipient: str = RECIPIENT) -> None:
    for what, secret in {
        "the token": token,
        "the token's signature": token.rsplit(".", 1)[-1],
        "the address": recipient,
        "the link": "/reset-password?",
    }.items():
        assert secret not in text, f"{what} was logged"


# ---------------------------------------------------------------------------
# Can a reset e-mail be sent at all?
# ---------------------------------------------------------------------------


def test_available_with_sendgrid_configured_and_an_https_frontend(settings):
    assert password_reset_email.reset_mail_available() is True
    assert password_reset_email.frontend_base_url() == FRONTEND_URL


@pytest.mark.parametrize(
    "changes",
    [
        {"SENDGRID_API_KEY": None},
        {"SENDGRID_API_KEY": "  "},
        {"SENDGRID_FROM_EMAIL": None},
        {"SENDGRID_FROM_EMAIL": ""},
        {"FRONTEND_URL": "http://localhost:3000"},  # the default value of the setting
        {"FRONTEND_URL": "https://localhost:3000"},
        {"FRONTEND_URL": "https://127.0.0.1"},
        {"FRONTEND_URL": "https://[::1]:3000"},
        {"FRONTEND_URL": "https://app.localhost"},
        {"FRONTEND_URL": "http://app.actualprice.test"},  # the token would cross the network in clear
        {"FRONTEND_URL": "app.actualprice.test"},
        {"FRONTEND_URL": "javascript:alert(1)"},
        {"FRONTEND_URL": "https://"},
        {"FRONTEND_URL": "https://app.actualprice.test/?next=1"},
        {"FRONTEND_URL": "https://app.actualprice.test/#top"},
        {"FRONTEND_URL": "https://user:secret@app.actualprice.test"},
        {"FRONTEND_URL": "https://app.actualprice.test:99999"},
        {"FRONTEND_URL": ""},
        {"FRONTEND_URL": None},
    ],
    ids=lambda changes: next(f"{name}={value!r}" for name, value in changes.items()),
)
def test_not_available_without_sendgrid_or_a_usable_frontend_url(settings, changes):
    for name, value in changes.items():
        setattr(settings, name, value)

    assert password_reset_email.reset_mail_available() is False


def test_development_may_link_to_a_local_frontend(settings):
    settings.ENVIRONMENT = "development"
    settings.FRONTEND_URL = "http://localhost:3000/"

    assert password_reset_email.reset_mail_available() is True
    assert password_reset_email.frontend_base_url() == "http://localhost:3000"


def test_settings_that_are_not_text_are_not_usable(settings):
    """A test's MagicMock settings, say: taken for usable, it would reach the network."""
    settings.FRONTEND_URL = object()

    assert password_reset_email.reset_mail_available() is False


@pytest.mark.parametrize(
    ("frontend_url", "expected"),
    [
        (FRONTEND_URL, LINK),
        (f"{FRONTEND_URL}/", LINK),  # no "//" before the path
        ("https://actualprice.test/app/", f"https://actualprice.test/app/reset-password?token={TOKEN}"),
    ],
    ids=["bare", "trailing slash", "under a path"],
)
def test_the_link_points_at_the_reset_page_of_the_frontend(settings, frontend_url, expected):
    settings.FRONTEND_URL = frontend_url

    assert password_reset_email.build_reset_link(TOKEN) == expected


def test_the_token_is_quoted_in_the_link(settings):
    link = password_reset_email.build_reset_link("a+b/c=d&e")

    assert link == f"{FRONTEND_URL}/reset-password?token=a%2Bb%2Fc%3Dd%26e"
    assert parse_qs(urlsplit(link).query) == {"token": ["a+b/c=d&e"]}


# ---------------------------------------------------------------------------
# The message
# ---------------------------------------------------------------------------


async def test_one_message_to_the_one_address_with_the_link(settings, provider):
    await password_reset_email.send_password_reset_email(RECIPIENT, TOKEN)

    assert len(provider.requests) == 1
    assert str(provider.requests[0].url) == sendgrid_client.SENDGRID_SEND_URL
    payload = provider.payload()
    assert payload["personalizations"] == [{"to": [{"email": RECIPIENT}]}]
    assert payload["from"] == {"email": FROM_ADDRESS, "name": "ActualPrice"}
    assert payload["subject"] == "Reset your ActualPrice password"
    assert payload["categories"] == ["password_reset"]
    assert "reply_to" not in payload
    assert "attachments" not in payload

    contents = _contents(payload)
    assert set(contents) == {"text/plain", "text/html"}
    assert LINK in contents["text/plain"]
    assert f'href="{LINK}"' in contents["text/html"]


async def test_no_click_or_open_tracking(settings, provider):
    """Click tracking would rewrite the link through SendGrid's redirect host, token and all."""
    await password_reset_email.send_password_reset_email(RECIPIENT, TOKEN)

    assert provider.payload()["tracking_settings"] == {
        "click_tracking": {"enable": False, "enable_text": False},
        "open_tracking": {"enable": False},
    }


async def test_the_message_says_how_long_and_how_often_the_link_works_and_what_to_do_if_unasked(settings, provider):
    await password_reset_email.send_password_reset_email(RECIPIENT, TOKEN)

    for body in _contents(provider.payload()).values():
        assert "30 minutes" in body
        assert "once" in body
        assert "did not ask" in body
        assert "unchanged" in body


async def test_the_html_link_is_escaped(settings, provider):
    settings.FRONTEND_URL = "https://actualprice.test/a&b"

    await password_reset_email.send_password_reset_email(RECIPIENT, TOKEN)

    html = _contents(provider.payload())["text/html"]
    assert 'href="https://actualprice.test/a&amp;b/reset-password?token=' in html
    assert "a&b" not in html


async def test_no_recipient_sends_nothing(settings, provider, logs):
    """No active account for the address, or its e-mails for the hour are used up."""
    await password_reset_email.send_password_reset_email(None, TOKEN)

    assert provider.requests == []
    _assert_nothing_secret_in(logs.text())


async def test_a_frontend_url_that_became_unusable_sends_nothing(settings, provider, logs):
    settings.FRONTEND_URL = "http://localhost:3000"

    await password_reset_email.send_password_reset_email(RECIPIENT, TOKEN)

    assert provider.requests == []
    warnings = [record for record in logs.records() if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    _assert_nothing_secret_in(logs.text())


# ---------------------------------------------------------------------------
# Failures: nothing raised, nothing secret logged
# ---------------------------------------------------------------------------


def _timeout(request):
    raise httpx.ReadTimeout("timed out sending to forgetful.user@example.com", request=request)


def _unreachable(request):
    raise httpx.ConnectError(f"cannot connect; payload {request.content!r}", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        lambda request: httpx.Response(401, text=f'{{"errors": [{{"message": "bad key for {RECIPIENT}"}}]}}'),
        lambda request: httpx.Response(500, text=f"failed: {request.content!r}"),
        _timeout,
        _unreachable,
    ],
    ids=["401", "500", "timeout", "unreachable"],
)
async def test_a_failed_send_raises_nothing_and_logs_a_warning_without_secrets(settings, provider, logs, answer):
    provider.answer = answer

    await password_reset_email.send_password_reset_email(RECIPIENT, TOKEN)  # raises nothing

    assert len(provider.requests) == 1
    records = logs.records()
    assert [record.levelname for record in records if record.name == password_reset_email.logger.name] == ["WARNING"]
    assert all(record.exc_info is None for record in records), "a traceback carries the frames' local variables"
    _assert_nothing_secret_in(logs.text())


async def test_an_unexpected_error_raises_nothing_and_logs_its_class_only(settings, provider, logs, monkeypatch):
    async def explode(**message):
        raise RuntimeError(f"cannot send {message['text']} to {message['to']}")

    monkeypatch.setattr(sendgrid_client, "send_mail", explode)

    await password_reset_email.send_password_reset_email(RECIPIENT, TOKEN)  # raises nothing

    records = [record for record in logs.records() if record.name == password_reset_email.logger.name]
    assert [record.levelname for record in records] == ["WARNING"]
    assert "RuntimeError" in records[0].getMessage()
    assert all(record.exc_info is None for record in logs.records())
    _assert_nothing_secret_in(logs.text())


async def test_a_sent_message_is_logged_without_address_or_token(settings, provider, logs):
    await password_reset_email.send_password_reset_email(RECIPIENT, TOKEN)

    assert len(provider.requests) == 1
    _assert_nothing_secret_in(logs.text())


# ---------------------------------------------------------------------------
# The quota: three e-mails in half an hour per address
# ---------------------------------------------------------------------------

SECRET = "test-jwt-secret-key-minimum-32-chars-quota"


@pytest.fixture
def quota(monkeypatch):
    """core.rate_limit's quota on a limiter of its own, in memory, with a known secret."""
    limiter = Limiter(key_func=lambda request: "test", storage_uri="memory://", strategy="fixed-window")
    monkeypatch.setattr(rate_limit, "limiter", limiter)
    monkeypatch.setattr(rate_limit, "settings", SimpleNamespace(JWT_SECRET_KEY=SECRET))
    return SimpleNamespace(limiter=limiter, keys=lambda: list(limiter._storage.storage))


def test_three_emails_per_address_for_as_long_as_a_link_lives(quota):
    """
    So the owner's inbox has a link that works whenever somebody else has used up the three (BUG-728):
    in an hour's window it had none from the 30th minute on, and no other could be asked for.
    """
    from core.security import RESET_TOKEN_EXPIRE_MINUTES

    assert rate_limit.PASSWORD_RESET_MAIL_LIMIT == f"3 per {RESET_TOKEN_EXPIRE_MINUTES} minute"

    assert [rate_limit.reset_mail_quota_ok(RECIPIENT) for _ in range(5)] == [True, True, True, False, False]
    # another address has its own three
    assert rate_limit.reset_mail_quota_ok("someone.else@example.com") is True


def test_the_quota_is_kept_under_a_keyed_hash_of_the_address(quota, monkeypatch):
    rate_limit.reset_mail_quota_ok(RECIPIENT)

    [key] = quota.keys()
    assert RECIPIENT not in key
    assert RECIPIENT.split("@")[0] not in key
    assert "example.com" not in key
    # not a plain hash of the address, which anyone could compute from a list of addresses
    assert hashlib.sha256(RECIPIENT.encode()).hexdigest()[:32] not in key

    # keyed: another secret, another key for the same address
    monkeypatch.setattr(rate_limit, "settings", SimpleNamespace(JWT_SECRET_KEY=SECRET + "-other"))
    rate_limit.reset_mail_quota_ok(RECIPIENT)
    assert len(quota.keys()) == 2


def test_the_quota_counts_in_a_namespace_of_its_own(quota):
    """Apart from the IP limits' counters: a busy client does not use up an address's quota, nor the reverse."""
    rate_limit.reset_mail_quota_ok(RECIPIENT)

    [key] = quota.keys()
    assert "pwreset-mail" in key


def test_a_quota_store_that_fails_means_no_email_and_a_warning_without_the_address(quota, monkeypatch, logs):
    def broken(*args, **kwargs):
        raise ConnectionError(f"redis://:password@redis.internal:6379 is down while counting {RECIPIENT}")

    monkeypatch.setattr(quota.limiter._limiter, "hit", broken)

    assert rate_limit.reset_mail_quota_ok(RECIPIENT) is False

    warnings = [record for record in logs.records() if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "ConnectionError" in warnings[0].getMessage()
    text = logs.text()
    assert RECIPIENT not in text
    assert "password@redis" not in text


def test_settings_without_a_usable_secret_mean_no_email(quota, monkeypatch):
    """A test's MagicMock settings, say: no key to hash the address with, so no e-mail (fail closed)."""
    monkeypatch.setattr(rate_limit, "settings", SimpleNamespace(JWT_SECRET_KEY=None))

    assert rate_limit.reset_mail_quota_ok(RECIPIENT) is False
    assert quota.keys() == []

"""
POST /api/v1/audit/retrospective/email, and the PDF route next to it.

The e-mail route let any signed-in user have the application send a message with
their own text to any address, as often as they liked, and both routes rendered the
PDF on the event loop. Checked here, against the real route modules (loaded from
their files, behind the real rate limiter, with the real mail service):

  * the rate limit applies, and a refused request renders and sends nothing;
  * the body is the same JSON as before the parameter was renamed for the limiter;
  * the caller's text has bounds: 255 characters of store name, 1000 of note;
  * no line break or control character from the caller reaches anything SendGrid
    turns into a header: the store name is refused, the sender's name (the user's
    own profile text) is put on one line, the recipient is one plain address;
  * the PDF is rendered on a worker thread, in both routes.

Replaced: the database session, who is signed in (an admin: the e-mail route is admin-only
since BUG-366), the audit service, the PDF renderer (by one that records where it ran) and
SendGrid's API (an httpx.MockTransport in services/notification/sendgrid_client.py, which
keeps the JSON of every message it is asked to send). No network, no e-mail.

Updated 2026-12-11 (BUG-353, BUG-366): the mail service used the `sendgrid` package, never a
dependency, and these tests inspected the message objects of a stand-in for it; they now
inspect the JSON sent to SendGrid's v3 API. The From header's display name is always
"ActualPrice" now; the sender's profile name, on one line, signs the message off.

The route modules are imported from the real settings, like tests/test_api_health.py
does: run with test values in the environment and without backend/.env, as CI does.
"""

import asyncio
import base64
import contextlib
import importlib
import importlib.util
import json
import sys
import threading
import types
import unicodedata
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

# The first test pays for importing the models, the database layer and the audit services.
pytestmark = pytest.mark.timeout(180)

ROUTES_DIR = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes"
EMAIL_URL = "/api/v1/audit/retrospective/email"
PDF_URL = "/api/v1/audit/retrospective/pdf"

PROSPECT = "prospect@example.com"
FROM_ADDRESS = "audits@actualprice.test"
PDF_BYTES = b"%PDF-1.4 rendered by the test"
INJECTED = "Bcc: victim@example.com"


# ---------------------------------------------------------------------------
# The real routes, not other test files' stand-ins
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the routes are loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the routes are loaded on the real core.logging."""


# Everything first-party except the models.* table modules: a SQLModel table can be
# defined only once per process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {
        name: module
        for name, module in sys.modules.items()
        if name.split(".", 1)[0] in _APPLICATION_PACKAGES or name == "models"
    }


def _load(name: str) -> types.ModuleType:
    """A route module straight from its file: importing the package would import every router."""
    spec = importlib.util.spec_from_file_location(f"audit_email_route_tests_{name}", ROUTES_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def routes():
    """
    audit_email.py and retrospective_audit.py on freshly imported application modules
    (the approach of tests/test_api_health.py: the copies other test files left in
    sys.modules may have been imported under their stand-ins).
    """
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not
        # here, whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        yield SimpleNamespace(
            email=_load("audit_email"),
            pdf=_load("retrospective_audit"),
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            mail=importlib.import_module("services.notification.sendgrid_client"),
            settings=importlib.import_module("core.config").settings,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


# ---------------------------------------------------------------------------
# Stand-ins
# ---------------------------------------------------------------------------


# Where the message bodies and the attachment's bytes are in the JSON sent to SendGrid:
# every other string of it ends up in a header.
_BODY_KEYS = {("content", "value"), ("attachments", "content")}


def _strings(message: dict) -> list[tuple[tuple, str]]:
    """Every string in a message (the JSON sent to SendGrid) outside its bodies, with the path that leads to it."""
    found = []

    def walk(value, path):
        names = tuple(step for step in path if isinstance(step, str))
        if names[:1] + names[-1:] in _BODY_KEYS:
            return
        if isinstance(value, str):
            found.append((path, value))
        elif isinstance(value, dict):
            for name, item in value.items():
                walk(item, (*path, name))
        elif isinstance(value, list | tuple):
            for position, item in enumerate(value):
                walk(item, (*path, position))

    walk(message, ())
    return found


def _bodies(message: dict) -> list[str]:
    """The text of the message's bodies (plain first, then HTML, as SendGrid requires)."""
    return [part["value"] for part in message["content"]]


def _is_line_break_or_control(char: str) -> bool:
    # Cc: CR, LF, TAB, NUL, NEL, ...; Zl and Zp: the Unicode line and paragraph separators
    return unicodedata.category(char) in ("Cc", "Zl", "Zp")


def _assert_headers_are_single_lines(message) -> None:
    strings = _strings(message)
    assert strings  # the walk found the message's headers
    for path, text in strings:
        assert not any(_is_line_break_or_control(char) for char in text), f"{path}: {text!r}"


@pytest.fixture
def sent(routes, monkeypatch):
    """The messages (their JSON) handed to SendGrid's API. The stand-in answers 202 and sends nothing."""
    messages = []

    def provider(request: httpx.Request) -> httpx.Response:
        messages.append(json.loads(request.content))
        return httpx.Response(202, headers={"X-Message-Id": "test-message-id"})

    monkeypatch.setattr(routes.mail, "_TRANSPORT", httpx.MockTransport(provider))
    monkeypatch.setattr(routes.settings, "SENDGRID_API_KEY", "SG.not-a-real-key")
    monkeypatch.setattr(routes.settings, "SENDGRID_FROM_EMAIL", FROM_ADDRESS)
    return messages


class _Renderer:
    """Stands in for generate_audit_pdf: remembers what it was given and where it ran."""

    def __init__(self):
        self.calls = []

    def __call__(self, audit):
        try:
            asyncio.get_running_loop()
            on_event_loop = True
        except RuntimeError:
            on_event_loop = False
        self.calls.append(SimpleNamespace(audit=audit, on_event_loop=on_event_loop, thread=threading.get_ident()))
        return PDF_BYTES


@pytest.fixture
def audits(routes, monkeypatch):
    """The audit service and the PDF renderer of both routes, replaced. Records every use."""
    audit = SimpleNamespace(
        summary=SimpleNamespace(
            total_products_analyzed=3,
            currency=None,
            total_estimated_impact=Decimal("12400.40"),
            lookback_days=90,
            assumed_daily_units=4,
        ),
        created_at=datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
    )
    record = SimpleNamespace(audit=audit, generated=[], renderer=_Renderer())

    class AuditService:
        def __init__(self, session, user_id):
            self.user_id = user_id

        async def generate_audit(self, request):
            record.generated.append(
                SimpleNamespace(user_id=self.user_id, lookback_days=request.lookback_days, thread=threading.get_ident())
            )
            return audit

    for module in (routes.email, routes.pdf):
        monkeypatch.setattr(module, "RetrospectiveAuditService", AuditService)
        monkeypatch.setattr(module, "generate_audit_pdf", record.renderer)
    return record


@pytest.fixture
def user():
    # An admin: the e-mail route is admin-only (BUG-366; tests/test_r3_mail_a_audit_routes.py).
    return SimpleNamespace(id=uuid.uuid4(), full_name="Pat Merchant", role="ADMIN")


@pytest.fixture
def client(routes, audits, sent, user):
    app = FastAPI(title="Test - audit e-mail")
    app.state.limiter = routes.rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, routes.rate_limit.rate_limit_exceeded_handler)
    app.include_router(routes.email.router, prefix="/api/v1")
    app.include_router(routes.pdf.router, prefix="/api/v1")
    app.dependency_overrides[routes.deps.get_current_user] = lambda: user
    app.dependency_overrides[routes.email.get_session] = lambda: SimpleNamespace(commit=AsyncMock())

    routes.rate_limit.limiter.reset()  # every test starts with a full budget
    yield TestClient(app)
    routes.rate_limit.limiter.reset()


def _body(**changes) -> dict:
    return {
        "to_email": PROSPECT,
        "lookback_days": 30,
        "store_name": "Cool Store",
        "personal_note": "Thought you would like to see this.",
        **changes,
    }


# ---------------------------------------------------------------------------
# The body: same JSON as before the parameter was renamed
# ---------------------------------------------------------------------------


def test_same_json_is_accepted_and_the_audit_is_mailed(client, audits, sent, user):
    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 200, response.text
    assert response.json() == {"success": True, "message": f"Audit sent to {PROSPECT}", "message_id": "test-message-id"}
    assert [(made.user_id, made.lookback_days) for made in audits.generated] == [(str(user.id), 30)]
    assert len(sent) == 1
    headers = dict(_strings(sent[0]))
    assert headers[("personalizations", 0, "to", 0, "email")] == PROSPECT
    assert headers[("from", "email")] == FROM_ADDRESS
    assert headers[("from", "name")] == "ActualPrice"  # was the sender's profile name (BUG-366)
    assert "$12,400" in headers[("subject",)]
    plain, html = _bodies(sent[0])
    for body in (plain, html):
        assert "Cool Store" in body
        assert "assuming 4 sales a day of each product" in body  # the audit's own number
        assert "Thought you would like to see this." in body
        assert "Pat Merchant" in body  # the sender signs off
    assert sent[0]["attachments"][0]["content"] == base64.b64encode(PDF_BYTES).decode()


def test_only_the_address_is_required(client, sent):
    response = client.post(EMAIL_URL, json={"to_email": PROSPECT})

    assert response.status_code == 200, response.text
    assert len(sent) == 1


def test_body_is_the_request_model_itself_and_request_is_not_a_parameter(client):
    """Renaming the body for slowapi must not change the API: one JSON object, not wrapped, no query parameter."""
    operation = client.app.openapi()["paths"][EMAIL_URL]["post"]

    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuditEmailRequest"
    }
    assert "parameters" not in operation
    assert client.post(EMAIL_URL, json={"payload": _body()}).status_code == 422


# ---------------------------------------------------------------------------
# The rate limit
# ---------------------------------------------------------------------------


def test_rate_limit_applies_and_a_refused_request_does_nothing(client, routes, audits, sent):
    # The project's export tier, "5/minute": each call renders a PDF and sends a mail.
    # (The write tier, 30 a minute, would allow 1,800 mails an hour from one address.)
    allowed = int(routes.rate_limit.EXPORT_RATE_LIMIT.split("/")[0])

    answers = [client.post(EMAIL_URL, json=_body()).status_code for _ in range(allowed)]
    refused = client.post(EMAIL_URL, json=_body())

    assert answers == [200] * allowed
    assert refused.status_code == 429
    assert refused.json() == {"detail": "Too many requests. Please try again later."}
    assert refused.headers["Retry-After"] == "60"
    # the refused request generated no audit, rendered no PDF and sent no mail
    assert (len(audits.generated), len(audits.renderer.calls), len(sent)) == (allowed, allowed, allowed)


# ---------------------------------------------------------------------------
# Nothing from the caller can add a header
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "store_name",
    [
        f"Cool Store\r\n{INJECTED}",
        f"Cool Store\n{INJECTED}",
        f"Cool Store\r{INJECTED}",
        f"Cool Store\N{LINE SEPARATOR}{INJECTED}",
        f"Cool Store\N{PARAGRAPH SEPARATOR}{INJECTED}",
        f"Cool Store\x85{INJECTED}",  # NEXT LINE
        "Cool\tStore",
        "Cool\x00Store",
        # at either end, where a check that strips the value or skips a character would not look
        "\r\nCool Store",
        "Cool Store\r\n",
        "\nCool Store",
        "Cool Store\n",
    ],
    ids=[
        "CRLF",
        "LF",
        "CR",
        "U+2028",
        "U+2029",
        "NEL",
        "TAB",
        "NUL",
        "leading CRLF",
        "trailing CRLF",
        "leading LF",
        "trailing LF",
    ],
)
def test_store_name_with_a_line_break_or_control_character_is_refused(client, audits, sent, store_name):
    response = client.post(EMAIL_URL, json=_body(store_name=store_name))

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["body", "store_name"]]
    assert (audits.generated, audits.renderer.calls, sent) == ([], [], [])


@pytest.mark.parametrize(("field", "too_long"), [("store_name", "A" * 256), ("personal_note", "N" * 1001)])
def test_text_longer_than_its_bound_is_refused(client, audits, sent, field, too_long):
    response = client.post(EMAIL_URL, json=_body(**{field: too_long}))

    assert response.status_code == 422
    assert [(error["loc"], error["type"]) for error in response.json()["detail"]] == [
        (["body", field], "string_too_long")
    ]
    assert (audits.generated, audits.renderer.calls, sent) == ([], [], [])


def test_note_as_long_as_its_bound_is_accepted(client, sent):
    note = "N" * 1000

    response = client.post(EMAIL_URL, json=_body(personal_note=note))

    assert response.status_code == 200, response.text
    assert note in _bodies(sent[0])[0]


@pytest.mark.parametrize(
    "store_name",
    ["Café Ünïcode & Söhne", "A" * 255, "Cool\N{NO-BREAK SPACE}Store", "家具店 🛋️"],
    ids=["accents", "255 characters", "no-break space", "CJK and emoji"],
)
def test_ordinary_store_names_are_still_accepted(client, sent, store_name):
    response = client.post(EMAIL_URL, json=_body(store_name=store_name))

    assert response.status_code == 200, response.text
    assert store_name in _bodies(sent[0])[0]


@pytest.mark.parametrize(
    "to_email",
    [
        f"{PROSPECT}\r\n{INJECTED}",
        f"{PROSPECT}\n{INJECTED}",
        f"{PROSPECT}\r\n",
        f"{PROSPECT}, victim@example.com",
        f"{PROSPECT}\x00",
    ],
    ids=["CRLF", "LF", "trailing CRLF", "two addresses", "NUL"],
)
def test_recipient_with_anything_but_one_address_is_refused(client, sent, to_email):
    response = client.post(EMAIL_URL, json=_body(to_email=to_email))

    assert response.status_code == 422
    assert sent == []


@pytest.mark.parametrize(
    "to_email",
    [f"Pat Prospect <{PROSPECT}>", f"  {PROSPECT}  "],
    ids=["display name", "surrounding spaces"],
)
def test_recipient_is_passed_on_as_the_bare_address(client, sent, to_email):
    """What EmailStr accepts beyond a bare address, it hands on as the bare address."""
    response = client.post(EMAIL_URL, json=_body(to_email=to_email))

    assert response.status_code == 200, response.text
    _assert_headers_are_single_lines(sent[0])
    assert sent[0]["personalizations"] == [{"to": [{"email": PROSPECT}]}]


def test_line_breaks_in_the_note_stay_in_the_body(client, sent):
    note = f"Hello,\r\n{INJECTED}\r\n\r\nSee the attachment."

    response = client.post(EMAIL_URL, json=_body(personal_note=note))

    assert response.status_code == 200, response.text
    _assert_headers_are_single_lines(sent[0])
    assert sent[0]["personalizations"] == [{"to": [{"email": PROSPECT}]}]  # one recipient, as asked
    assert not [path for path, _text in _strings(sent[0]) if {"bcc", "cc", "headers", "reply_to"} & set(path)]
    assert note in _bodies(sent[0])[0]  # the note was mailed, as text


@pytest.mark.parametrize(
    ("full_name", "signed"),
    [
        (f"Mallory\r\n{INJECTED}", f"Mallory {INJECTED}"),
        (f"Mallory\n{INJECTED}", f"Mallory {INJECTED}"),
        ("Mallory\N{LINE SEPARATOR}Second line", "Mallory Second line"),
        ("  Pat\t\tMerchant \x00", "Pat Merchant"),
        ("Pat\x1bMerchant", "Pat Merchant"),  # ESCAPE: control characters other than white space go too
        ("Pat\x7fMerchant", "Pat Merchant"),  # DELETE
        ("\r\n", "ActualPrice"),  # nothing left: the default name, as for a user without one
        (None, "ActualPrice"),
        ("Zoë Müller-Ødegård", "Zoë Müller-Ødegård"),
    ],
    ids=["CRLF", "LF", "U+2028", "tabs and NUL", "ESC", "DEL", "only a line break", "no name", "ordinary name"],
)
def test_senders_name_signs_off_on_one_line_and_the_from_name_is_ours(client, sent, user, full_name, signed):
    """
    The sender's profile name signs the message off, on one line. It was also the display name of
    the From header, free text in a mail under our brand: that is "ActualPrice" now (BUG-366).
    """
    user.full_name = full_name

    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 200, response.text
    _assert_headers_are_single_lines(sent[0])
    assert dict(_strings(sent[0]))[("from", "name")] == "ActualPrice"
    plain = _bodies(sent[0])[0]
    assert plain.splitlines()[-5:-3] == ["Best,", signed]  # then "", "---" and the footer


# ---------------------------------------------------------------------------
# The PDF is not rendered on the event loop
# ---------------------------------------------------------------------------


def test_email_route_renders_the_pdf_on_a_worker_thread(client, audits):
    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 200, response.text
    assert len(audits.renderer.calls) == 1
    rendering = audits.renderer.calls[0]
    assert rendering.audit is audits.audit
    assert rendering.on_event_loop is False  # no loop runs in the thread that rendered
    assert rendering.thread != audits.generated[0].thread  # which is not the thread the route's coroutine runs on


def test_pdf_route_renders_the_pdf_on_a_worker_thread(client, audits):
    response = client.post(PDF_URL, json={"lookback_days": 90})

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="pricing-audit-90d-20261130.pdf"'
    assert response.content == PDF_BYTES
    assert len(audits.renderer.calls) == 1
    rendering = audits.renderer.calls[0]
    assert rendering.audit is audits.audit
    assert rendering.on_event_loop is False
    assert rendering.thread != audits.generated[0].thread


def test_the_mail_names_the_currency_of_the_amount(client, audits, sent):
    audits.audit.summary.currency = "CAD"

    client.post(EMAIL_URL, json={"to_email": PROSPECT})

    assert "12,400 CAD" in dict(_strings(sent[0]))[("subject",)]
    assert not any("$" in body for body in _bodies(sent[0]))

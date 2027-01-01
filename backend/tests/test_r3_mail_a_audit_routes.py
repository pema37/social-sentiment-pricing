"""
The audit routes after BUG-366 (2026-12-11): who may e-mail an audit, what a failure tells the
caller, what the logs keep, and the rate limits of the three audit routes that had none.

  * POST /api/v1/audit/retrospective/email is admin-only (core/deps.py require_admin, role
    "ADMIN"). The mail is ActualPrice's sales pitch to a prospect ("Book a 15-min Demo"), and
    any signed-in user could have it sent, with their own note, to any address. The frontend
    shows the Email button to admins only.
  * Its 502 answer is a fixed text: it passed on the mail client's error text.
  * Its log lines do not carry the recipient's address.
  * The From header's display name is "ActualPrice", whatever the sender's profile name.
  * POST /api/v1/audit/retrospective (the analysis tier, 20 a minute) and POST
    /api/v1/audit/retrospective/pdf (the export tier, 5 a minute) are rate limited. Both run the
    full audit queries; the PDF route renders a PDF too. Their body is renamed `payload` so that
    slowapi finds the request, and the JSON they accept is the same as before.
  * GET /api/v1/audit/retrospective/latest is limited at the analysis tier too. With
    force_refresh=true, and on every cache miss (the cache is per lookback, 7 to 365 days), it
    generates and saves a new audit: without a limit of its own it was a way around the one on
    POST /retrospective. Its query is the same as before.

The route modules are loaded from their files on freshly imported application modules and the
real core.config, as tests/test_audit_email_route.py does (run with test values in the
environment and without backend/.env, as CI does). Replaced: the database session, who is signed
in, the audit services, the PDF renderer, and SendGrid's API (an httpx.MockTransport in
services/notification/sendgrid_client.py). No network, no e-mail.
"""

import contextlib
import importlib
import importlib.util
import json
import sys
import types
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

# The first test pays for importing the models, the database layer and the audit services.
pytestmark = pytest.mark.timeout(180)

ROUTES_DIR = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes"
EMAIL_URL = "/api/v1/audit/retrospective/email"
AUDIT_URL = "/api/v1/audit/retrospective"
PDF_URL = "/api/v1/audit/retrospective/pdf"
LATEST_URL = "/api/v1/audit/retrospective/latest"

API_KEY = "SG.test-key-never-real"
FROM_ADDRESS = "audits@actualprice.test"
PROSPECT = "prospect@example.com"
PDF_BYTES = b"%PDF-1.4 rendered by the test"
FIXED_502 = "The e-mail could not be sent. Please try again later."


# ---------------------------------------------------------------------------
# The real routes, on the real settings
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
    spec = importlib.util.spec_from_file_location(f"r3_mail_a_routes_{name}", ROUTES_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def routes():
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
            audit=_load("retrospective_audit"),
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            db=importlib.import_module("db.session"),
            mail=importlib.import_module("services.notification.sendgrid_client"),
            schemas=importlib.import_module("schemas.retrospective_audit"),
            settings=importlib.import_module("core.config").settings,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


# ---------------------------------------------------------------------------
# Stand-ins
# ---------------------------------------------------------------------------


class Provider:
    """Stands in for SendGrid's API: records each request and answers as told (202 by default)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answer = lambda request: httpx.Response(202, headers={"X-Message-Id": "test-message-id"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)

    def payload(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


@pytest.fixture
def provider(routes, monkeypatch):
    monkeypatch.setattr(routes.settings, "SENDGRID_API_KEY", API_KEY)
    monkeypatch.setattr(routes.settings, "SENDGRID_FROM_EMAIL", FROM_ADDRESS)
    provider = Provider()
    monkeypatch.setattr(routes.mail, "_TRANSPORT", httpx.MockTransport(provider))
    return provider


class LogRecorder:
    """Stands in for a route module's structlog logger: keeps every call."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, level):
        def log(event, *args, **kwargs):
            self.calls.append((level, str(event), args, kwargs))

        return log

    def text(self) -> str:
        return "\n".join(repr(call) for call in self.calls)


@pytest.fixture
def route_logs(routes, monkeypatch):
    recorder = LogRecorder()
    monkeypatch.setattr(routes.email, "logger", recorder)
    return recorder


@pytest.fixture
def audits(routes, monkeypatch):
    """The audit services and the PDF renderer of both modules, replaced. Records every use."""
    schemas = routes.schemas
    audit = schemas.RetrospectiveAuditResponse(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        created_at=datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
        summary=schemas.AuditSummary(
            total_products_analyzed=3,
            lookback_days=90,
            analysis_period_start=datetime(2026, 9, 1, tzinfo=UTC),
            analysis_period_end=datetime(2026, 11, 30, tzinfo=UTC),
            assumed_daily_units=5,
            total_estimated_impact=Decimal("12400.40"),
            total_lost_revenue=Decimal("10000"),
            total_missed_margin=Decimal("2400.40"),
            avg_days_overpriced=Decimal("10"),
            avg_days_underpriced=Decimal("5"),
            top_loss_products=["Desk Lamp"],
            monthly_projected_loss=Decimal("4133"),
            annual_projected_loss=Decimal("50290"),
        ),
        sku_results=[],
    )
    # cached: what the persistence service holds for GET /retrospective/latest (None: nothing).
    record = SimpleNamespace(audit=audit, generated=[], rendered=[], saved=[], cached=None, looked_up=[])

    class AuditService:
        def __init__(self, session, user_id):
            self.user_id = user_id

        async def generate_audit(self, request):
            record.generated.append(SimpleNamespace(user_id=self.user_id, request=request))
            return audit

    class PersistenceService:
        def __init__(self, session, user_id):
            pass

        async def save_audit(self, saved):
            record.saved.append(saved)

        async def get_latest(self, lookback_days):
            record.looked_up.append(lookback_days)
            return record.cached

    def render(rendered):
        record.rendered.append(rendered)
        return PDF_BYTES

    for module in (routes.email, routes.audit):
        monkeypatch.setattr(module, "RetrospectiveAuditService", AuditService)
        monkeypatch.setattr(module, "generate_audit_pdf", render)
    monkeypatch.setattr(routes.audit, "AuditPersistenceService", PersistenceService)
    return record


class Session:
    async def commit(self):
        pass


@pytest.fixture
def user():
    return SimpleNamespace(
        id=uuid.uuid4(), email="pat@actualprice.test", full_name="Pat Merchant", role="ADMIN", is_active=True
    )


def _app(routes, user=None) -> TestClient:
    app = FastAPI(title="Test - audit routes")
    app.state.limiter = routes.rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, routes.rate_limit.rate_limit_exceeded_handler)
    app.include_router(routes.email.router, prefix="/api/v1")
    app.include_router(routes.audit.router, prefix="/api/v1")
    app.dependency_overrides[routes.db.get_session] = Session
    if user is not None:
        app.dependency_overrides[routes.deps.get_current_user] = lambda: user
    return TestClient(app)


@pytest.fixture
def client(routes, audits, provider, user):
    routes.rate_limit.limiter.reset()  # every test starts with a full budget
    yield _app(routes, user)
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
# E-mailing an audit is for admins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["USER", "admin", "Admin", "", None], ids=["USER", "admin", "Admin", "empty", "none"])
def test_a_user_who_is_not_an_admin_cannot_have_the_audit_mailed(client, audits, provider, user, role):
    user.role = role

    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 403
    assert response.json() == {"detail": "Not enough permissions"}
    # nothing generated, rendered or sent
    assert (audits.generated, audits.rendered, provider.requests) == ([], [], [])


def test_an_admin_can_have_the_audit_mailed(client, audits, provider, user):
    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 200, response.text
    assert response.json() == {"success": True, "message": f"Audit sent to {PROSPECT}", "message_id": "test-message-id"}
    assert len(provider.requests) == 1
    assert provider.payload()["personalizations"] == [{"to": [{"email": PROSPECT}]}]


def test_signed_out_is_refused(routes, audits, provider):
    routes.rate_limit.limiter.reset()
    response = _app(routes).post(EMAIL_URL, json=_body())

    assert response.status_code == 401
    assert provider.requests == []


def test_a_refused_non_admin_does_not_use_up_the_rate_limit(client, routes, user):
    allowed = int(routes.rate_limit.EXPORT_RATE_LIMIT.split("/")[0])
    user.role = "USER"
    for _ in range(allowed + 2):
        assert client.post(EMAIL_URL, json=_body()).status_code == 403

    user.role = "ADMIN"
    assert client.post(EMAIL_URL, json=_body()).status_code == 200


# ---------------------------------------------------------------------------
# The From header is ours
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("full_name", ["PayPal Security", "Pat Merchant", None], ids=["a brand", "a person", "none"])
def test_from_display_name_is_actualprice_whatever_the_profile_says(client, provider, user, full_name):
    user.full_name = full_name

    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 200, response.text
    assert provider.payload()["from"] == {"email": FROM_ADDRESS, "name": "ActualPrice"}


# ---------------------------------------------------------------------------
# A failure: a fixed text for the caller, no address in the logs
# ---------------------------------------------------------------------------


def _timeout(request):
    raise httpx.ReadTimeout(f"timed out sending to {PROSPECT}", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        lambda request: httpx.Response(500, text="internal error"),
        lambda request: httpx.Response(
            403, text=f"The from address does not match a verified Sender Identity ({PROSPECT})"
        ),
        lambda request: httpx.Response(400, text="Bad Request"),
        _timeout,
    ],
    ids=["500", "403", "400", "timeout"],
)
def test_a_failed_send_answers_502_with_a_fixed_text(client, provider, route_logs, user, answer):
    provider.answer = answer

    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 502
    assert response.json() == {"detail": FIXED_502}
    logged = route_logs.text()
    assert str(user.id) in logged  # the failure is logged, with who sent it ...
    assert PROSPECT not in logged  # ... and not to whom


def test_mail_not_configured_answers_502_with_the_fixed_text(client, routes, provider, monkeypatch):
    monkeypatch.setattr(routes.settings, "SENDGRID_API_KEY", None)

    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 502
    assert response.json() == {"detail": FIXED_502}
    assert provider.requests == []


def test_a_sent_mail_is_logged_without_the_address(client, route_logs, user):
    response = client.post(EMAIL_URL, json=_body())

    assert response.status_code == 200, response.text
    logged = route_logs.text()
    assert str(user.id) in logged
    assert "test-message-id" in logged
    assert PROSPECT not in logged


# ---------------------------------------------------------------------------
# POST /retrospective and POST /retrospective/pdf: rate limited, same JSON
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("url", "tier"), [(AUDIT_URL, "ANALYSIS_RATE_LIMIT"), (PDF_URL, "EXPORT_RATE_LIMIT")])
def test_audit_routes_are_rate_limited_and_a_refused_request_does_nothing(client, routes, audits, url, tier):
    allowed = int(getattr(routes.rate_limit, tier).split("/")[0])

    answers = [client.post(url, json={"lookback_days": 30}).status_code for _ in range(allowed)]
    refused = client.post(url, json={"lookback_days": 30})

    assert answers == [200] * allowed
    assert refused.status_code == 429
    assert refused.json() == {"detail": "Too many requests. Please try again later."}
    assert refused.headers["Retry-After"] == "60"
    assert len(audits.generated) == allowed  # the refused request ran no audit


def test_the_limits_are_the_analysis_and_export_tiers(routes):
    assert routes.rate_limit.ANALYSIS_RATE_LIMIT == "20/minute"
    assert routes.rate_limit.EXPORT_RATE_LIMIT == "5/minute"


@pytest.mark.parametrize("url", [AUDIT_URL, PDF_URL])
def test_audit_routes_take_the_same_json_as_before(client, audits, user, url):
    body = {
        "lookback_days": 30,
        "product_ids": [str(uuid.UUID(int=7))],
        "estimated_daily_units": 4,
        "include_sentiment": False,
    }

    response = client.post(url, json=body)

    assert response.status_code == 200, response.text
    [made] = audits.generated
    assert made.user_id == str(user.id)
    assert made.request.model_dump(mode="json") == body


@pytest.mark.parametrize("url", [AUDIT_URL, PDF_URL])
def test_audit_route_body_is_the_request_model_itself_and_request_is_not_a_parameter(client, audits, url):
    """Renaming the body for slowapi must not change the API: one JSON object, not wrapped, no query parameter."""
    operation = client.app.openapi()["paths"][url]["post"]

    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuditRequest"
    }
    assert "parameters" not in operation
    response = client.post(url, json={"lookback_days": 3})  # below the minimum of 7

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["body", "lookback_days"]]
    assert audits.generated == []


def test_post_retrospective_still_saves_the_audit(client, audits):
    response = client.post(AUDIT_URL, json={"lookback_days": 30})

    assert response.status_code == 200, response.text
    assert audits.saved == [audits.audit]
    assert response.json()["summary"]["total_products_analyzed"] == 3


def test_pdf_route_still_answers_the_pdf(client):
    response = client.post(PDF_URL, json={"lookback_days": 90})

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="pricing-audit-90d-20261130.pdf"'
    assert response.content == PDF_BYTES


# ---------------------------------------------------------------------------
# GET /retrospective/latest: rate limited too, same query, still answers from the cache
# ---------------------------------------------------------------------------

# Two ways to have GET /latest generate and save a new audit on every call: force_refresh=true,
# or a lookback (7 to 365 days) with nothing cached for it yet.
_REGENERATING_QUERIES = {
    "force_refresh": lambda n: {"lookback_days": 30, "force_refresh": "true"},
    "a new lookback each time": lambda n: {"lookback_days": 7 + n},
}


@pytest.mark.parametrize("query", list(_REGENERATING_QUERIES.values()), ids=list(_REGENERATING_QUERIES))
def test_latest_audit_is_rate_limited_and_a_refused_request_does_nothing(client, routes, audits, query):
    allowed = int(routes.rate_limit.ANALYSIS_RATE_LIMIT.split("/")[0])

    answers = [client.get(LATEST_URL, params=query(n)).status_code for n in range(allowed)]
    refused = client.get(LATEST_URL, params=query(allowed))

    assert answers == [200] * allowed
    assert refused.status_code == 429
    assert refused.json() == {"detail": "Too many requests. Please try again later."}
    assert refused.headers["Retry-After"] == "60"
    # the refused request generated no audit and saved none
    assert (len(audits.generated), len(audits.saved)) == (allowed, allowed)


def test_latest_audit_with_force_refresh_generates_and_saves_one_for_the_lookback_asked(client, audits, user):
    response = client.get(LATEST_URL, params={"lookback_days": 45, "force_refresh": "true"})

    assert response.status_code == 200, response.text
    [made] = audits.generated
    assert made.user_id == str(user.id)
    assert made.request.lookback_days == 45
    assert audits.saved == [audits.audit]
    assert audits.looked_up == []  # force_refresh skips the cache


def test_latest_audit_still_answers_an_audit_cached_less_than_a_day_ago(client, audits):
    audits.cached = audits.audit.model_copy(update={"id": uuid.UUID(int=99), "created_at": datetime.now(UTC)})

    response = client.get(LATEST_URL, params={"lookback_days": 60})

    assert response.status_code == 200, response.text
    assert response.json()["id"] == str(uuid.UUID(int=99))
    assert audits.looked_up == [60]
    assert (audits.generated, audits.saved) == ([], [])


def test_latest_audit_takes_the_same_query_as_before(client, audits):
    """Adding `request: Request` for slowapi must not change the API: the same two query parameters."""
    operation = client.app.openapi()["paths"][LATEST_URL]["get"]

    assert [(parameter["name"], parameter["in"]) for parameter in operation["parameters"]] == [
        ("lookback_days", "query"),
        ("force_refresh", "query"),
    ]
    assert "requestBody" not in operation
    response = client.get(LATEST_URL, params={"lookback_days": 3})  # below the minimum of 7

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["query", "lookback_days"]]
    assert audits.generated == []

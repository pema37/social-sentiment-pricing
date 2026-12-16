"""
GET /api/v1/prospect/analytics/metrics, through the real route.

The funnel counts cover every prospect's public audits (page views, audits, emails,
unique stores), not the caller's own data, and the route asked only for a login: any
merchant who registered could read them. It is admin only now (core.deps.require_admin).
Pinned here: a merchant gets 403 and the database is not asked; an admin gets the counts.

The route module is loaded from its file on the real settings (run with test values in
the environment and without backend/.env, as CI does). Replaced: the database session
and who is signed in.
"""

import contextlib
import importlib
import importlib.util
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "prospect_analytics.py"


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the route is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the route is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per
# process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def route():
    """prospect_analytics.py on freshly imported application modules."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not
        # here, whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location("prospect_metrics_tests_analytics", ROUTE_FILE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield SimpleNamespace(analytics=module, deps=importlib.import_module("core.deps"))
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


class Session:
    """Stands in for the request's AsyncSession: the one aggregation query gets `grouped`."""

    def __init__(self, grouped):
        self.grouped = grouped
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(all=lambda: list(self.grouped))


@pytest.fixture
async def metrics(route):
    """metrics(role, session) -> response: GET the metrics route signed in with `role`."""
    clients = []

    async def call(role: str, session: Session):
        app = FastAPI()
        app.include_router(route.analytics.router, prefix="/api/v1")
        app.dependency_overrides[route.analytics.get_session] = lambda: session
        app.dependency_overrides[route.deps.get_current_user] = lambda: SimpleNamespace(id=uuid.uuid4(), role=role)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="https://api.actualprice.test"
        )
        clients.append(client)
        return await client.get("/api/v1/prospect/analytics/metrics?days=7")

    yield call
    for client in clients:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_merchant_cannot_read_the_funnel(route, metrics):
    session = Session([("page_view", 10, 0, 0)])

    response = await metrics("USER", session)

    assert response.status_code == 403
    assert response.json() == {"detail": "Not enough permissions"}
    assert session.statements == []


@pytest.mark.asyncio
async def test_an_admin_reads_the_funnel(route, metrics):
    session = Session(
        [
            ("page_view", 200, 0, 0),
            ("audit_started", 50, 40, 0),
            ("audit_completed", 25, 20, 0),
            ("email_submitted", 10, 9, 8),
        ]
    )

    response = await metrics("ADMIN", session)

    assert response.status_code == 200
    body = response.json()
    assert body["period_days"] == 7
    assert (body["page_views"], body["audits_started"], body["audits_completed"]) == (200, 50, 25)
    assert (body["start_rate"], body["completion_rate"], body["email_conversion"]) == ("25.0%", "50.0%", "40.0%")
    assert (body["unique_stores"], body["unique_emails"]) == (40, 8)
    assert len(session.statements) == 1

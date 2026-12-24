"""
The limiter's default limit applies to main.py's application (BUG-708, FIXED 2026-12-24; review A1).

core/rate_limit.py builds the limiter with default_limits=["100/minute"], a limit for every route
without one of its own. slowapi applies default limits only in its middleware (SlowAPIMiddleware);
its @limiter.limit decorator applies the route's own limits only. main.py had no such middleware
until 2026-12-24: POST /auth/logout, for one, took any number of requests.

What the default leaves out, and the lists with a higher limit, are in test_default_rate_limit.py.

The application is main.py's, built from the real modules (conftest.py), its database replaced by
SQLite, as in test_error_contract.py. Nothing is sent over the network.
"""

import importlib
import logging
from collections import Counter
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
import structlog

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

LOGOUT = "/api/v1/auth/logout"
REFRESH = "/api/v1/auth/refresh"

# core/rate_limit.py: default_limits=["100/minute"]; AUTH_RATE_LIMIT, the limit of POST /auth/refresh.
DEFAULT_LIMIT_PER_MINUTE = 100
AUTH_LIMIT_PER_MINUTE = 5
# What main.py's RateLimitExceeded handler answers (core.rate_limit.rate_limit_exceeded_handler).
RATE_LIMITED = {"detail": "Too many requests. Please try again later."}


@pytest.fixture(scope="module")
def production(real_application_modules):
    """
    main.py's application. Importing main.py configures logging (the root logger's handlers and
    level, structlog) and Sentry: the root logger is put back at once, structlog when this file is
    done, and Sentry is not started (as test_error_contract.py does).
    """
    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    try:
        try:
            with patch("sentry_sdk.init"):
                main = importlib.import_module("main")
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)
        yield main.app
    finally:
        if structlog_config is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**structlog_config)


@pytest_asyncio.fixture
async def client(production, session_factory):
    """One client address (X-Forwarded-For) on main.py's application, a fresh database, empty limits."""
    get_session = importlib.import_module("db.session").get_session

    async def _get_session():
        async with session_factory() as session:
            yield session

    production.dependency_overrides[get_session] = _get_session
    limiter = importlib.import_module("core.rate_limit").limiter
    limiter.reset()
    api = _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=production, raise_app_exceptions=False),
        base_url=BACKEND,
        headers={"X-Forwarded-For": "198.51.100.23"},
    )
    try:
        yield api
    finally:
        await api.aclose()
        production.dependency_overrides.clear()
        limiter.reset()


class TestTheLimitsOfMainPy:
    async def test_a_route_with_its_own_limit_is_limited(self, client):
        """The limiter works in main.py's application: POST /auth/refresh has @limiter.limit("5/minute")."""
        answers = [await client.post(REFRESH) for _ in range(AUTH_LIMIT_PER_MINUTE + 1)]

        assert [answer.status_code for answer in answers] == [401] * AUTH_LIMIT_PER_MINUTE + [429]
        assert answers[-1].json() == RATE_LIMITED

    async def test_a_route_without_its_own_limit_takes_the_default(self, client):
        """
        POST /auth/logout has no @limiter.limit: the first 100 requests from one address within a
        minute are answered, request 101 is refused. Before main.py installed the middleware, all
        101 were answered.
        """
        answers = [await client.post(LOGOUT) for _ in range(DEFAULT_LIMIT_PER_MINUTE + 1)]
        codes = Counter(answer.status_code for answer in answers)

        assert codes == {200: DEFAULT_LIMIT_PER_MINUTE, 429: 1}
        assert answers[-1].status_code == 429
        assert answers[-1].json() == RATE_LIMITED

"""
The health checks answer fixed texts when a check fails (round 3b, step small-b, 2026-12-21).

GET /health/ready and GET /health/detailed need no sign-in. When the database or Redis could not
be reached, check_database and check_redis put the error's own text in the answer ("error":
str(e)), and the text of a connection error can name the host, the port, the user and the
database. Now the answer keeps its keys ("status", "latency_ms" when healthy, "error") with a
fixed text: "Database check failed", "Redis check failed", or "Redis not running" when Redis
refuses the connection. The log names the exception's type only.

health.py is loaded from its file on the real application modules
(conftest.real_application_modules). The database session and the Redis client are stand-ins:
nothing is reached.
"""

import importlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import structlog
from fastapi import FastAPI

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

HEALTH_FILE = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "health.py"

# What a failed connection says about where it went.
DATABASE_ERROR = (
    'connection to server at "db-7f3a.prod.internal.example" (10.20.30.40), port 6543 failed: '
    'FATAL: password authentication failed for user "pricing_owner" database "pricing_prod"'
)
REDIS_ERROR = "Error 8 connecting to cache-9c1e.prod.internal.example:6380. nodename nor servname provided."
REDIS_REFUSED = "Error 61 connecting to cache-9c1e.prod.internal.example:6380. Connection refused."
# Any part of them in an answer or a log line is a leak.
SECRETS = ("db-7f3a", "10.20.30.40", "6543", "pricing_owner", "pricing_prod", "cache-9c1e", "6380")


class OperationalError(Exception):
    """Stands in for the driver's error (sqlalchemy.exc.OperationalError carries the same text)."""


class FakeSession:
    """The request's AsyncSession: execute() fails with `error`, or answers."""

    def __init__(self, error: BaseException | None = None):
        self.error = error
        self.executed = 0

    async def execute(self, statement):
        self.executed += 1
        if self.error is not None:
            raise self.error
        return SimpleNamespace(scalar=lambda: 1)


class FakeRedis:
    """redis.asyncio.Redis as check_redis uses it: ping() fails with `error`, or answers."""

    def __init__(self, error: BaseException | None = None):
        self.error = error
        self.closed = False

    async def ping(self):
        if self.error is not None:
            raise self.error
        return True

    async def aclose(self):
        self.closed = True


@pytest.fixture(scope="module")
def health(real_application_modules):
    spec = importlib.util.spec_from_file_location("r3b_small_b_health_routes", HEALTH_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def redis_answers(monkeypatch):
    """redis_answers(error) makes redis.asyncio.from_url return a client whose ping fails with `error` (None: it answers)."""
    aioredis = importlib.import_module("redis.asyncio")
    clients = []

    def install(error: BaseException | None):
        def from_url(url, **kwargs):
            client = FakeRedis(error)
            clients.append(client)
            return client

        monkeypatch.setattr(aioredis, "from_url", from_url)
        return clients

    return install


def redis_error(kind: str, text: str) -> BaseException:
    return getattr(importlib.import_module("redis.exceptions"), kind)(text)


def leaked(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


class TestTheDatabaseCheck:
    async def test_a_failed_check_answers_a_fixed_text(self, health):
        with structlog.testing.capture_logs() as logged:
            answer = await health.check_database(FakeSession(OperationalError(DATABASE_ERROR)))

        assert answer == {"status": "unhealthy", "error": "Database check failed"}
        assert leaked(repr(logged)) == []
        assert [(entry["event"], entry["log_level"], entry.get("error_type")) for entry in logged] == [
            ("Database health check failed", "error", "OperationalError")
        ]

    async def test_a_healthy_database_answers_as_before(self, health):
        answer = await health.check_database(FakeSession())

        assert answer["status"] == "healthy"
        assert set(answer) == {"status", "latency_ms"}


class TestTheRedisCheck:
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(("ConnectionError", REDIS_ERROR), id="unknown-host"),
            pytest.param(("AuthenticationError", f"invalid username-password pair for {REDIS_ERROR}"), id="auth"),
            pytest.param(("TimeoutError", f"Timeout connecting to {REDIS_ERROR}"), id="timeout"),
        ],
    )
    async def test_a_failed_check_answers_a_fixed_text(self, health, redis_answers, error):
        clients = redis_answers(redis_error(*error))

        with structlog.testing.capture_logs() as logged:
            answer = await health.check_redis()

        assert answer == {"status": "unhealthy", "error": "Redis check failed"}
        assert len(clients) == 1
        assert leaked(repr(logged)) == []
        assert [(entry["event"], entry.get("error_type")) for entry in logged] == [
            ("Redis health check failed", error[0])
        ]

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(lambda: redis_error("ConnectionError", REDIS_REFUSED), id="redis-py"),
            pytest.param(lambda: ConnectionRefusedError(61, "Connection refused"), id="os-error"),
        ],
    )
    async def test_redis_refusing_the_connection_is_not_running(self, health, redis_answers, error):
        redis_answers(error())

        with structlog.testing.capture_logs() as logged:
            answer = await health.check_redis()

        assert answer == {"status": "unavailable", "error": "Redis not running"}
        assert leaked(repr(logged)) == []

    async def test_a_healthy_redis_answers_as_before(self, health, redis_answers):
        clients = redis_answers(None)

        answer = await health.check_redis()

        assert answer["status"] == "healthy"
        assert set(answer) == {"status", "latency_ms"}
        assert clients[0].closed


# ---------------------------------------------------------------------------
# The routes, as a caller without a session sees them
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def client(health):
    """An app with the health router, mounted where main.py mounts it; the session fails like DATABASE_ERROR."""
    app = FastAPI()
    app.include_router(health.router)
    session = FakeSession(OperationalError(DATABASE_ERROR))

    async def _get_session():
        yield session

    app.dependency_overrides[health.get_session] = _get_session
    async with _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://testserver"
    ) as http:
        yield http


class TestTheRoutes:
    async def test_ready_says_which_check_failed_and_nothing_else(self, client, redis_answers):
        redis_answers(redis_error("ConnectionError", REDIS_ERROR))

        response = await client.get("/health/ready")

        assert response.status_code == 503
        assert leaked(response.text) == []
        body = response.json()
        assert body["status"] == "not_ready"
        assert body["checks"] == {
            "database": {"status": "unhealthy", "error": "Database check failed"},
            "redis": {"status": "unhealthy", "error": "Redis check failed"},
        }

    async def test_detailed_says_which_check_failed_and_nothing_else(self, client, redis_answers):
        redis_answers(redis_error("ConnectionError", REDIS_REFUSED))

        response = await client.get("/health/detailed")

        assert response.status_code == 200
        assert leaked(response.text) == []
        body = response.json()
        assert body["status"] == "unhealthy"
        assert body["checks"] == {
            "database": {"status": "unhealthy", "error": "Database check failed"},
            "redis": {"status": "unavailable", "error": "Redis not running"},
            # Since step worker-b (tests/test_r3b_worker_b_health.py)
            "worker": {"status": "unknown", "last_job_seconds_ago": None},
            "beat": {"status": "unknown", "last_sent_seconds_ago": None},
            "scheduled_tasks": {"status": "unknown", "overdue": []},
        }

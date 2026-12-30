"""
GET /health/detailed shows whether the Celery worker takes jobs and beat sends them (BUG-939, 2026-12-23).

From 2026-09-05 to 2026-10-17 staging's worker took no job, and every health check stayed green: they
asked the database and Redis only. checks.worker and checks.beat say how long ago each left its mark
(workers/heartbeat.py), and more than 15 minutes make the whole answer "degraded".

checks.scheduled_tasks lists the overdue tasks of beat's schedule (BUG-940, workers/schedule_watch.py).

health.py is loaded from its file, with stand-ins for the sign-in, the database session and the Redis
client, and a clock that stands still.
"""

import importlib
import importlib.util
import json
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

# The class itself, kept before any test replaces httpx.AsyncClient
_REAL_ASYNC_CLIENT = httpx.AsyncClient

HEALTH_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "health.py"
NOW = 1_766_500_000
MINUTE = 60


class FakeRedis:
    """Redis with what the worker and beat leave there. `errors` names the commands that fail."""

    def __init__(self):
        self.marks = {}
        self.errors = {}
        self.clients = []  # the options each client was made with

    def from_url(self, url, **options):
        client = SimpleNamespace(ping=self._answers("ping"), mget=self._answers("mget"), aclose=self._closes(options))
        self.clients.append(options)
        return client

    def _answers(self, command):
        async def answer(*keys):
            if command in self.errors:
                raise self.errors[command]
            return [self.marks.get(key) for key in keys]

        return answer

    def _closes(self, options):
        async def close():
            options["closed"] = True

        return close


@pytest.fixture
def redis_(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(importlib.import_module("redis.asyncio"), "from_url", fake.from_url)
    return fake


@pytest.fixture
def database():
    return SimpleNamespace(error=None)


@pytest.fixture
def health(mock_core_config, monkeypatch, database):
    async def execute(statement):
        if database.error:
            raise database.error

    async def get_session():
        yield SimpleNamespace(execute=execute)

    deps, session = types.ModuleType("core.deps"), types.ModuleType("db.session")
    deps.require_admin = lambda: None
    session.get_session = get_session
    monkeypatch.setitem(sys.modules, "core.deps", deps)
    monkeypatch.setitem(sys.modules, "db.session", session)
    settings = {"APP_VERSION": "1", "ENVIRONMENT": "test", "DEBUG": False, "SENTRY_DSN": "", "LOG_LEVEL": "INFO"}
    mock_core_config.settings = SimpleNamespace(REDIS_URL="redis://localhost:6379/15", **settings)
    heartbeat = importlib.import_module("workers.heartbeat")
    monkeypatch.setattr(heartbeat, "time", SimpleNamespace(time=lambda: NOW + 0.5))

    spec = importlib.util.spec_from_file_location("r3b_worker_b_health_routes", HEALTH_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.START_TIME = datetime.now(UTC) - timedelta(minutes=14)  # the API has been up for less than 15 minutes
    return module


@pytest.fixture
def get(health):
    """get(path): the answer of a route of the health router, as a caller without a session sees it."""
    app = FastAPI()
    app.include_router(health.router)

    async def get(path):
        transport = httpx.ASGITransport(app=app)
        async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://testserver") as client:
            return await client.get(path)

    return get


def leave_marks(redis_, worker, beat):
    """Marks that are so many seconds old."""
    redis_.marks = {"ssp:worker:last_job_at": str(NOW - worker), "ssp:beat:last_sent_at": str(NOW - beat)}


@pytest.mark.parametrize(
    ("worker", "beat", "worker_status", "beat_status", "overall"),
    [
        (40, 100, "healthy", "healthy", "healthy"),
        (15 * MINUTE, 15 * MINUTE, "healthy", "healthy", "healthy"),
        (15 * MINUTE + 1, 100, "stale", "healthy", "degraded"),  # staging, 2026-09-05
        (15 * MINUTE + 1, 15 * MINUTE + 1, "stale", "stale", "degraded"),
        (40, 42 * 24 * 60 * MINUTE, "healthy", "stale", "degraded"),
    ],
)
async def test_how_long_ago_a_job_was_taken_and_sent(
    get, redis_, health, worker, beat, worker_status, beat_status, overall
):
    health.START_TIME -= timedelta(days=2)
    leave_marks(redis_, worker, beat)

    answer = await get("/health/detailed")

    assert answer.status_code == 200
    body = answer.json()
    assert body["status"] == overall
    assert body["checks"]["worker"] == {"status": worker_status, "last_job_seconds_ago": worker}
    assert body["checks"]["beat"] == {"status": beat_status, "last_sent_seconds_ago": beat}
    assert body["checks"]["redis"]["status"] == "healthy"


async def test_no_mark_yet_is_unknown(get, redis_):
    # A new deployment with a new Redis: beat's first job comes within 5 minutes.
    body = (await get("/health/detailed")).json()

    assert body["checks"]["worker"] == {"status": "unknown", "last_job_seconds_ago": None}
    assert body["checks"]["beat"] == {"status": "unknown", "last_sent_seconds_ago": None}
    assert body["status"] == "healthy"


async def test_marks_from_before_the_start_are_unknown(get, redis_):
    # A new deployment after a stop of 40 minutes: whoever watched it was told that the worker stood still.
    leave_marks(redis_, worker=40 * MINUTE, beat=40 * MINUTE)

    body = (await get("/health/detailed")).json()

    assert body["checks"]["worker"] == {"status": "unknown", "last_job_seconds_ago": 40 * MINUTE}
    assert body["checks"]["beat"] == {"status": "unknown", "last_sent_seconds_ago": 40 * MINUTE}
    assert body["status"] == "healthy"


async def test_no_mark_after_15_minutes_is_stale(get, redis_, health):
    # Redis has lost its data, or the marks have expired (they are kept for 7 days; staging's worker
    # stood still for 42): a worker that takes no job must not turn green again.
    health.START_TIME -= timedelta(minutes=2)
    leave_marks(redis_, worker=0, beat=100)
    del redis_.marks["ssp:worker:last_job_at"]

    body = (await get("/health/detailed")).json()

    assert body["checks"]["worker"] == {"status": "stale", "last_job_seconds_ago": None}
    assert body["checks"]["beat"] == {"status": "healthy", "last_sent_seconds_ago": 100}
    assert body["status"] == "degraded"


async def test_without_redis_both_are_unknown_and_it_is_not_asked_twice(get, redis_, health):
    health.START_TIME -= timedelta(days=2)
    leave_marks(redis_, worker=40, beat=100)
    redis_.errors["ping"] = ConnectionRefusedError(61, "Connection refused")

    answer = await get("/health/detailed")

    assert answer.status_code == 200
    body = answer.json()
    assert (body["checks"]["worker"]["status"], body["checks"]["beat"]["status"]) == ("unknown", "unknown")
    assert body["status"] == "degraded"
    assert len(redis_.clients) == 1  # its answer takes up to 1 s: the caller waits once


async def test_marks_that_cannot_be_read_are_unknown_and_the_answer_says_no_more(get, redis_, health):
    health.START_TIME -= timedelta(days=2)
    redis_.errors["mget"] = TimeoutError("Timeout reading from cache-9c1e.prod.internal.example:6380")

    answer = await get("/health/detailed")

    assert answer.status_code == 200
    assert answer.json()["checks"]["worker"] == {"status": "unknown", "last_job_seconds_ago": None}
    assert answer.json()["checks"]["beat"] == {"status": "unknown", "last_sent_seconds_ago": None}
    assert "cache-9c1e" not in answer.text
    assert "cache-9c1e" not in str(health.logger.mock_calls)


async def test_the_marks_are_read_within_a_second_and_the_connection_is_closed(get, redis_):
    leave_marks(redis_, worker=40, beat=100)

    await get("/health/detailed")

    [_, options] = redis_.clients
    assert (options["socket_connect_timeout"], options["socket_timeout"]) == (1, 1)
    assert options["closed"]


async def test_without_the_database_it_is_unhealthy_as_before(get, redis_, health, database):
    health.START_TIME -= timedelta(days=2)
    leave_marks(redis_, worker=3600, beat=3600)
    database.error = ConnectionRefusedError(61, "Connection refused")

    body = (await get("/health/detailed")).json()

    assert body["status"] == "unhealthy"
    assert body["checks"]["worker"]["status"] == "stale"


async def test_live_and_ready_do_not_ask_for_the_marks(get, redis_):
    # Railway restarts a container that is not live: a stuck worker is no reason to stop the API with it.
    leave_marks(redis_, worker=3600, beat=3600)

    live, ready = await get("/health/live"), await get("/health/ready")

    assert (live.status_code, live.json()) == (200, {"status": "alive"})
    assert (ready.status_code, ready.json()["status"]) == (200, "ready")
    assert set(ready.json()["checks"]) == {"database", "redis"}
    assert len(redis_.clients) == 1  # the ping of /ready


# =====================================================================
# The overdue tasks of the schedule (BUG-940)
# =====================================================================

FOUND = "ssp:schedule:found"


def entry(task, missed, succeeded_at):
    return {"task": task, "missed": missed, "told": None, "succeeded_at": succeeded_at}


OVERDUE = json.dumps(
    {
        "evaluate-alerts": entry("alerts.evaluate_configurations", [NOW - 900, NOW - 600], NOW - 1200),
        "process-mentions": entry("ingestion.process_pending_mentions", [NOW - 600], NOW - 700),  # one missed run
        "ie-weekly-calibration": entry("ie.weekly_calibration", [NOW - 700_000, NOW - 95_200], None),
    }
)


async def test_the_overdue_tasks_are_listed_and_make_the_answer_degraded(get, redis_):
    leave_marks(redis_, worker=40, beat=100)
    redis_.marks[FOUND] = OVERDUE

    answer = await get("/health/detailed")

    assert answer.status_code == 200
    assert answer.json()["status"] == "degraded"
    assert answer.json()["checks"]["scheduled_tasks"] == {
        "status": "overdue",
        "overdue": [
            {"task": "alerts.evaluate_configurations", "last_success_seconds_ago": 1200},
            {"task": "ie.weekly_calibration", "last_success_seconds_ago": None},
        ],
    }


async def test_an_overdue_task_changes_no_other_health_check(get, redis_):
    before = [(await get(path)).json() for path in ("/health/live", "/health/ready", "/health")]
    leave_marks(redis_, worker=40, beat=100)
    redis_.marks[FOUND] = OVERDUE

    for path, answer in zip(("/health/live", "/health/ready", "/health"), before, strict=True):
        now = await get(path)
        assert (now.status_code, now.json()["status"], set(now.json())) == (200, answer["status"], set(answer)), path


@pytest.mark.parametrize(
    ("found", "beat", "status", "overall"),
    [
        ("{}", 100, "healthy", "healthy"),
        (None, 100, "unknown", "healthy"),  # beat has not looked yet
        (OVERDUE, 15 * MINUTE + 1, "unknown", "degraded"),  # beat sends no jobs: it judges nothing either
        ("not what this version writes", 100, "healthy", "healthy"),
    ],
)
async def test_what_is_known_of_the_schedule(get, health, redis_, found, beat, status, overall):
    health.START_TIME -= timedelta(hours=1)  # up for long enough to judge beat's old mark
    leave_marks(redis_, worker=40, beat=beat)
    redis_.marks[FOUND] = found

    body = (await get("/health/detailed")).json()

    assert body["checks"]["scheduled_tasks"] == {"status": status, "overdue": []}
    assert body["status"] == overall


@pytest.mark.parametrize("command", ["ping", "mget"])
async def test_without_redis_nothing_is_overdue(get, redis_, command):
    leave_marks(redis_, worker=40, beat=100)
    redis_.marks[FOUND] = OVERDUE
    redis_.errors[command] = ConnectionRefusedError(61, "Connection refused")

    body = (await get("/health/detailed")).json()

    assert body["checks"]["scheduled_tasks"] == {"status": "unknown", "overdue": []}

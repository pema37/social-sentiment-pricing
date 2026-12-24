"""
The sentiment task routes (api/v1/routes/sentiment/tasks.py), through the real routes. Round 3b,
step small-a (2026-12-21).

GET /api/v1/sentiment/tasks/{task_id} answered the status and the result of any task id to any
signed-in user, and for a failed task put str(result.result), the task's exception text, into
the answer. Now:

  * POST /fetch/{product_id} and POST /process record who queued the task, before it is
    queued: the user's id under "sentiment-task-owner:<task_id>" in Redis (the store of
    core/ws_tickets.py), for as long as Celery keeps the task's result (celery_app's
    result_expires). When it cannot be recorded, nothing is queued and the answer is 503;
  * GET /tasks/{task_id} answers the user who queued the task (an ADMIN: any task these
    routes queued), and 404 for any other task id: another user's, one that was never
    recorded, or one that cannot be a task id (Redis is not asked). When the owner cannot be
    read (Redis down or too slow), 503 with a fixed text: no result is ever shown without
    that check;
  * a failed task answers the fixed "Task failed"; the task id and the exception's type are
    logged, never its text.

Replaced: who is signed in, the database session, Redis (a stand-in client), Celery's result
store (AsyncResult) and the queue (the tasks' apply_async). The route module is loaded from its
file on the real settings (run with test values in the environment and without backend/.env,
as CI does). Nothing leaves the process.
"""

import asyncio
import contextlib
import importlib
import importlib.util
import json
import logging
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

# The first test pays for importing the models, the database layer and Celery.
pytestmark = pytest.mark.timeout(180)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "sentiment" / "tasks.py"
ROUTE_MODULE = "r3b_small_a_task_owner_tests_tasks"
SECRET = "SECRET-exception-text redis://user:pw@cache.internal:6379\r\nINFO forged"

OWNER = SimpleNamespace(id=uuid.UUID("0b6f4a52-3c1e-4d8a-9f27-5e0c8d1b2a43"), role="USER")
OTHER = SimpleNamespace(id=uuid.UUID("7d2c9e10-4b5a-4f63-8e21-c3a9b0d4f5e6"), role="USER")
ADMIN = SimpleNamespace(id=uuid.UUID("5a1e3c7d-9b2f-4e68-a0d4-c6b8e2f1a3d5"), role="ADMIN")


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
    """tasks.py on freshly imported application modules; the set-aside copies are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not here,
        # whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location(ROUTE_MODULE, ROUTE_FILE)
        module = importlib.util.module_from_spec(spec)
        sys.modules[ROUTE_MODULE] = module
        spec.loader.exec_module(module)
        yield SimpleNamespace(
            tasks=module,
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            session=importlib.import_module("db.session"),
            celery=importlib.import_module("workers.celery_app"),
        )
    finally:
        sys.modules.pop(ROUTE_MODULE, None)
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


# ---------------------------------------------------------------------------
# Stand-ins
# ---------------------------------------------------------------------------


class FakeRedis:
    """redis.asyncio.Redis as the routes use it (set with ex, get answering bytes); `failure` is raised by every call."""

    def __init__(self):
        self.values: dict[str, bytes] = {}
        self.expiries: dict[str, object] = {}
        self.calls: list[tuple] = []
        self.failure: BaseException | None = None
        self.delay = 0.0

    async def _answer(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.failure is not None:
            raise self.failure

    async def set(self, key, value, ex=None, **options):
        self.calls.append(("set", key))
        await self._answer()
        self.values[key] = value.encode() if isinstance(value, str) else value
        self.expiries[key] = ex
        return True

    async def get(self, key):
        self.calls.append(("get", key))
        await self._answer()
        return self.values.get(key)


class Results:
    """celery.result.AsyncResult for the route: each task id's status, result and progress, PENDING when unknown."""

    def __init__(self):
        self.states: dict[str, tuple] = {}
        self.asked: list[str] = []

    def __call__(self, task_id, *args, **kwargs):
        self.asked.append(task_id)
        status, result, info = self.states.get(task_id, ("PENDING", None, None))
        return SimpleNamespace(id=task_id, status=status, state=status, result=result, info=info)


class Session:
    """The route's database session: the product query finds the product when `owner` owns it."""

    def __init__(self, world):
        self.world = world

    async def execute(self, statement):
        found = self.world.product if self.world.user.id == self.world.product_owner.id else None
        return SimpleNamespace(scalar_one_or_none=lambda: found)


class World:
    def __init__(self, route, monkeypatch):
        self.route = route
        self.redis = FakeRedis()
        self.results = Results()
        self.queued: list[dict] = []
        self.user = OWNER
        self.product_owner = OWNER
        self.product = SimpleNamespace(id=uuid.uuid4(), user_id=OWNER.id)
        tasks = route.tasks
        monkeypatch.setattr(tasks, "_owner_store", lambda: self.redis, raising=False)
        monkeypatch.setattr(tasks, "AsyncResult", self.results)
        monkeypatch.setattr(tasks.fetch_for_product, "apply_async", self._queue("fetch_for_product"))
        monkeypatch.setattr(tasks.process_pending_mentions, "apply_async", self._queue("process_pending_mentions"))

    def _queue(self, name):
        def apply_async(args=None, kwargs=None, task_id=None, **options):
            task_id = task_id or str(uuid.uuid4())
            self.queued.append({"task": name, "args": list(args or []), "kwargs": dict(kwargs or {}), "id": task_id})
            return SimpleNamespace(id=task_id)

        return apply_async

    def app(self) -> FastAPI:
        app = FastAPI()
        app.state.limiter = self.route.rate_limit.limiter
        app.include_router(self.route.tasks.router, prefix="/api/v1/sentiment")
        app.dependency_overrides[self.route.deps.get_current_user] = lambda: self.user
        app.dependency_overrides[self.route.session.get_session] = lambda: Session(self)
        return app

    async def call(self, method: str, path: str, user=None) -> httpx.Response:
        self.user = user or self.user
        self.route.rate_limit.limiter.reset()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app(), raise_app_exceptions=False),
            base_url="https://api.actualprice.test",
        ) as client:
            return await client.request(method, f"/api/v1/sentiment{path}")

    async def fetch(self, user=OWNER) -> httpx.Response:
        return await self.call("POST", f"/fetch/{self.product.id}", user)

    async def status(self, task_id: str, user=OWNER) -> httpx.Response:
        return await self.call("GET", f"/tasks/{task_id}", user)


@pytest.fixture
def world(route, monkeypatch):
    return World(route, monkeypatch)


def owner_key(task_id: str) -> str:
    return f"sentiment-task-owner:{task_id}"


# ---------------------------------------------------------------------------
# Queueing records the owner
# ---------------------------------------------------------------------------


class TestQueueing:
    async def test_fetch_records_the_owner_before_the_task_is_queued(self, world, route):
        response = await world.fetch()

        assert response.status_code == 200, response.text
        task_id = response.json()["task_id"]
        assert [entry["id"] for entry in world.queued] == [task_id]
        assert world.queued[0]["args"] == [str(world.product.id)]
        assert world.redis.values[owner_key(task_id)] == str(OWNER.id).encode()
        assert world.redis.expiries[owner_key(task_id)] == route.celery.celery_app.conf.result_expires == 86400
        assert world.redis.calls[0] == ("set", owner_key(task_id))
        assert response.json()["check_status_url"] == f"/api/v1/sentiment/tasks/{task_id}"

    async def test_process_records_the_admin_who_queued_it(self, world):
        response = await world.call("POST", "/process?batch_size=20", ADMIN)

        assert response.status_code == 200, response.text
        task_id = response.json()["task_id"]
        assert world.queued == [
            {
                "task": "process_pending_mentions",
                "args": [20],
                "kwargs": {"user_id": str(ADMIN.id)},
                "id": task_id,
            }
        ]
        assert world.redis.values[owner_key(task_id)] == str(ADMIN.id).encode()

    async def test_process_is_still_for_admins_only(self, world):
        response = await world.call("POST", "/process", OWNER)

        assert response.status_code == 403
        assert world.queued == [] and world.redis.calls == []

    async def test_another_users_product_is_still_not_found(self, world):
        world.product_owner = OTHER

        response = await world.fetch(OWNER)

        assert response.status_code == 404
        assert world.queued == [] and world.redis.calls == []

    @pytest.mark.parametrize(
        ("path", "user"), [("/fetch/{product}", OWNER), ("/process", ADMIN)], ids=["fetch", "process"]
    )
    async def test_when_the_owner_cannot_be_recorded_nothing_is_queued(self, world, caplog, path, user):
        world.redis.failure = ConnectionError(SECRET)

        with caplog.at_level(logging.DEBUG):
            response = await world.call("POST", path.format(product=world.product.id), user)

        assert response.status_code == 503
        assert world.queued == []
        assert "SECRET" not in response.text and "cache.internal" not in response.text
        assert "SECRET" not in caplog.text and "cache.internal" not in caplog.text
        assert "ConnectionError" in caplog.text


# ---------------------------------------------------------------------------
# Reading a task's status
# ---------------------------------------------------------------------------


class TestReadingAStatus:
    async def test_the_owner_reads_the_task(self, world):
        task_id = (await world.fetch()).json()["task_id"]
        world.results.states[task_id] = ("SUCCESS", {"status": "success", "mentions_saved": 3}, None)

        response = await world.status(task_id, OWNER)

        assert response.status_code == 200
        assert response.json() == {
            "task_id": task_id,
            "status": "SUCCESS",
            "message": "Task completed successfully",
            "result": {"status": "success", "mentions_saved": 3},
        }

    async def test_the_owner_reads_its_progress(self, world):
        task_id = (await world.fetch()).json()["task_id"]
        world.results.states[task_id] = ("FETCHING", None, {"keywords": ["widget"]})

        response = await world.status(task_id, OWNER)

        assert response.json()["progress"] == {"keywords": ["widget"]}

    async def test_another_user_gets_404(self, world):
        task_id = (await world.fetch()).json()["task_id"]
        world.results.states[task_id] = ("SUCCESS", {"product_name": "Secret Widget"}, None)

        response = await world.status(task_id, OTHER)

        assert response.status_code == 404
        assert response.json()["detail"] == "Task not found"
        assert "Secret Widget" not in response.text
        assert world.results.asked == []  # Celery's result store is not even asked

    async def test_an_admin_reads_any_task_these_routes_queued(self, world):
        task_id = (await world.fetch()).json()["task_id"]
        world.results.states[task_id] = ("SUCCESS", {"mentions_saved": 1}, None)

        response = await world.status(task_id, ADMIN)

        assert response.status_code == 200
        assert response.json()["result"] == {"mentions_saved": 1}

    @pytest.mark.parametrize("user", [OWNER, ADMIN], ids=["user", "admin"])
    async def test_a_task_never_recorded_is_404_for_everyone(self, world, user):
        task_id = str(uuid.uuid4())  # another kind of task, or queued before owners were recorded
        world.results.states[task_id] = ("SUCCESS", {"anything": True}, None)

        response = await world.status(task_id, user)

        assert response.status_code == 404
        assert world.results.asked == []

    @pytest.mark.parametrize(
        "task_id", ["not-a-task", "0B6F4A52-3C1E-4D8A-9F27-5E0C8D1B2A43", "x" * 300, "%0d%0aINFO forged"]
    )
    async def test_what_cannot_be_a_task_id_is_404_without_asking_redis(self, world, task_id):
        response = await world.status(task_id, ADMIN)

        assert response.status_code == 404
        assert world.redis.calls == [] and world.results.asked == []

    async def test_a_failed_task_shows_no_exception_text(self, world, caplog):
        task_id = (await world.fetch()).json()["task_id"]
        world.results.states[task_id] = ("FAILURE", RuntimeError(SECRET), None)

        with caplog.at_level(logging.DEBUG):
            response = await world.status(task_id, OWNER)

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "FAILURE"
        assert body["message"] == "Task failed"
        assert "SECRET" not in response.text and "cache.internal" not in response.text
        lines = [record.getMessage() for record in caplog.records if record.name == ROUTE_MODULE]
        assert any(task_id in line and "RuntimeError" in line for line in lines), lines
        assert "SECRET" not in caplog.text

    async def test_an_unreachable_redis_gives_503(self, world, caplog):
        task_id = (await world.fetch()).json()["task_id"]
        world.results.states[task_id] = ("SUCCESS", {"mentions_saved": 3}, None)
        world.redis.failure = ConnectionError(SECRET)

        with caplog.at_level(logging.DEBUG):
            response = await world.status(task_id, OWNER)

        assert response.status_code == 503
        assert "mentions_saved" not in response.text
        assert "SECRET" not in response.text and "cache.internal" not in response.text
        assert "SECRET" not in caplog.text and "cache.internal" not in caplog.text
        assert world.results.asked == []
        # Admins too: no result without the check.
        assert (await world.status(task_id, ADMIN)).status_code == 503

    async def test_a_redis_too_slow_to_answer_gives_503(self, world, route, monkeypatch):
        task_id = (await world.fetch()).json()["task_id"]
        monkeypatch.setattr(route.tasks, "OWNER_STORE_TIMEOUT_SECONDS", 0.05)
        world.redis.delay = 1.0

        response = await world.status(task_id, OWNER)

        assert response.status_code == 503

    async def test_the_answers_hold_no_exception_text_anywhere(self, world):
        """The 503 and 404 answers are fixed texts."""
        task_id = (await world.fetch()).json()["task_id"]
        world.redis.failure = ConnectionError(SECRET)
        unavailable = await world.status(task_id, OWNER)
        world.redis.failure = None
        missing = await world.status(str(uuid.uuid4()), OWNER)

        assert json.loads(unavailable.text)["detail"] and "SECRET" not in unavailable.text
        assert missing.json() == {"detail": "Task not found"}

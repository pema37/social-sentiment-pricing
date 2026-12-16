"""
GET /api/v1/intelligence/calibration?days=N, through the real route (BUG-479, fixed 2026-12-11),
on the recommendation_outcomes table (fixed 2026-12-11).

The Intelligence page has a 30/60/90-day selector, but the calibration chart's request took
only category_id and _get_calibration_reports had no date filter: the report always covered
every outcome (the latest 500), whatever the selector said (BUG-479). And the report read
pricing_outcomes, pricing_recommendations and pricing_impacts, tables that no migration
creates: on a database built by the migrations every report was calibration_method "error".
It now reads recommendation_outcomes, the feedback-loop table (migration ie001):

  * counted: the signed-in user's outcomes whose price was applied (merchant_decision
    accepted, modified or auto_applied) and whose 7-day revenue lift (revenue_lift_7d,
    a percentage) is measured; rejected, expired and pending decisions are not;
  * the confidence is original_confidence (0-1); a success is a 7-day revenue lift above 0;
  * category_id compares product_category (products.category when the decision was made);
  * days=N (1-365) counts only outcomes created in the last N days
    (recommendation_outcomes.created_at >= now - N days, sent to Postgres as a timestamptz);
    without days the report covers every outcome, as before; so does the dashboard's
    recent_calibration; the latest 500 either way;
  * days outside 1-365, or not a whole number, is answered 422 and the database is not asked;
  * no rows: "insufficient_data"; a database error: "error", and only the error's type is
    logged (not the statement or its parameters);
  * the route still needs a signed-in user and answers with the same list of reports.

The database is SQLite in memory (aiosqlite) with recommendation_outcomes created from the
real model metadata (models.recommendation_outcome), as tests/test_price_apply_guards.py does,
with stand-ins for what the models get from Postgres (JSONB, UUID, timestamptz). How asyncpg
receives the cutoff is checked on the statement compiled for Postgres. The route module is
loaded from its file on the real settings (run with test values in the environment and
without backend/.env, as CI does). Replaced: the database session and who is signed in.
"""

import contextlib
import importlib
import importlib.util
import logging
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import asyncpg as postgresql_asyncpg
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so the foreign keys of recommendation_outcomes resolve
from models.recommendation_outcome import RecommendationOutcome

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

# The first test pays for importing the models and the database layer.
pytestmark = pytest.mark.timeout(180)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "intelligence.py"
ROUTE_MODULE = "intelligence_calibration_days_tests_intelligence"

USER = uuid.UUID("0b6f4a52-3c1e-4d8a-9f27-5e0c8d1b2a43")
OTHER_USER = uuid.UUID("7d2c9e10-4b5a-4f63-8e21-c3a9b0d4f5e6")

REPORT_FIELDS = {
    "category_id",
    "sample_count",
    "pearson_r",
    "calibration_method",
    "confidence_bands",
    "is_reliable",
    "overconfidence_score",
    "last_calibrated",
}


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
    """intelligence.py on freshly imported application modules (other test files' copies may hold
    their stand-ins); the set-aside copies are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not here,
        # whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location(ROUTE_MODULE, ROUTE_FILE)
        module = importlib.util.module_from_spec(spec)
        sys.modules[ROUTE_MODULE] = module
        spec.loader.exec_module(module)
        yield SimpleNamespace(
            intelligence=module,
            deps=importlib.import_module("core.deps"),
            session=importlib.import_module("db.session"),
        )
    finally:
        sys.modules.pop(ROUTE_MODULE, None)
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_price_apply_guards.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    # A column declared UUID has NUMERIC affinity in SQLite: an all-digit id would be
    # stored as a number. Text keeps the 32 hex characters SQLAlchemy binds.
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres timestamptz behaves: store UTC, return aware UTC."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


# ---------------------------------------------------------------------------
# The outcomes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """One recommendation the merchant decided on, and what its price change did."""

    age: timedelta  # how long before now the outcome was recorded (created_at)
    confidence: float  # original_confidence
    lift_7d: float | None = 4.0  # revenue_lift_7d, a percentage; None: not measured yet
    decision: str = "accepted"  # merchant_decision
    category: str | None = "cat-a"  # product_category
    user_id: uuid.UUID = USER


@pytest_asyncio.fixture
async def database():
    """A fresh in-memory database per test holding recommendation_outcomes, from the model."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[RecommendationOutcome.__table__])
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def add(*outcomes: Outcome, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        async with sessions() as db:
            for outcome in outcomes:
                created = now - outcome.age
                db.add(
                    RecommendationOutcome(
                        user_id=outcome.user_id,
                        recommendation_id=uuid.uuid4(),
                        product_id=uuid.uuid4(),
                        price_before=Decimal("50.00"),
                        price_after=Decimal("52.00"),
                        price_change_percent=Decimal("4.00"),
                        original_confidence=Decimal(str(outcome.confidence)),
                        merchant_decision=outcome.decision,
                        revenue_lift_7d=outcome.lift_7d,
                        product_category=outcome.category,
                        measurement_status="measured_7d" if outcome.lift_7d is not None else "decision_recorded",
                        measurement_window_hours=0,
                        price_applied_at=created,
                        decided_at=created,
                        measured_at=created,
                        created_at=created,
                    )
                )
            await db.commit()

    yield SimpleNamespace(add=add, sessions=sessions)
    await engine.dispose()


class RecordingSession:
    """Stands in for the request's AsyncSession: records each statement, answers no rows."""

    def __init__(self, error: Exception | None = None):
        self.executed: list[tuple] = []
        self.error = error

    async def execute(self, statement, params=None):
        self.executed.append((statement, params))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(all=lambda: [], fetchall=lambda: [])


@pytest_asyncio.fixture
async def get(route, database):
    """get(path, signed_in=True, session=None) -> response, from the intelligence routes.

    The request's session comes from the test database unless `session` is given; signed in as
    USER unless signed_in is False (then core.deps.get_current_user decides, with no token)."""
    clients = []

    async def call(path: str, *, signed_in: bool = True, session: RecordingSession | None = None):
        async def request_session():
            if session is not None:
                yield session
                return
            # As db/session.get_session does: one session per request, no commit of its own.
            async with database.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(route.intelligence.router, prefix="/api/v1")
        app.dependency_overrides[route.session.get_session] = request_session
        if signed_in:
            app.dependency_overrides[route.deps.get_current_user] = lambda: SimpleNamespace(id=USER)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="https://api.actualprice.test"
        )
        clients.append(client)
        return await client.get(path)

    yield call
    for client in clients:
        await client.aclose()


def the_report(response) -> dict:
    assert response.status_code == 200, response.text
    reports = response.json()
    assert isinstance(reports, list) and len(reports) == 1
    assert set(reports[0]) == REPORT_FIELDS
    return reports[0]


def band_counts(report: dict) -> dict[str, int]:
    return {band["band"]: band["count"] for band in report["confidence_bands"]}


def band_actuals(report: dict) -> dict[str, float]:
    return {band["band"]: band["actual"] for band in report["confidence_bands"]}


def compiled_for_postgres(statement):
    return statement.compile(dialect=postgresql_asyncpg.dialect())


# Five outcomes of USER, one per confidence band, recorded 2, 20, 45, 200 and 400 days ago.
HISTORY = (
    Outcome(age=timedelta(days=2), confidence=0.82, lift_7d=6.0),
    Outcome(age=timedelta(days=20), confidence=0.64, lift_7d=-3.0),
    Outcome(age=timedelta(days=45), confidence=0.71, lift_7d=2.5),
    Outcome(age=timedelta(days=200), confidence=0.33, lift_7d=1.0),
    Outcome(age=timedelta(days=400), confidence=0.93, lift_7d=-1.5),
)


# ---------------------------------------------------------------------------
# The table it reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_report_is_computed_from_recommendation_outcomes(database, get):
    """Before 2026-12-11 the query named pricing_outcomes, a table this schema does not have,
    and every report came back calibration_method "error"."""
    await database.add(*HISTORY)

    report = the_report(await get("/api/v1/intelligence/calibration"))

    assert report["calibration_method"] == "insufficient_data"  # 5 outcomes: below the 30 a fit needs
    assert report["sample_count"] == 5
    assert report["is_reliable"] is False


@pytest.mark.asyncio
async def test_only_the_tables_the_migrations_create_are_named(get):
    session = RecordingSession()

    response = await get("/api/v1/intelligence/calibration?days=30&category_id=cat-a", session=session)

    assert response.status_code == 200
    [(statement, _params)] = session.executed
    sql = str(compiled_for_postgres(statement))
    assert "recommendation_outcomes" in sql
    assert not re.search(r"pricing_outcomes|pricing_recommendations|pricing_impacts", sql)


# ---------------------------------------------------------------------------
# What is counted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_outcomes_whose_price_was_applied_and_measured_count(database, get):
    """accepted, modified and auto_applied mean the price was applied; rejected, expired and
    pending do not. An applied outcome whose 7-day lift is not measured yet is not counted."""
    await database.add(
        Outcome(age=timedelta(days=3), confidence=0.82, decision="accepted"),
        Outcome(age=timedelta(days=3), confidence=0.64, decision="modified"),
        Outcome(age=timedelta(days=3), confidence=0.45, decision="auto_applied"),
        Outcome(age=timedelta(days=3), confidence=0.33, decision="rejected"),
        Outcome(age=timedelta(days=3), confidence=0.25, decision="expired"),
        Outcome(age=timedelta(days=3), confidence=0.15, decision="pending"),
        Outcome(age=timedelta(days=3), confidence=0.93, decision="accepted", lift_7d=None),
    )

    report = the_report(await get("/api/v1/intelligence/calibration"))

    assert band_counts(report) == {"0.8-0.9": 1, "0.6-0.7": 1, "0.4-0.5": 1}


@pytest.mark.asyncio
async def test_a_success_is_a_7_day_revenue_lift_above_zero(database, get):
    await database.add(
        Outcome(age=timedelta(days=3), confidence=0.81, lift_7d=0.01),
        Outcome(age=timedelta(days=3), confidence=0.82, lift_7d=0.0),
        Outcome(age=timedelta(days=3), confidence=0.83, lift_7d=-0.5),
        Outcome(age=timedelta(days=3), confidence=0.84, lift_7d=25.0),
    )

    report = the_report(await get("/api/v1/intelligence/calibration"))

    [band] = report["confidence_bands"]
    assert band == {"band": "0.8-0.9", "predicted": 0.825, "actual": 0.5, "count": 4}
    assert report["overconfidence_score"] == round(0.825 - 0.5, 4)


@pytest.mark.asyncio
async def test_the_confidence_is_original_confidence(database, get):
    """A confidence of 0 stays 0 (the old query read a missing value as 0.5)."""
    await database.add(
        Outcome(age=timedelta(days=3), confidence=0.0, lift_7d=-2.0),
        Outcome(age=timedelta(days=3), confidence=0.57, lift_7d=3.0),
    )

    report = the_report(await get("/api/v1/intelligence/calibration"))

    assert {band["band"]: band["predicted"] for band in report["confidence_bands"]} == {"0.0-0.1": 0.0, "0.5-0.6": 0.57}


@pytest.mark.asyncio
async def test_category_id_compares_product_category(database, get):
    await database.add(
        Outcome(age=timedelta(days=3), confidence=0.82, category="Electronics"),
        Outcome(age=timedelta(days=3), confidence=0.64, category="Home & Garden"),
        Outcome(age=timedelta(days=3), confidence=0.45, category=None),
    )

    electronics = the_report(await get("/api/v1/intelligence/calibration?category_id=Electronics"))
    everything = the_report(await get("/api/v1/intelligence/calibration"))

    assert band_counts(electronics) == {"0.8-0.9": 1}
    assert electronics["category_id"] == "Electronics"
    assert band_counts(everything) == {"0.8-0.9": 1, "0.6-0.7": 1, "0.4-0.5": 1}
    assert everything["category_id"] is None


@pytest.mark.asyncio
async def test_the_latest_500_count(route, database, get):
    """500 outcomes 1-500 hours old at 0.95 and 3 older ones at 0.15: only the newest 500 count."""
    await database.add(
        *(Outcome(age=timedelta(hours=hours), confidence=0.95) for hours in range(1, 501)),
        *(Outcome(age=timedelta(days=30 + days), confidence=0.15) for days in range(3)),
    )

    report = the_report(await get("/api/v1/intelligence/calibration"))

    assert report["sample_count"] == 500
    assert band_counts(report) == {"0.9-1.0": 500}
    assert report["calibration_method"] == "isotonic"
    assert report["is_reliable"] is True


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("days", "bands"),
    [
        (30, {"0.8-0.9": 1, "0.6-0.7": 1}),
        (60, {"0.8-0.9": 1, "0.6-0.7": 1, "0.7-0.8": 1}),
        (90, {"0.8-0.9": 1, "0.6-0.7": 1, "0.7-0.8": 1}),
        (365, {"0.8-0.9": 1, "0.6-0.7": 1, "0.7-0.8": 1, "0.3-0.4": 1}),
    ],
)
async def test_days_counts_only_the_outcomes_of_that_window(database, get, days, bands):
    await database.add(*HISTORY)

    report = the_report(await get(f"/api/v1/intelligence/calibration?days={days}"))

    assert report["sample_count"] == len(bands)
    assert band_counts(report) == bands
    assert report["category_id"] is None


@pytest.mark.asyncio
async def test_the_window_changes_what_the_report_says(database, get):
    """30 days: one success (0.82) and one failure (0.64). 60 days adds a success at 0.71."""
    await database.add(*HISTORY)

    thirty = the_report(await get("/api/v1/intelligence/calibration?days=30"))
    sixty = the_report(await get("/api/v1/intelligence/calibration?days=60"))

    assert band_actuals(thirty) == {"0.6-0.7": 0.0, "0.8-0.9": 1.0}
    assert thirty["overconfidence_score"] == round(((0.64 - 0) + (0.82 - 1)) / 2, 4)
    assert band_actuals(sixty) == {"0.6-0.7": 0.0, "0.7-0.8": 1.0, "0.8-0.9": 1.0}
    assert sixty["overconfidence_score"] == round(((0.64 - 0) + (0.71 - 1) + (0.82 - 1)) / 3, 4)


@pytest.mark.asyncio
async def test_without_days_every_outcome_counts_as_before(database, get):
    await database.add(*HISTORY)

    report = the_report(await get("/api/v1/intelligence/calibration"))

    assert report["sample_count"] == 5
    assert band_counts(report) == {"0.3-0.4": 1, "0.6-0.7": 1, "0.7-0.8": 1, "0.8-0.9": 1, "0.9-1.0": 1}


@pytest.mark.asyncio
async def test_a_window_without_outcomes_reports_insufficient_data(database, get):
    await database.add(*HISTORY)

    report = the_report(await get("/api/v1/intelligence/calibration?days=1"))

    assert report["sample_count"] == 0
    assert report["calibration_method"] == "insufficient_data"
    assert report["confidence_bands"] == []
    assert report["is_reliable"] is False


@pytest.mark.asyncio
async def test_an_outcome_exactly_days_old_is_in_the_window(route, database, get, monkeypatch):
    now = datetime(2026, 12, 11, 18, 30, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(route.intelligence, "datetime", Clock)
    await database.add(
        Outcome(age=timedelta(days=30), confidence=0.55),
        Outcome(age=timedelta(days=30, seconds=1), confidence=0.15),
        now=now,
    )

    report = the_report(await get("/api/v1/intelligence/calibration?days=30"))

    assert band_counts(report) == {"0.5-0.6": 1}


@pytest.mark.asyncio
async def test_days_keeps_the_other_filters(database, get):
    """Within the window, another merchant's outcome, a rejected recommendation and one whose
    7-day lift is not measured are not counted; with category_id, nor is another category."""
    await database.add(
        Outcome(age=timedelta(days=3), confidence=0.82),
        Outcome(age=timedelta(days=3), confidence=0.64, category="cat-b"),
        Outcome(age=timedelta(days=3), confidence=0.45, decision="modified"),
        Outcome(age=timedelta(days=3), confidence=0.93, user_id=OTHER_USER),
        Outcome(age=timedelta(days=3), confidence=0.33, decision="rejected"),
        Outcome(age=timedelta(days=3), confidence=0.15, lift_7d=None),
        Outcome(age=timedelta(days=50), confidence=0.25),
    )

    everything = the_report(await get("/api/v1/intelligence/calibration?days=30"))
    category = the_report(await get("/api/v1/intelligence/calibration?days=30&category_id=cat-a"))

    assert band_counts(everything) == {"0.8-0.9": 1, "0.6-0.7": 1, "0.4-0.5": 1}
    assert band_counts(category) == {"0.8-0.9": 1, "0.4-0.5": 1}
    assert category["category_id"] == "cat-a"


@pytest.mark.asyncio
async def test_the_dashboards_calibration_still_covers_every_outcome(route, database):
    await database.add(*HISTORY)

    async with database.sessions() as db:
        report = await route.intelligence._get_latest_calibration(db, SimpleNamespace(id=USER))

    assert report.sample_count == 5
    assert report.category_id is None


# ---------------------------------------------------------------------------
# What Postgres is sent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_cutoff_is_sent_to_postgres_as_a_utc_timestamptz(get):
    session = RecordingSession()
    before = datetime.now(UTC)

    response = await get("/api/v1/intelligence/calibration?days=60", session=session)

    after = datetime.now(UTC)
    assert response.status_code == 200
    [(statement, _params)] = session.executed
    compiled = compiled_for_postgres(statement)
    sql = str(compiled)
    assert re.search(r"recommendation_outcomes\.created_at >= \$\d+::TIMESTAMP WITH TIME ZONE", sql), sql
    [cutoff] = [value for value in compiled.params.values() if isinstance(value, datetime)]
    assert cutoff.utcoffset() == timedelta(0)
    assert before - timedelta(days=60) <= cutoff <= after - timedelta(days=60)
    assert USER in compiled.params.values()  # the user's own outcomes only


@pytest.mark.asyncio
async def test_without_days_no_cutoff_is_sent(get):
    session = RecordingSession()

    response = await get("/api/v1/intelligence/calibration?category_id=cat-a", session=session)

    assert response.status_code == 200
    [(statement, _params)] = session.executed
    compiled = compiled_for_postgres(statement)
    assert "created_at >=" not in str(compiled)
    assert not [value for value in compiled.params.values() if isinstance(value, datetime)]
    assert USER in compiled.params.values()
    assert "cat-a" in compiled.params.values()


# ---------------------------------------------------------------------------
# A database error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_database_error_reports_error_and_logs_only_its_type(get, caplog):
    error = OperationalError(
        "SELECT recommendation_outcomes.original_confidence FROM recommendation_outcomes WHERE user_id = $1",
        {"user_id_1": str(USER)},
        Exception("connection to the database was lost"),
    )
    session = RecordingSession(error=error)

    with caplog.at_level(logging.WARNING):
        report = the_report(await get("/api/v1/intelligence/calibration?days=30", session=session))

    assert report["calibration_method"] == "error"
    assert report["sample_count"] == 0
    assert report["is_reliable"] is False
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "OperationalError" in logged
    assert str(USER) not in logged
    assert "SELECT" not in logged
    assert "connection to the database" not in logged


# ---------------------------------------------------------------------------
# Refused requests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("days", ["0", "-30", "366", "1000", "abc", "30.5"])
async def test_days_outside_1_to_365_is_refused_before_the_database_is_asked(get, days):
    session = RecordingSession()

    response = await get(f"/api/v1/intelligence/calibration?days={days}", session=session)

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["query", "days"]]
    assert session.executed == []


@pytest.mark.asyncio
async def test_the_route_still_needs_a_signed_in_user(get):
    session = RecordingSession()

    response = await get("/api/v1/intelligence/calibration?days=30", signed_in=False, session=session)

    assert response.status_code == 401
    assert session.executed == []

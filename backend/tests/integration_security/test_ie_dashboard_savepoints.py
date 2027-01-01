"""
The Intelligence dashboard on PostgreSQL's transaction rules: a failed optional read costs only
its own section (fixed 2026-12-14).

On PostgreSQL an error in a statement aborts the transaction it runs in: every later statement of
that transaction is refused with InFailedSqlTransaction (SQLSTATE 25P02, "current transaction is
aborted, commands ignored until end of transaction block") until ROLLBACK, or ROLLBACK TO
SAVEPOINT naming a savepoint set before the error. GET /api/v1/intelligence/dashboard makes its
reads in one request session: the experiment counts of the health section (bandit_state), the top
categories (mv_category_benchmarks), then the latest calibration report (recommendation_outcomes).
Each read caught its own error and its section fell back (zero counts, [], an "error" report), but
the transaction stayed aborted, so every read after a failed one failed as well. On a database
built by the migrations the categories read always fails (the view migration ie002 creates has none
of the columns the route names but avg_confidence), so recent_calibration was "error" on every
dashboard, however many outcomes there were.

Now each optional read runs in its own SAVEPOINT, which always ends with ROLLBACK TO SAVEPOINT:
a failed read costs only its own section, and the request's transaction stays usable even when the
read caught the database error itself (_get_calibration_reports does). RELEASE SAVEPOINT would be
refused in that case, and SQLAlchemy does not roll back to the savepoint after a refused RELEASE
(test_the_double_and_sqlalchemy_as_on_postgres shows both). The bandit_state read of
GET /intelligence/categories/{id} is optional the same way. Logged: the error's type, never its
text (a database error quotes the statement and its parameters, the user's id among them).

SQLite does not abort a transaction after an error, so these tests run the real routes on SQLite
(aiosqlite) under `PostgresTransaction`, which applies PostgreSQL's rule to every statement the
engine sends. The session is a real AsyncSession, so the savepoints are SQLAlchemy's own. A failing
read is answered by the double with the error PostgreSQL gives for it (the statement is not run).

The tables the route reads with raw SQL are stand-ins: products (its user_id holds the text
PostgreSQL compares with the str(user.id) the route sends), bandit_state, and mv_category_benchmarks
with the columns migration ie002 creates (the routes read those since 2026-12-16; until then they
named columns the view does not have, see test_intelligence_category_benchmarks.py). users,
recommendation_outcomes and price_recommendations come from the models. Since 2026-12-16 an
experiment counts only when its bandit_state pools at least MIN_MERCHANTS merchants' credited
outcomes, so the health read also reads recommendation_outcomes and price_recommendations (in the
same savepoint): cat-a's and cat-b's states are credited with outcomes of enough other merchants.
The signed-in user is read through the request's own session, as core.deps.get_current_user does,
so a section that expired it would turn the dashboard into a 500.
"""

import importlib
import importlib.util
import logging
import re
import sqlite3
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import DateTime, event, inspect, select, text
from sqlalchemy.exc import InternalError, PendingRollbackError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from .conftest import BACKEND_DIR, BACKEND_URL, _TimestampTZ

ROUTE_FILE = BACKEND_DIR / "api" / "v1" / "routes" / "intelligence.py"
ROUTE_MODULE = "ie_dashboard_savepoints_intelligence"

USER = uuid.UUID("5f0c2b7e-8a41-4d36-9c1f-2e7b3a9d6c84")
OTHER_USER = uuid.UUID("c3e9a1d4-7b62-4f05-a8de-19f4b6c27e30")

DASHBOARD = "/api/v1/intelligence/dashboard"


# ---------------------------------------------------------------------------
# PostgreSQL's rule for a transaction after an error
# ---------------------------------------------------------------------------


class InFailedSqlTransaction(sqlite3.InternalError):
    """SQLSTATE 25P02: a statement sent in an aborted transaction (psycopg2's name for it)."""


class UndefinedTable(sqlite3.ProgrammingError):
    """SQLSTATE 42P01."""


class UndefinedColumn(sqlite3.ProgrammingError):
    """SQLSTATE 42703."""


class QueryCanceled(sqlite3.OperationalError):
    """SQLSTATE 57014, e.g. statement_timeout."""


ABORTED = "current transaction is aborted, commands ignored until end of transaction block"

_SAVEPOINT = re.compile(r"\s*SAVEPOINT\s+(\w+)\s*$", re.IGNORECASE)
_RELEASE = re.compile(r"\s*RELEASE\s+SAVEPOINT\s+(\w+)\s*$", re.IGNORECASE)
_ROLLBACK_TO = re.compile(r"\s*ROLLBACK\s+TO\s+SAVEPOINT\s+(\w+)\s*$", re.IGNORECASE)


class PostgresTransaction:
    """
    PostgreSQL's rule for a transaction after an error, applied to every statement an SQLite engine runs.

    After a statement fails, the transaction is aborted: every later statement is refused with
    InFailedSqlTransaction, SAVEPOINT and RELEASE SAVEPOINT included, until the transaction ends
    (ROLLBACK; COMMIT, which PostgreSQL turns into a rollback) or ROLLBACK TO SAVEPOINT names a
    savepoint that exists (it was set before the error: none can be set after it). ROLLBACK TO keeps
    that savepoint and drops the later ones; RELEASE drops it and the later ones. SQLite itself goes
    on after an error, as if nothing had happened.

    fail(marker, error, message): from then on every statement containing `marker` fails with
    error(message), the way the server answers it (the statement is not run). `sent`: every statement,
    in order; `refused`: those refused because the transaction was aborted.
    """

    def __init__(self):
        self.sent: list[str] = []
        self.refused: list[str] = []
        self.aborted = False
        self.savepoints: list[str] = []
        self._failures: list[tuple[str, type[Exception], str]] = []

    def fail(self, marker: str, error: type[Exception], message: str) -> None:
        self._failures.append((marker, error, message))

    def attach(self, engine) -> None:
        sync_engine = engine.sync_engine

        @event.listens_for(sync_engine, "connect")
        def _sqlalchemy_begins(dbapi_connection, _record):
            # SQLAlchemy's recipe for SAVEPOINT on SQLite: the driver must not open or end
            # transactions on its own; SQLAlchemy sends BEGIN (below).
            dbapi_connection.isolation_level = None

        @event.listens_for(sync_engine, "begin")
        def _begin(connection):
            connection.exec_driver_sql("BEGIN")

        @event.listens_for(sync_engine, "do_execute")
        def _execute(cursor, statement, parameters, _context):
            self._run(statement, lambda: cursor.execute(statement, parameters))
            return True

        @event.listens_for(sync_engine, "do_execute_no_params")
        def _execute_no_params(cursor, statement, _context):
            self._run(statement, lambda: cursor.execute(statement))
            return True

        @event.listens_for(sync_engine, "do_executemany")
        def _executemany(cursor, statement, parameters, _context):
            self._run(statement, lambda: cursor.executemany(statement, parameters))
            return True

        @event.listens_for(sync_engine, "commit")
        @event.listens_for(sync_engine, "rollback")
        def _ended(_connection):
            self.aborted = False
            self.savepoints.clear()

    def _run(self, statement: str, execute) -> None:
        self.sent.append(statement)
        rollback_to = _ROLLBACK_TO.match(statement)
        if self.aborted and not (rollback_to and rollback_to.group(1) in self.savepoints):
            self.refused.append(statement)
            raise InFailedSqlTransaction(ABORTED)
        for marker, error, message in self._failures:
            if marker in statement:
                self.aborted = True
                raise error(message)
        try:
            execute()
        except Exception:
            self.aborted = True
            raise
        if savepoint := _SAVEPOINT.match(statement):
            self.savepoints.append(savepoint.group(1))
        elif release := _RELEASE.match(statement):
            del self.savepoints[self._last(release.group(1)) :]
        elif rollback_to:
            del self.savepoints[self._last(rollback_to.group(1)) + 1 :]
            self.aborted = False

    def _last(self, name: str) -> int:
        return len(self.savepoints) - 1 - self.savepoints[::-1].index(name)


# ---------------------------------------------------------------------------
# The route, the database, the requests
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def intelligence(real_application_modules):
    """api/v1/routes/intelligence.py, loaded from its file on the real application modules."""
    spec = importlib.util.spec_from_file_location(ROUTE_MODULE, ROUTE_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[ROUTE_MODULE] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(ROUTE_MODULE, None)


STAND_IN_TABLES = (
    # products, which the route reads with raw SQL. On PostgreSQL user_id is a uuid compared with
    # the text str(user.id) the route sends; here it holds that text.
    "CREATE TABLE products (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, category TEXT)",
    # bandit_state (migrations ie003 and restore_tables_001), raw SQL only: it has no model.
    "CREATE TABLE bandit_state (id TEXT PRIMARY KEY, category_id TEXT NOT NULL UNIQUE,"
    " arm_states TEXT NOT NULL DEFAULT '{}', total_pulls INTEGER NOT NULL DEFAULT 0, converged_arm TEXT,"
    " convergence_confidence REAL, last_updated TEXT, metadata TEXT)",
    # mv_category_benchmarks with the columns migration ie002 creates.
    "CREATE TABLE mv_category_benchmarks (product_category TEXT PRIMARY KEY, merchant_count INTEGER,"
    " total_outcomes INTEGER, positive_count INTEGER, negative_count INTEGER, success_rate NUMERIC,"
    " avg_confidence NUMERIC, avg_lift_7d NUMERIC, avg_lift_14d NUMERIC, avg_lift_30d NUMERIC,"
    " change_p25 NUMERIC, change_median NUMERIC, change_p75 NUMERIC, positive_sample_size INTEGER,"
    " refreshed_at TEXT)",
)

PRODUCTS = [
    {"id": "p1", "user_id": str(USER), "category": "cat-a"},
    {"id": "p2", "user_id": str(USER), "category": "cat-a"},
    {"id": "p3", "user_id": str(USER), "category": "cat-b"},
    {"id": "p4", "user_id": str(USER), "category": "cat-c"},
    {"id": "p5", "user_id": str(USER), "category": None},
    {"id": "p6", "user_id": str(OTHER_USER), "category": "cat-z"},
]
BANDIT_STATE = [
    {"id": "b1", "category_id": "cat-a", "converged_arm": "price_match"},
    {"id": "b2", "category_id": "cat-b", "converged_arm": None},
    {"id": "b3", "category_id": "cat-z", "converged_arm": "premium"},
]
BENCHMARKS = [
    dict(zip(("category", "merchants", "total", "positive", "conf", "l7", "l14", "l30"), row))
    for row in (
        ("cat-a", 12, 40, 30, "0.8123", "4.57", "5.10", "6.20"),
        ("cat-b", 7, 12, 3, "0.5500", None, None, None),
        ("cat-c", 9, 3, 1, "0.5000", None, None, None),  # under the 5 recommendations the routes ask for
        ("cat-z", 20, 99, 90, "0.9000", "9.00", "9.00", "9.00"),  # another merchant's category
    )
]
# The merchants whose outcomes bandit_state's rows for cat-a and cat-b were rebuilt from (USER not
# among them, so the calibration report, which counts USER's outcomes only, is as before).
CREDITED_MERCHANTS = [uuid.UUID(int=0xC0FFEE00 + n) for n in range(1, 13)]
# (original_confidence, revenue_lift_7d) of the user's applied, measured outcomes.
OUTCOMES = [("0.85", 5.0), ("0.85", -2.0), ("0.45", 1.0), ("0.45", 3.0)]


@pytest_asyncio.fixture
async def database(intelligence):
    """
    A fresh in-memory database per test under PostgreSQL's transaction rule (`database.pg`).
    USER has products in cat-a, cat-b and cat-c, experiments in cat-a (converged) and cat-b, and
    four applied, measured outcomes; another merchant has cat-z. The experiments in cat-a and cat-b
    are credited with outcomes of DEFAULT_K_ANONYMITY other merchants, so they are shown.
    """
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    importlib.import_module("models")  # every table, so the foreign keys of recommendation_outcomes resolve
    user_model = importlib.import_module("models.user").User
    outcome_model = importlib.import_module("models.recommendation_outcome").RecommendationOutcome
    recommendation_model = importlib.import_module("models.price_recommendation").PriceRecommendation
    min_merchants = importlib.import_module("services.pricing.outcome_benchmarks").DEFAULT_K_ANONYMITY
    arm = importlib.import_module("services.scoring.experimentation.strategies").StrategyRegistry().list_names()[0]

    pg = PostgresTransaction()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    pg.attach(engine)
    async with engine.begin() as connection:
        await connection.run_sync(
            SQLModel.metadata.create_all,
            tables=[user_model.__table__, outcome_model.__table__, recommendation_model.__table__],
        )
        for statement in STAND_IN_TABLES:
            await connection.exec_driver_sql(statement)

    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    created = datetime.now(UTC) - timedelta(days=3)
    # bandit_state's rows were rebuilt after every credited outcome below was decided (as text in
    # the stored format of the outcomes' timestamps, which SQLite compares as text).
    rebuilt = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S.%f")
    async with sessions() as db:
        db.add(user_model(id=USER, email="merchant@example.test", hashed_password="not-used-here"))
        await db.execute(
            text("INSERT INTO products (id, user_id, category) VALUES (:id, :user_id, :category)"), PRODUCTS
        )
        await db.execute(
            text(
                "INSERT INTO bandit_state (id, category_id, converged_arm, last_updated)"
                " VALUES (:id, :category_id, :converged_arm, :last_updated)"
            ),
            [{**row, "last_updated": rebuilt} for row in BANDIT_STATE],
        )
        await db.execute(
            text(
                "INSERT INTO mv_category_benchmarks (product_category, merchant_count, total_outcomes, positive_count,"
                " avg_confidence, avg_lift_7d, avg_lift_14d, avg_lift_30d)"
                " VALUES (:category, :merchants, :total, :positive, :conf, :l7, :l14, :l30)"
            ),
            BENCHMARKS,
        )
        assert len(CREDITED_MERCHANTS) >= min_merchants
        for category in ("cat-a", "cat-b"):
            for merchant in CREDITED_MERCHANTS[:min_merchants]:
                recommendation_id, product_id = uuid.uuid4(), uuid.uuid4()
                db.add(
                    recommendation_model(
                        id=recommendation_id,
                        user_id=merchant,
                        product_id=product_id,
                        current_price=Decimal("50.00"),
                        recommended_price=Decimal("52.00"),
                        change_percent=Decimal("4.00"),
                        confidence_score=Decimal("0.70"),
                        reasoning="test",
                        factors={"ie_experiment": {"strategy_name": arm, "is_exploration": False}},
                        valid_until=created + timedelta(days=1),
                        created_at=created,
                    )
                )
                db.add(
                    outcome_model(
                        user_id=merchant,
                        recommendation_id=recommendation_id,
                        product_id=product_id,
                        price_before=Decimal("50.00"),
                        price_after=Decimal("52.00"),
                        price_change_percent=Decimal("4.00"),
                        original_confidence=Decimal("0.70"),
                        merchant_decision="accepted",
                        revenue_lift_7d=2.0,
                        product_category=category,
                        measurement_status="measured_7d",
                        measurement_window_hours=0,
                        price_applied_at=created,
                        decided_at=created,
                        measured_at=created,
                        created_at=created,
                    )
                )
        for confidence, lift_7d in OUTCOMES:
            db.add(
                outcome_model(
                    user_id=USER,
                    recommendation_id=uuid.uuid4(),
                    product_id=uuid.uuid4(),
                    price_before=Decimal("50.00"),
                    price_after=Decimal("52.00"),
                    price_change_percent=Decimal("4.00"),
                    original_confidence=Decimal(confidence),
                    merchant_decision="accepted",
                    revenue_lift_7d=lift_7d,
                    product_category="cat-a",
                    measurement_status="measured_7d",
                    measurement_window_hours=0,
                    price_applied_at=created,
                    decided_at=created,
                    measured_at=created,
                    created_at=created,
                )
            )
        await db.commit()
    pg.sent.clear()
    yield SimpleNamespace(engine=engine, sessions=sessions, pg=pg, User=user_model)
    await engine.dispose()


async def signed_in_user(database, db):
    return (await db.execute(select(database.User).where(database.User.id == USER))).scalar_one()


@pytest_asyncio.fixture
async def get(intelligence, database):
    """
    get(path) -> response of the intelligence routes, signed in as USER, on the test database.

    As in the application: one session per request (db/session.get_session: never committed,
    closed, so rolled back, at the end), and the signed-in user read through that same session
    (core.deps.get_current_user). get.sessions: the sessions the requests were given.
    """
    app = FastAPI()
    app.include_router(intelligence.router, prefix="/api/v1")
    opened = []

    async def request_session():
        async with database.sessions() as db:
            opened.append(db)
            yield db

    async def current_user(db: AsyncSession = Depends(intelligence.get_session)):
        return await signed_in_user(database, db)

    app.dependency_overrides[intelligence.get_session] = request_session
    app.dependency_overrides[intelligence.get_current_user] = current_user
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND_URL)

    async def call(path: str) -> httpx.Response:
        return await client.get(path)

    call.sessions = opened
    yield call
    await client.aclose()


# What PostgreSQL answers each read of the dashboard when it fails.
READ_FAILURES = {
    # bandit_state on a database migrated past eb1b1cb111ad and not yet to restore_tables_001 (BUG-320)
    "health": ("FROM bandit_state", UndefinedTable, 'relation "bandit_state" does not exist'),
    # the view as migration ie002 creates it
    "top_categories": ("FROM mv_category_benchmarks", UndefinedColumn, "column cb.category_id does not exist"),
    "recent_calibration": (
        # the calibration samples' read only (the health read counts merchants in recommendation_outcomes too)
        "recommendation_outcomes.original_confidence",
        QueryCanceled,
        "canceling statement due to statement timeout",
    ),
}

ERROR_REPORT = {
    "category_id": None,
    "sample_count": 0,
    "pearson_r": None,
    "calibration_method": "error",
    "confidence_bands": [],
    "is_reliable": False,
    "overconfidence_score": None,
    "last_calibrated": None,
}


def with_fallback(dashboard: dict, section: str) -> dict:
    """The dashboard with `section` as it falls back when its read fails, and nothing else changed."""
    if section == "health":
        # Every read of bandit_state fails: the categories keep their figures without an experiment
        # (BUG-622), as the detail does then.
        counts = {"active_experiments": 0, "converged_categories": 0, "total_categories": 0}
        no_experiment = {"active_experiment": False, "converged_strategy": None}
        return {
            **dashboard,
            "health": {**dashboard["health"], **counts},
            "top_categories": [{**row, **no_experiment} for row in dashboard["top_categories"]],
        }
    if section == "top_categories":
        return {**dashboard, "top_categories": []}
    return {**dashboard, "recent_calibration": ERROR_REPORT}


def fail_reads(pg: PostgresTransaction, *sections: str) -> None:
    for section in sections:
        pg.fail(*READ_FAILURES[section])


def the_dashboard(response: httpx.Response) -> dict:
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# Nothing fails: the dashboard as before
# ---------------------------------------------------------------------------


# Since 2026-12-16 from the view's real columns (test_intelligence_category_benchmarks.py): no
# acceptance and no correlation in the view (null), its merchant_count, the lifts as percentages.
# Since 2026-12-21 (BUG-622) with the experiment of each category, as the detail reports it: cat-a
# converged, cat-b running. Every row reported no experiment before.
EXPECTED_TOP_CATEGORIES = [
    {
        "category_id": "cat-a",
        "category_name": None,
        "total_recommendations": 40,
        "acceptance_rate": None,
        "avg_confidence": 0.812,
        "avg_revenue_lift_7d": 4.57,
        "avg_revenue_lift_14d": 5.1,
        "avg_revenue_lift_30d": 6.2,
        "confidence_accuracy_corr": None,
        "active_experiment": False,
        "converged_strategy": "price_match",
        "data_quality_score": 0.8,
        "merchant_count": 12,
    },
    {
        "category_id": "cat-b",
        "category_name": None,
        "total_recommendations": 12,
        "acceptance_rate": None,
        "avg_confidence": 0.55,
        "avg_revenue_lift_7d": None,
        "avg_revenue_lift_14d": None,
        "avg_revenue_lift_30d": None,
        "confidence_accuracy_corr": None,
        "active_experiment": True,
        "converged_strategy": None,
        "data_quality_score": 0.24,
        "merchant_count": 7,
    },
]

EXPECTED_CALIBRATION = {
    "category_id": None,
    "sample_count": 4,
    "pearson_r": None,
    "calibration_method": "insufficient_data",
    "confidence_bands": [
        {"band": "0.4-0.5", "predicted": 0.45, "actual": 1.0, "count": 2},
        {"band": "0.8-0.9", "predicted": 0.85, "actual": 0.5, "count": 2},
    ],
    "is_reliable": False,
    "overconfidence_score": -0.1,
    "last_calibrated": None,
}


@pytest.mark.asyncio
async def test_nothing_fails_the_dashboard_answers_as_before(get):
    dashboard = the_dashboard(await get(DASHBOARD))

    assert len(get.sessions) == 1  # the signed-in user and the dashboard share the request's session
    health = dashboard["health"]
    components = (
        "scoring_engine_healthy",
        "experiment_manager_healthy",
        "calibrator_healthy",
        "context_injector_healthy",
    )
    assert health == {
        **{name: health[name] for name in components},  # whether those modules import: not this change
        "status": health["status"],
        "in_use": False,
        "last_measurement_run": None,
        "last_learning_cycle": None,
        "last_bandit_update": None,
        "last_calibration": None,
        "active_experiments": 1,  # cat-b
        "converged_categories": 1,  # cat-a
        "total_categories": 2,  # cat-z is another merchant's
        "drift_alerts_active": 0,
        "pipeline_version": "ie-v1.0",
    }
    assert health["status"] == ("healthy" if all(health[name] for name in components) else "degraded")
    assert dashboard["top_categories"] == EXPECTED_TOP_CATEGORIES  # cat-c: under 5 recommendations
    assert dashboard["active_drift_alerts"] == []
    assert dashboard["recent_calibration"] == EXPECTED_CALIBRATION


@pytest.mark.asyncio
async def test_the_answer_says_whether_the_engine_recommends_the_merchants_prices(intelligence, get, monkeypatch):
    """The page called it operational for everyone, whether it was used or not (BUG-1159)."""
    health = "/api/v1/intelligence/health"

    async def in_use():
        return the_dashboard(await get(DASHBOARD))["health"]["in_use"], (await get(health)).json()["in_use"]

    flags = importlib.import_module("services.scoring.ie_flags")
    monkeypatch.setattr(flags, "IE_ENABLED_MERCHANTS", frozenset({str(OTHER_USER)}))
    assert await in_use() == (False, False)
    monkeypatch.setattr(flags, "IE_ENABLED_MERCHANTS", frozenset({str(USER)}))
    assert await in_use() == (True, True)

    monkeypatch.setattr(intelligence, "_build_health_status", AsyncMock(side_effect=RuntimeError))
    assert {"status": "unhealthy", "in_use": True}.items() <= (await get(health)).json().items()


# ---------------------------------------------------------------------------
# One read fails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", list(READ_FAILURES))
async def test_a_failed_read_costs_only_its_own_section(database, get, failing):
    """Before 2026-12-14 a failed health read also emptied the categories and the calibration
    report, and a failed categories read the calibration report."""
    before = the_dashboard(await get(DASHBOARD))
    fail_reads(database.pg, failing)

    after = the_dashboard(await get(DASHBOARD))

    assert after == with_fallback(before, failing)
    assert database.pg.refused == []  # no statement met an aborted transaction


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", list(READ_FAILURES))
async def test_the_request_transaction_is_usable_after_the_dashboard(intelligence, database, failing):
    """Called with a session the test holds: after the dashboard, the request's transaction still
    takes statements and the signed-in user is still loaded. The calibration read is the last one
    and _get_calibration_reports catches its database error itself: its savepoint is rolled back to,
    not released."""
    fail_reads(database.pg, failing)

    async with database.sessions() as db:
        user = await signed_in_user(database, db)
        dashboard = await intelligence.get_ie_dashboard(db=db, current_user=user, top_n=10)

        assert not database.pg.aborted
        assert (await db.execute(text("SELECT 1"))).scalar_one() == 1
        assert inspect(user).expired_attributes == set()

    assert dashboard.recent_calibration.calibration_method == (
        "error" if failing == "recent_calibration" else "insufficient_data"
    )


@pytest.mark.asyncio
async def test_every_read_failing_still_answers_with_each_fallback(database, get):
    before = the_dashboard(await get(DASHBOARD))
    fail_reads(database.pg, *READ_FAILURES)

    after = the_dashboard(await get(DASHBOARD))

    expected = before
    for section in READ_FAILURES:
        expected = with_fallback(expected, section)
    assert after == expected


@pytest.mark.asyncio
async def test_nothing_logs_the_database_error_text(intelligence, database, get, caplog):
    fail_reads(database.pg, *READ_FAILURES)
    caplog.set_level(logging.WARNING)
    caplog.set_level(logging.DEBUG, logger=intelligence.logger.name)

    the_dashboard(await get(DASHBOARD))

    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    logged = "\n".join(formatter.format(record) for record in caplog.records)  # tracebacks included
    for text_of_an_error in (
        "does not exist",
        "canceling statement",
        "SELECT",
        "[SQL",
        "[parameters",
        str(USER),
        USER.hex,
    ):
        assert text_of_an_error not in logged
    route_records = [record for record in caplog.records if record.name == intelligence.logger.name]
    assert {record.levelno for record in route_records} == {logging.WARNING}
    assert sum("ProgrammingError" in record.getMessage() for record in route_records) == 2  # health, categories
    assert any("OperationalError" in record.getMessage() for record in route_records)  # calibration


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [(), tuple(READ_FAILURES)], ids=["nothing fails", "every read fails"])
async def test_each_read_has_its_own_savepoint_which_is_rolled_back_to(database, get, failing):
    fail_reads(database.pg, *failing)

    the_dashboard(await get(DASHBOARD))

    steps = []
    for statement in database.pg.sent:
        if match := _SAVEPOINT.match(statement):
            steps.append(("SAVEPOINT", match.group(1)))
        elif match := _RELEASE.match(statement):
            steps.append(("RELEASE", match.group(1)))
        elif match := _ROLLBACK_TO.match(statement):
            steps.append(("ROLLBACK TO", match.group(1)))
        else:
            steps.extend(
                ("read", table)
                for table in ("bandit_state", "mv_category_benchmarks", "recommendation_outcomes")
                if f"FROM {table}" in statement
            )
    names = [name for step, name in steps if step == "SAVEPOINT"]
    # The top categories read their experiments in a savepoint of their own when the view gave rows
    # (BUG-622).
    assert len(set(names)) == (3 if failing else 4)
    # The health read (since 2026-12-16): the merchants behind each arm of bandit_state (one
    # statement naming bandit_state and recommendation_outcomes), then, if that answered, the stored
    # arms of the categories with an arm at the minimum, then the experiment counts.
    health_reads = [("read", "bandit_state"), ("read", "recommendation_outcomes")]
    if not failing:
        health_reads += [("read", "bandit_state"), ("read", "bandit_state")]
    category_reads = [[("read", "mv_category_benchmarks")]]
    if not failing:
        # The listed categories' experiments (BUG-622), read as the health section reads them, then
        # their converged arms.
        category_reads.append(
            [
                ("read", "bandit_state"),
                ("read", "recommendation_outcomes"),
                ("read", "bandit_state"),
                ("read", "bandit_state"),
            ]
        )
    reads = (health_reads, *category_reads, [("read", "recommendation_outcomes")])
    assert steps == [
        step
        for name, section_reads in zip(names, reads)
        for step in (("SAVEPOINT", name), *section_reads, ("ROLLBACK TO", name))
    ]
    assert database.pg.refused == []


@pytest.mark.asyncio
async def test_a_failed_rollback_to_a_savepoint_does_not_make_a_500(intelligence, database, get, caplog):
    """If ROLLBACK TO SAVEPOINT fails as well (a connection lost mid-request, say), the dashboard still
    answers: the health counts were read and are kept, the reads after it fall back."""
    before = the_dashboard(await get(DASHBOARD))
    database.pg.fail("ROLLBACK TO SAVEPOINT", QueryCanceled, "canceling statement due to user request")
    caplog.set_level(logging.WARNING)

    after = the_dashboard(await get(DASHBOARD))

    assert after == with_fallback(with_fallback(before, "top_categories"), "recent_calibration")
    messages = [record.getMessage() for record in caplog.records if record.name == intelligence.logger.name]
    assert "Rolling back to the savepoint of bandit_state (IE health) failed: OperationalError" in messages
    assert "canceling statement" not in caplog.text


@pytest.mark.asyncio
async def test_a_read_without_a_savepoint_is_not_made(intelligence, caplog):
    """A session that cannot start a savepoint (its transaction was rolled back by a failed flush, say):
    the read is not made and its section falls back."""
    detail = f"This Session's transaction has been rolled back ({USER})"

    class RolledBackSession:
        async def begin_nested(self):
            raise PendingRollbackError(detail)

    read = AsyncMock(return_value=(2, 1))
    caplog.set_level(logging.WARNING)

    counts = await intelligence._optional_read(RolledBackSession(), "bandit_state (IE health)", read, lambda: (0, 0))

    assert counts == (0, 0)
    read.assert_not_called()
    assert "Failed to read bandit_state (IE health): PendingRollbackError" in caplog.text
    assert str(USER) not in caplog.text


# ---------------------------------------------------------------------------
# The other routes with an optional read
# ---------------------------------------------------------------------------


def expected_detail(category: str, **changed) -> dict:
    [summary] = [row for row in EXPECTED_TOP_CATEGORIES if row["category_id"] == category]
    experiment = {
        "cat-a": {"active_experiment": False, "converged_strategy": "price_match"},
        "cat-b": {"active_experiment": True, "converged_strategy": None},
    }[category]
    return {**summary, **experiment, **changed}


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["cat-a", "cat-b"])
async def test_category_detail_answers_as_before(get, category):
    response = await get(f"/api/v1/intelligence/categories/{category}")

    assert response.status_code == 200
    assert response.json() == expected_detail(category)


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["cat-a", "cat-b"])
async def test_category_detail_survives_an_unreadable_bandit_state(intelligence, database, get, caplog, category):
    """Before 2026-12-14 a failed bandit_state read answered 500 for figures already read. Now the
    detail has them, without an experiment, as the health section counts no experiments then."""
    fail_reads(database.pg, "health")  # every read of bandit_state
    caplog.set_level(logging.WARNING)

    response = await get(f"/api/v1/intelligence/categories/{category}")

    assert response.status_code == 200
    assert response.json() == expected_detail(category, active_experiment=False, converged_strategy=None)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "ProgrammingError" in logged
    assert "does not exist" not in logged


@pytest.mark.asyncio
async def test_category_detail_without_its_figures_still_fails(database, get):
    """The figures are what the detail is about: a failed read of them still answers 500."""
    fail_reads(database.pg, "top_categories")

    response = await get("/api/v1/intelligence/categories/cat-a")

    assert response.status_code == 500


@pytest.mark.asyncio
async def test_the_single_read_routes_fall_back_as_before(database, get):
    health = (await get("/api/v1/intelligence/health")).json()
    categories = (await get("/api/v1/intelligence/categories")).json()
    fail_reads(database.pg, "health", "top_categories")

    failed_health = await get("/api/v1/intelligence/health")
    failed_categories = await get("/api/v1/intelligence/categories")

    assert categories == EXPECTED_TOP_CATEGORIES
    assert failed_health.status_code == 200
    assert failed_health.json() == {**health, "active_experiments": 0, "converged_categories": 0, "total_categories": 0}
    assert failed_categories.status_code == 200
    assert failed_categories.json() == []


# ---------------------------------------------------------------------------
# The double, and SQLAlchemy, as on PostgreSQL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_double_and_sqlalchemy_as_on_postgres(database):
    pg = database.pg
    pg.fail("'boom'", UndefinedColumn, "column boom does not exist")

    # After an error every statement is refused, until the transaction ends.
    async with database.sessions() as db:
        await db.execute(text("SELECT 1"))
        with pytest.raises(ProgrammingError):
            await db.execute(text("SELECT 'boom'"))
        with pytest.raises(InternalError, match="current transaction is aborted"):
            await db.execute(text("SELECT 1"))
        await db.rollback()
        assert (await db.execute(text("SELECT 1"))).scalar_one() == 1

    # ROLLBACK TO SAVEPOINT makes the transaction usable again; the savepoint's work is undone.
    async with database.sessions() as db:
        await db.execute(text("INSERT INTO products (id, user_id) VALUES ('kept', 'u')"))
        savepoint = await db.begin_nested()
        await db.execute(text("INSERT INTO products (id, user_id) VALUES ('undone', 'u')"))
        with pytest.raises(ProgrammingError):
            await db.execute(text("SELECT 'boom'"))
        await savepoint.rollback()
        ids = (await db.execute(text("SELECT id FROM products WHERE user_id = 'u'"))).scalars().all()
        assert ids == ["kept"]

    # A callee that catches the database error itself: RELEASE SAVEPOINT is refused, and SQLAlchemy
    # does not roll back to the savepoint after a refused RELEASE, so the transaction stays aborted.
    async with database.sessions() as db:
        await db.execute(text("SELECT 1"))
        caught = []
        with pytest.raises(InternalError, match="current transaction is aborted"):
            async with db.begin_nested():
                try:
                    await db.execute(text("SELECT 'boom'"))
                except ProgrammingError as exc:
                    caught.append(exc)
        assert len(caught) == 1
        assert [statement for statement in pg.refused if _RELEASE.match(statement)]
        with pytest.raises(InternalError, match="current transaction is aborted"):
            await db.execute(text("SELECT 1"))

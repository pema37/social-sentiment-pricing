"""
The Thompson Sampling bandit tasks read recommendation_outcomes and work against bandit_state
(fixed 2026-12-11).

Before: daily_bandit_update, weekly_convergence_check and persist_bandit_state
(workers/tasks/intelligence_tasks.py, on the IE beat schedule) raised on every run:
_get_db_session imports db.session.SessionLocal, which does not exist, and behind it
ExperimentManager(db_session=...) is not ExperimentManager's signature, and
process_unprocessed_outcomes, check_all_convergence and persist_state do not exist. The reader
meant for them (experiment_tasks.build_unprocessed_outcomes_sql) read pricing_outcomes,
pricing_recommendations and pricing_impacts, tables no migration creates, taking the arm and
the processed flag from pricing_outcomes' strategy_arm / is_exploration / bandit_processed
(recommendation_outcomes had columns of those names from migration ie003 until eb1b1cb111ad
dropped them); its success rule left auto-applied outcomes out.

Now:
  * the arm an outcome is credited to is the one its recommendation records where the
    recommendation service stores it, price_recommendations.factors["ie_experiment"]
    ["strategy_name"] (written only when the IE's price was used: never today, BUG-319). An
    outcome without one, with an arm the strategy registry does not know, or without a product
    category is credited to no arm, and nothing is made up for it;
  * daily_bandit_update rebuilds every arm's posterior from scratch on each run, from all
    decided outcomes credited to an arm: each is a pull, and each whose result is known
    updates the posterior. Success, as bandit.py defines it: the price was acted on (accepted,
    modified or auto-applied) and its measured 7-day revenue change is positive. A rejected or
    expired recommendation is a failure; an applied price whose 7-day change is not measured
    yet is a pull only. Nothing is marked, so two runs give the same posterior;
  * persist_bandit_state rebuilds it the same way and writes one bandit_state row per
    category, in the format the intelligence routes read, updating the category's row when
    there is one (its convergence columns are the weekly check's), and deletes the row of a
    category no outcome is credited to any more: the stored state is what the outcomes give;
  * weekly_convergence_check reads bandit_state, checks each category for a winning arm and
    writes converged_arm and convergence_confidence;
  * with nothing to credit, or nothing stored, a task logs one fixed line and returns skipped
    (persist_bandit_state still deletes the rows no outcome gives);
    a database error (bandit_state missing, ...) or any other error returns failed with a fixed
    reason and the error type, logged without the error's text or traceback, and stores
    nothing. None raises.

The database is a SQLite file (aiosqlite for the tasks, sqlite3 to fill and read it):
recommendation_outcomes and price_recommendations from the real model metadata, bandit_state
from migration restore_tables_001's own column list (without the Postgres-only server
defaults), with stand-ins for what Postgres gives (JSONB, UUID, timestamptz).
Replaced: the tasks' session maker.
"""

import ast
import asyncio
import importlib.util
import logging
import re
import sys
import types
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import DateTime, create_engine, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so the foreign keys resolve
from models.price_recommendation import PriceRecommendation
from models.recommendation_outcome import RecommendationOutcome
from services.scoring.experimentation import experiment_tasks
from services.scoring.experimentation.strategies import StrategyRegistry
from workers.tasks import intelligence_tasks

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

pytestmark = pytest.mark.timeout(180)

USER = uuid.UUID("0b7d2c4e-9a1f-4e3b-8c6d-5f2a7e9b1c30")
BANDIT_TASKS = ("daily_bandit_update", "weekly_convergence_check", "persist_bandit_state")
ARMS = ("conservative", "elasticity_optimal", "competitive", "premium")

SKIP_NO_ARM = (
    "no decided outcome records a known strategy arm and a product category (the arm is stored only "
    "in price_recommendations.factors.ie_experiment, when the IE's price was used)"
)
SKIP_NO_STATE = "bandit_state holds no category: persist_bandit_state has not written any"
FAILED_DATABASE = "the database could not be read or written"
FAILED_UNEXPECTED = "the job stopped on an unexpected error"


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the tables get from Postgres
# (as in tests/test_r3_learning_a_learning_jobs.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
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


def _with_timestamptz(engine):
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    return engine


# ---------------------------------------------------------------------------
# bandit_state as migration restore_tables_001 (the head) creates it
# ---------------------------------------------------------------------------

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "restore_tables_001_recreate_tables_dropped_by_eb1b1cb111ad.py"
)


class _RecordingOp:
    """Stands in for alembic's op: records create_table and create_index, ignores the rest."""

    def __init__(self):
        self.tables: dict[str, tuple] = {}
        self.indexes: list[tuple] = []

    def create_table(self, name, *items, **kw):
        self.tables[name] = items

    def create_index(self, name, table, columns, **kw):
        self.indexes.append((name, table, tuple(columns), bool(kw.get("unique"))))

    def __getattr__(self, name):
        return lambda *args, **kw: None


def _migration_bandit_state() -> tuple[list[sa.Column], list[tuple]]:
    spec = importlib.util.spec_from_file_location("restore_tables_001_for_tests", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    recorder = _RecordingOp()
    module.op = recorder
    module.upgrade()
    columns = [item for item in recorder.tables["bandit_state"] if isinstance(item, sa.Column)]
    indexes = [index for index in recorder.indexes if index[1] == "bandit_state"]
    return columns, indexes


MIGRATION_COLUMNS, MIGRATION_INDEXES = _migration_bandit_state()


def _on_sqlite(type_):
    """Postgres's TIMESTAMP(timezone=True) as DateTime(timezone=True), which the timestamptz stand-in covers."""
    return sa.DateTime(timezone=type_.timezone) if isinstance(type_, sa.DateTime) else type_


_state_metadata = sa.MetaData()
# The migration's columns: names, types, NOT NULL and the key; not its server defaults (Postgres SQL).
BANDIT_STATE = sa.Table(
    "bandit_state",
    _state_metadata,
    *(sa.Column(column.name, _on_sqlite(column.type), nullable=column.nullable) for column in MIGRATION_COLUMNS),
    sa.PrimaryKeyConstraint("id"),
)
for _name, _table, _columns, _unique in MIGRATION_INDEXES:
    sa.Index(_name, *(BANDIT_STATE.c[column] for column in _columns), unique=_unique)


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """One recommendation (with the arm its factors record) and the merchant's decision on it."""

    arm: str | None = "competitive"  # factors["ie_experiment"]["strategy_name"]; None: no ie_experiment
    category: str | None = "Electronics"
    decision: str = "accepted"
    lift: float | None = None  # revenue_lift_7d, percent
    age_days: float = 10.0
    status: str | None = None  # measurement_status; by default from decision and lift
    exploration: bool = False

    @property
    def measurement_status(self) -> str:
        if self.status:
            return self.status
        if self.decision in ("rejected", "expired"):
            return "measured_30d"
        return "measured_7d" if self.lift is not None else "decision_recorded"

    @property
    def factors(self) -> dict:
        factors = {"match_details": {"rule": "competitor_match"}}
        if self.arm is not None:
            factors["ie_experiment"] = {"strategy_name": self.arm, "arm_index": 0, "is_exploration": self.exploration}
        return factors


CREDITED = (
    # Electronics, competitive: 3 measured successes, 2 measured failures, a rejection (a
    # failure) and one not measured yet -> 7 pulls, Beta(1 + 3, 19 + 2 + 1)
    Outcome(lift=2.0),
    Outcome(lift=5.0, exploration=True),
    Outcome(lift=-1.0),
    Outcome(decision="auto_applied", lift=3.0),
    Outcome(decision="modified", lift=-2.0),
    Outcome(decision="rejected"),
    Outcome(age_days=2.0),
    # Electronics, conservative: 1 success; an auto-applied loss and a flat change are failures
    Outcome(arm="conservative", lift=1.0),
    Outcome(arm="conservative", decision="auto_applied", lift=-4.0),
    Outcome(arm="conservative", lift=0.0),
    # Garden, premium: an auto-applied success, an expiry (a failure), and a loss measured over
    # a year ago -> 3 pulls, Beta(1 + 1, 19 + 2)
    Outcome(arm="premium", category="Garden", decision="auto_applied", lift=4.0),
    Outcome(arm="premium", category="Garden", decision="expired"),
    Outcome(arm="premium", category="Garden", lift=-3.0, age_days=400.0),
)
NOT_CREDITED = (
    Outcome(arm=None, lift=6.0),  # the recommendation records no arm (every recommendation today)
    Outcome(arm="default", lift=6.0),  # an arm the strategy registry does not know
    Outcome(category=None, lift=6.0),  # no product category: no category's bandit chose it
    Outcome(category="", lift=6.0),
    Outcome(decision="pending", lift=6.0),
    Outcome(lift=6.0, status="awaiting_decision"),
)

# Beta(alpha, beta), pulls, wins of each arm the outcomes above credit (the rest stay at the prior)
POSTERIOR = {
    "Electronics": {
        "competitive": (4.0, 22.0, 7, 3),
        "conservative": (2.0, 21.0, 3, 1),
        "elasticity_optimal": (1.0, 19.0, 0, 0),
        "premium": (1.0, 19.0, 0, 0),
    },
    "Garden": {
        "competitive": (1.0, 19.0, 0, 0),
        "conservative": (1.0, 19.0, 0, 0),
        "elasticity_optimal": (1.0, 19.0, 0, 0),
        "premium": (2.0, 21.0, 3, 1),
    },
}


class Database:
    """A SQLite file with recommendation_outcomes, price_recommendations and (by default) bandit_state."""

    def __init__(self, path, *, with_bandit_state: bool = True):
        self.sync_engine = _with_timestamptz(create_engine(f"sqlite:///{path}", poolclass=NullPool))
        SQLModel.metadata.create_all(
            self.sync_engine, tables=[RecommendationOutcome.__table__, PriceRecommendation.__table__]
        )
        if with_bandit_state:
            _state_metadata.create_all(self.sync_engine)
        self.async_engine = _with_timestamptz(create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool))
        self.async_sessions = async_sessionmaker(self.async_engine, class_=AsyncSession, expire_on_commit=False)

    @contextmanager
    def sync_session(self):
        session = Session(self.sync_engine)
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def add(self, *outcomes: Outcome) -> None:
        now = datetime.now(UTC)
        with self.sync_session() as session:
            for outcome in outcomes:
                created = now - timedelta(days=outcome.age_days)
                recommendation_id, product_id = uuid.uuid4(), uuid.uuid4()
                session.add(
                    PriceRecommendation(
                        id=recommendation_id,
                        user_id=USER,
                        product_id=product_id,
                        current_price=Decimal("50.00"),
                        recommended_price=Decimal("55.00"),
                        change_percent=Decimal("10.00"),
                        confidence_score=Decimal("0.70"),
                        reasoning="test",
                        factors=outcome.factors,
                        valid_until=created + timedelta(days=1),
                        created_at=created,
                    )
                )
                session.add(
                    RecommendationOutcome(
                        user_id=USER,
                        recommendation_id=recommendation_id,
                        product_id=product_id,
                        price_before=Decimal("50.00"),
                        price_after=Decimal("55.00"),
                        price_change_percent=Decimal("10.00"),
                        original_confidence=Decimal("0.70"),
                        merchant_decision=outcome.decision,
                        actual_price_set=Decimal("55.00"),
                        revenue_lift_7d=outcome.lift,
                        product_category=outcome.category,
                        measurement_status=outcome.measurement_status,
                        price_applied_at=created,
                        decided_at=created,
                        measured_at=created,
                        created_at=created,
                    )
                )

    def add_state(self, category: str, arm_states: dict, *, converged_arm=None, confidence=None) -> str:
        """A bandit_state row as some earlier run left it."""
        row_id = str(uuid.uuid4())
        moment = datetime(2026, 11, 1, 7, 0, tzinfo=UTC)
        with self.sync_engine.begin() as connection:
            connection.execute(
                BANDIT_STATE.insert().values(
                    id=row_id,
                    category_id=category,
                    arm_states=arm_states,
                    total_pulls=sum(state.get("pulls", 0) for state in arm_states.values() if isinstance(state, dict)),
                    converged_arm=converged_arm,
                    convergence_confidence=confidence,
                    last_updated=moment,
                    created_at=moment,
                    metadata={"exploration_rate": 0.05},
                )
            )
        return row_id

    def states(self) -> dict[str, dict]:
        with self.sync_engine.connect() as connection:
            rows = connection.execute(select(BANDIT_STATE)).mappings().all()
        return {row["category_id"]: dict(row) for row in rows}

    def delete_outcomes(self, category: str) -> None:
        """Delete a category's outcomes, as deleting the merchants who had them would."""
        outcomes = RecommendationOutcome.__table__
        with self.sync_engine.begin() as connection:
            connection.execute(sa.delete(outcomes).where(outcomes.c.product_category == category))


@pytest.fixture
def worker_loop():
    """The test's thread set up as a worker process is: a current loop that run_async uses."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            before = asyncio.get_event_loop()
        except RuntimeError:
            before = None
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        yield loop
    finally:
        loop.close()
        asyncio.set_event_loop(before)


@pytest.fixture
def db_session_as_deployed(monkeypatch):
    """db.session as it is: SyncSessionLocal and get_sync_session, no SessionLocal."""
    stand_in = types.ModuleType("db.session")
    stand_in.SyncSessionLocal = None
    stand_in.get_sync_session = None
    stand_in.async_session = None
    monkeypatch.setitem(sys.modules, "db.session", stand_in)
    return stand_in


def _database(tmp_path, worker_loop, monkeypatch, **kw):
    database = Database(tmp_path / "bandit.db", **kw)
    monkeypatch.setattr(intelligence_tasks, "_task_session_maker", lambda: database.async_sessions, raising=False)
    return database


@pytest.fixture
def database(tmp_path, worker_loop, monkeypatch, db_session_as_deployed):
    """An empty database the bandit tasks use (their session maker is replaced)."""
    database = _database(tmp_path, worker_loop, monkeypatch)
    yield database
    worker_loop.run_until_complete(database.async_engine.dispose())
    database.sync_engine.dispose()


@pytest.fixture
def history(database):
    database.add(*CREDITED, *NOT_CREDITED)
    return database


def run(task: str) -> dict:
    """The task's impl function, as its Celery task calls it (no arguments)."""
    return getattr(intelligence_tasks, f"{task}_impl")()


def skip_lines(caplog, task: str) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith(f"[IE] {task} skipped")]


def stored_posterior(state: dict) -> dict[str, tuple]:
    return {
        arm: (stored["alpha"], stored["beta"], stored["pulls"], stored["wins"])
        for arm, stored in state["arm_states"].items()
    }


# ---------------------------------------------------------------------------
# On schedule: none raises
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("task", BANDIT_TASKS)
def test_each_bandit_task_runs_on_schedule_without_raising(database, task):
    """The Celery task's body: _task_wrapper re-raises whatever the impl raises (before: ImportError)."""
    outcome = intelligence_tasks._task_wrapper(task, getattr(intelligence_tasks, f"{task}_impl"))

    assert outcome["status"] == "success"
    assert outcome["result"]["status"] == "skipped"


@pytest.mark.parametrize("task", BANDIT_TASKS)
def test_none_raises_with_outcomes_and_state_either(history, task):
    outcome = intelligence_tasks._task_wrapper(task, getattr(intelligence_tasks, f"{task}_impl"))

    assert outcome["status"] == "success"
    assert outcome["result"]["status"] in ("completed", "skipped")


# ---------------------------------------------------------------------------
# No recorded arm: nothing is credited, one fixed line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("task", ["daily_bandit_update", "persist_bandit_state"])
def test_without_a_recorded_arm_the_tasks_skip_with_one_fixed_line(database, task, caplog):
    database.add(*NOT_CREDITED)

    with caplog.at_level(logging.INFO, logger=intelligence_tasks.logger.name):
        result = run(task)

    # persist_bandit_state also says how many stored categories the outcomes no longer give
    removed = {"categories_removed": 0} if task == "persist_bandit_state" else {}
    assert result == {"status": "skipped", "reason": SKIP_NO_ARM, **removed}
    assert skip_lines(caplog, task) == [f"[IE] {task} skipped: {SKIP_NO_ARM}"]
    assert database.states() == {}


def test_on_an_empty_bandit_state_the_convergence_check_skips_with_one_fixed_line(database, caplog):
    with caplog.at_level(logging.INFO, logger=intelligence_tasks.logger.name):
        result = run("weekly_convergence_check")

    assert result == {"status": "skipped", "reason": SKIP_NO_STATE}
    assert skip_lines(caplog, "weekly_convergence_check") == [f"[IE] weekly_convergence_check skipped: {SKIP_NO_STATE}"]


# ---------------------------------------------------------------------------
# The daily update: a rebuild from all credited outcomes
# ---------------------------------------------------------------------------


def test_the_daily_update_rebuilds_each_arms_posterior_from_the_outcomes(history):
    result = run("daily_bandit_update")

    assert result == {
        "status": "completed",
        "outcomes_read": len(CREDITED),  # 13: each one a pull
        # 10 applied with a 7-day revenue change, a rejection and an expiry; not the one
        # still waiting for its measurement
        "outcomes_observed": 12,
        "successes": 5,
        "failures": 7,
        "categories": {
            "Electronics": {"selections": 10, "successes": 4, "failures": 5, "total": 9},
            "Garden": {"selections": 3, "successes": 1, "failures": 2, "total": 3},
        },
    }


def test_two_daily_updates_give_the_same_result(history):
    assert run("daily_bandit_update") == run("daily_bandit_update")


def test_an_auto_applied_outcome_counts():
    """Before, success needed accepted or modified: an auto-applied gain was a failure."""
    row = experiment_tasks.MeasuredOutcomeRow(
        recommendation_id="r1",
        category="Garden",
        strategy_name="premium",
        is_exploration=False,
        revenue_delta_pct=4.0,
        action="auto_applied",
    )

    assert row.success
    assert row.observed


@pytest.mark.parametrize(
    ("action", "lift", "observed", "success"),
    [
        ("accepted", 2.5, True, True),
        ("modified", 0.1, True, True),
        ("auto_applied", -0.1, True, False),
        ("accepted", 0.0, True, False),
        # applied, its 7-day change not measured yet: a pull, not yet a result
        ("accepted", None, False, False),
        ("modified", None, False, False),
        ("auto_applied", None, False, False),
        # not acted on: a failure (bandit.py: success is acted on AND revenue up)
        ("rejected", None, True, False),
        ("expired", None, True, False),
        ("rejected", 3.0, True, False),
    ],
)
def test_which_outcomes_update_the_posterior(action, lift, observed, success):
    row = experiment_tasks.MeasuredOutcomeRow("r", "Garden", "premium", False, lift, action)

    assert (row.observed, row.success) == (observed, success)


def test_an_arm_merchants_reject_is_a_failing_arm(database):
    """Rejections are failures: an arm merchants always reject does not keep its prior and
    outrank an arm whose applied prices lost revenue (before this fix it did: 40 rejections left
    premium at Beta(1, 19), mean 0.05, above competitive's Beta(1, 24), mean 0.04)."""
    database.add(*(Outcome(arm="premium", decision="rejected") for _ in range(40)))
    database.add(*(Outcome(arm="competitive", lift=-2.0) for _ in range(5)))

    result = run("persist_bandit_state")

    assert result["status"] == "completed"
    posterior = stored_posterior(database.states()["Electronics"])
    assert posterior["premium"] == (1.0, 19.0 + 40, 40, 0)
    assert posterior["competitive"] == (1.0, 19.0 + 5, 5, 0)
    premium, competitive = (database.states()["Electronics"]["arm_states"][name] for name in ("premium", "competitive"))
    assert premium["mean"] < competitive["mean"]
    assert premium["n_updates"] == 40


# ---------------------------------------------------------------------------
# persist_bandit_state: one bandit_state row per category
# ---------------------------------------------------------------------------


def test_persist_writes_one_row_per_category_in_the_format_the_dashboard_reads(history):
    result = run("persist_bandit_state")

    assert result == {
        "status": "completed",
        "outcomes_read": len(CREDITED),
        "categories_persisted": 2,
        "categories_removed": 0,
    }
    states = history.states()
    assert set(states) == {"Electronics", "Garden"}
    for category, posterior in POSTERIOR.items():
        state = states[category]
        assert stored_posterior(state) == posterior
        assert state["total_pulls"] == sum(pulls for _alpha, _beta, pulls, _wins in posterior.values())
        assert state["metadata"]["exploration_rate"] == 0.05
        assert state["converged_arm"] is None
        assert state["convergence_confidence"] is None
        assert re.fullmatch(r"[0-9a-f-]{36}", state["id"])
        # what ThompsonSamplingBandit.from_dict and the routes read
        for arm, stored in state["arm_states"].items():
            assert stored["strategy_name"] == arm
            assert stored["n_selections"] == stored["pulls"]
            assert stored["n_rewards"] == stored["wins"]


def test_persisting_twice_keeps_the_rows_and_their_posterior(history):
    run("persist_bandit_state")
    first = history.states()

    run("persist_bandit_state")
    second = history.states()

    assert set(second) == set(first)
    for category in first:
        for column in ("id", "created_at", "arm_states", "total_pulls", "metadata"):
            assert second[category][column] == first[category][column], (category, column)
        assert second[category]["last_updated"] >= first[category]["last_updated"]


def test_persist_updates_an_existing_row_and_leaves_its_convergence_to_the_weekly_check(history):
    row_id = history.add_state(
        "Electronics",
        {"premium": {"alpha": 30.0, "beta": 20.0, "pulls": 49, "wins": 29}},
        converged_arm="premium",
        confidence=0.97,
    )

    run("persist_bandit_state")

    state = history.states()["Electronics"]
    assert state["id"] == row_id
    assert state["created_at"] == datetime(2026, 11, 1, 7, 0, tzinfo=UTC)
    assert state["last_updated"] > datetime(2026, 11, 1, 7, 0, tzinfo=UTC)
    assert stored_posterior(state) == POSTERIOR["Electronics"]
    assert (state["converged_arm"], state["convergence_confidence"]) == ("premium", 0.97)


def test_persist_deletes_the_row_of_a_category_whose_outcomes_are_gone(history):
    """The stored state is what the outcomes give: a category none is credited to has no row."""
    run("persist_bandit_state")
    assert set(history.states()) == {"Electronics", "Garden"}
    history.add_state("Toys", {"premium": arm(9.0, 19.0, 12, 8)}, converged_arm="premium", confidence=0.9)
    history.delete_outcomes("Garden")

    result = run("persist_bandit_state")

    assert result == {
        "status": "completed",
        "outcomes_read": 10,
        "categories_persisted": 1,
        "categories_removed": 2,
    }
    states = history.states()
    assert set(states) == {"Electronics"}
    assert stored_posterior(states["Electronics"]) == POSTERIOR["Electronics"]


def test_with_no_outcome_credited_persist_deletes_every_row_and_skips(database, caplog):
    database.add(*NOT_CREDITED)
    database.add_state("Garden", {name: arm(3.0, 19.0, 5, 2) for name in ARMS})
    database.add_state("Toys", {"premium": arm(9.0, 19.0, 12, 8)}, converged_arm="premium", confidence=0.9)

    with caplog.at_level(logging.INFO, logger=intelligence_tasks.logger.name):
        result = run("persist_bandit_state")

    assert result == {"status": "skipped", "reason": SKIP_NO_ARM, "categories_removed": 2}
    assert skip_lines(caplog, "persist_bandit_state") == [f"[IE] persist_bandit_state skipped: {SKIP_NO_ARM}"]
    assert database.states() == {}


# ---------------------------------------------------------------------------
# weekly_convergence_check: reads bandit_state, writes the winner
# ---------------------------------------------------------------------------


def arm(alpha: float, beta: float, pulls: int, wins: int) -> dict:
    """An arm as bandit_state's readers know it (alpha, beta, pulls, wins)."""
    return {"alpha": alpha, "beta": beta, "pulls": pulls, "wins": wins}


def test_the_convergence_check_writes_the_winner_and_clears_a_stale_one(database):
    # Electronics: competitive wins 25 of 40; each other arm 0 of 30 -> converged on competitive
    database.add_state(
        "Electronics",
        {
            "competitive": arm(26.0, 34.0, 40, 25),
            "conservative": arm(1.0, 49.0, 30, 0),
            "elasticity_optimal": arm(1.0, 49.0, 30, 0),
            "premium": arm(1.0, 49.0, 30, 0),
        },
    )
    # Garden: too few pulls to call; Toys: marked converged once, too few pulls now
    database.add_state("Garden", {name: arm(3.0, 19.0, 5, 2) for name in ARMS})
    database.add_state(
        "Toys",
        {"premium": arm(9.0, 19.0, 12, 8), "competitive": arm(1.0, 25.0, 6, 0)},
        converged_arm="premium",
        confidence=0.9,
    )

    result = run("weekly_convergence_check")

    assert result == {
        "status": "completed",
        "categories_checked": 3,
        "categories_converged": 1,
        "converged_categories": ["Electronics"],
        "unreadable_rows": 0,
    }
    states = database.states()
    assert states["Electronics"]["converged_arm"] == "competitive"
    assert states["Electronics"]["convergence_confidence"] == pytest.approx(1.0, abs=0.01)
    for category in ("Garden", "Toys"):
        assert (states[category]["converged_arm"], states[category]["convergence_confidence"]) == (None, None)
    # the check writes only the convergence columns
    assert stored_posterior(states["Electronics"])["competitive"] == (26.0, 34.0, 40, 25)
    assert states["Electronics"]["last_updated"] == datetime(2026, 11, 1, 7, 0, tzinfo=UTC)


def test_the_convergence_check_reads_what_persist_wrote(history):
    run("persist_bandit_state")

    result = run("weekly_convergence_check")

    assert result["status"] == "completed"
    assert (result["categories_checked"], result["categories_converged"]) == (2, 0)
    assert {state["converged_arm"] for state in history.states().values()} == {None}


def test_the_convergence_check_leaves_an_unreadable_row_alone(database):
    database.add_state("Broken", {"premium": {"alpha": 0, "beta": 19.0, "pulls": 40, "wins": 0}}, converged_arm="x")
    database.add_state("Garbled", {"premium": "not an arm"})
    database.add_state("Empty", {})  # the column's server default
    database.add_state("Garden", {name: arm(3.0, 19.0, 5, 2) for name in ARMS})

    result = run("weekly_convergence_check")

    assert result == {
        "status": "completed",
        "categories_checked": 1,
        "categories_converged": 0,
        "converged_categories": [],
        "unreadable_rows": 3,
    }
    assert database.states()["Broken"]["converged_arm"] == "x"


# ---------------------------------------------------------------------------
# A database without bandit_state: failed, not raised
# ---------------------------------------------------------------------------


@pytest.fixture
def no_state_table(tmp_path, worker_loop, monkeypatch, db_session_as_deployed):
    database = _database(tmp_path, worker_loop, monkeypatch, with_bandit_state=False)
    database.add(*CREDITED)
    yield database
    worker_loop.run_until_complete(database.async_engine.dispose())
    database.sync_engine.dispose()


@pytest.mark.parametrize("task", ["persist_bandit_state", "weekly_convergence_check"])
def test_without_the_bandit_state_table_the_tasks_fail_without_raising(no_state_table, task, caplog):
    with caplog.at_level(logging.INFO):
        outcome = intelligence_tasks._task_wrapper(task, getattr(intelligence_tasks, f"{task}_impl"))

    assert outcome["status"] == "success"
    assert outcome["result"] == {"status": "failed", "reason": FAILED_DATABASE, "error_type": "OperationalError"}
    lines = [record.getMessage() for record in caplog.records if f"[IE] {task} failed" in record.getMessage()]
    assert lines == [f"[IE] {task} failed: {FAILED_DATABASE} (OperationalError)"]
    # the error's own text (the SQL, the table) is not logged
    assert not any("no such table" in record.getMessage() for record in caplog.records)
    assert not any(record.exc_info for record in caplog.records)


def test_without_the_bandit_state_table_persist_fails_even_with_nothing_to_credit(
    tmp_path, worker_loop, monkeypatch, db_session_as_deployed
):
    """With nothing credited, persist_bandit_state still deletes the rows no outcome gives,
    so a database without bandit_state fails it (as it fails the weekly check), not raised."""
    database = _database(tmp_path, worker_loop, monkeypatch, with_bandit_state=False)
    try:
        database.add(*NOT_CREDITED)

        result = run("persist_bandit_state")
    finally:
        worker_loop.run_until_complete(database.async_engine.dispose())
        database.sync_engine.dispose()

    assert result == {"status": "failed", "reason": FAILED_DATABASE, "error_type": "OperationalError"}


# ---------------------------------------------------------------------------
# Any other error: failed, not raised
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("task", BANDIT_TASKS)
def test_an_unexpected_error_fails_the_task_without_raising(history, task, monkeypatch, caplog):
    from services.scoring.experimentation import bandit_state_store

    def broken(*_args, **_kwargs):
        raise RuntimeError("text that is not logged")

    monkeypatch.setattr(experiment_tasks, "rebuild", broken)
    monkeypatch.setattr(bandit_state_store, "restore_bandit", broken)
    history.add_state("Garden", {name: arm(3.0, 19.0, 5, 2) for name in ARMS})  # for the convergence check

    with caplog.at_level(logging.INFO):
        outcome = intelligence_tasks._task_wrapper(task, getattr(intelligence_tasks, f"{task}_impl"))

    assert outcome["status"] == "success"
    assert outcome["result"] == {"status": "failed", "reason": FAILED_UNEXPECTED, "error_type": "RuntimeError"}
    lines = [record.getMessage() for record in caplog.records if f"[IE] {task} failed" in record.getMessage()]
    assert lines == [f"[IE] {task} failed: {FAILED_UNEXPECTED} (RuntimeError)"]
    assert not any("text that is not logged" in record.getMessage() for record in caplog.records)
    assert not any(record.exc_info for record in caplog.records)


@pytest.mark.parametrize("task", ["daily_bandit_update", "persist_bandit_state"])
def test_a_rebuild_that_stopped_fails_the_task_and_stores_nothing(history, task, monkeypatch, caplog):
    """ExperimentTaskRunner catches what an outcome raises; the task reports it and persists no
    half-built state. Neither the runner nor the task logs the error's text or a traceback
    (before this fix the runner logged both, with logger.exception and in its summary line)."""
    from services.scoring.experimentation.experiment_manager import ExperimentManager

    def broken(self, *_args, **_kwargs):
        raise ValueError("text of the error")

    monkeypatch.setattr(ExperimentManager, "process_outcome", broken)

    with caplog.at_level(logging.INFO):
        result = run(task)

    assert result == {"status": "failed", "reason": FAILED_UNEXPECTED, "error_type": "ValueError"}
    assert history.states() == {}
    assert not any("text of the error" in record.getMessage() for record in caplog.records)
    assert not any(record.exc_info for record in caplog.records)
    lines = [record.getMessage() for record in caplog.records if f"[IE] {task} failed" in record.getMessage()]
    assert lines == [f"[IE] {task} failed: {FAILED_UNEXPECTED} (ValueError)"]
    runner_lines = [record.getMessage() for record in caplog.records if record.name == experiment_tasks.logger.name]
    assert any(line.startswith("Bandit update ") and line.endswith(" failed (ValueError)") for line in runner_lines)


# ---------------------------------------------------------------------------
# What the code is written against
# ---------------------------------------------------------------------------


def _kind(type_) -> tuple:
    for generic in (sa.JSON, sa.String, sa.Integer, sa.Float, sa.DateTime):
        if isinstance(type_, generic):
            return generic.__name__, getattr(type_, "length", None), getattr(type_, "timezone", None)
    return (type(type_).__name__,)


def test_the_bandit_state_table_the_tasks_write_is_the_migrations():
    from services.scoring.experimentation.bandit_state_store import BANDIT_STATE as WRITTEN

    assert [column.name for column in WRITTEN.columns] == [column.name for column in MIGRATION_COLUMNS]
    for column in MIGRATION_COLUMNS:
        written = WRITTEN.c[column.name]
        assert _kind(written.type) == _kind(column.type), column.name
        assert written.nullable == column.nullable, column.name
    assert [column.name for column in WRITTEN.primary_key] == ["id"]
    assert ("uq_bandit_state_category_id", "bandit_state", ("category_id",), True) in MIGRATION_INDEXES


def test_the_reader_names_only_tables_and_columns_that_exist():
    statement = experiment_tasks.attributed_outcomes_query(StrategyRegistry().list_names())
    sql = str(statement.compile(dialect=postgresql.dialect()))

    assert not re.search(r"pricing_outcomes|pricing_recommendations|pricing_impacts", sql)
    assert not re.search(r"strategy_arm|bandit_processed|\.is_exploration", sql)
    assert set(re.findall(r"\b(\w+)\.(\w+)\b", sql)) <= {
        (table.name, column.name)
        for table in (RecommendationOutcome.__table__, PriceRecommendation.__table__)
        for column in table.columns
    }
    assert "price_recommendations.factors #>>" in sql


def test_the_tasks_do_not_import_a_session_factory_that_does_not_exist():
    tree = ast.parse(Path(intelligence_tasks.__file__).read_text())

    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "db.session"
        for alias in node.names
    }
    assert "SessionLocal" not in imported

"""
The weekly learning jobs read recommendation_outcomes (fixed 2026-12-11).

Before: the learning loop's reader (services/scoring/learning/batch_tasks.py) read
pricing_recommendations, pricing_outcomes and pricing_impacts, tables no migration creates,
through session.execute() of a plain string; and of the IE beat tasks in
workers/tasks/intelligence_tasks.py, weekly_feature_compute, weekly_prior_update,
weekly_scout_feedback and weekly_analyst_feedback raised on every run (db.session has no
SessionLocal; FeatureEngineer and PriorUpdater take no db_session; ScoutFeedback and
AnalystFeedback do not exist), while refresh_context_cache, weekly_calibration and
weekly_drift_detection computed nothing from an empty list.

Now (services/scoring/learning/outcome_records.py):
  * one statement reads every merchant's decided outcomes (accepted, auto_applied, modified,
    rejected, expired; not pending, not awaiting a decision) of the last N days, with the
    recommended price joined from price_recommendations; batch_tasks's SQL is that statement
    compiled for Postgres, and its fetcher runs it;
  * the learning modules' records are built from it: auto_applied counts as accepted, expired
    as ignored; the confidence is original_confidence; the outcome is revenue_lift_7d;
  * each learning task reads it on an async session of its own and returns
    {"status": "completed", "outcomes_read": N, ...}, or {"status": "skipped", "reason": ...}
    with a fixed reason logged as one line: when there is nothing to read, and always for
    weekly_prior_update and refresh_context_cache (no table holds priors, no shared cache
    holds features). None raises on schedule.

The database is a SQLite file (aiosqlite for the tasks, sqlite3 to fill it and for the sync
fetcher) with recommendation_outcomes and price_recommendations created from the real model
metadata, with stand-ins for what the models get from Postgres (JSONB, UUID, timestamptz).
Replaced: the tasks' session maker and, for batch_tasks's fetcher, db.session.
"""

import asyncio
import logging
import re
import sys
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import DateTime, create_engine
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
from services.scoring.learning import batch_tasks
from services.scoring.learning.analyst_feedback import AnalystFeedbackAnalyzer, OutcomeWithComponents
from services.scoring.learning.calibrator import CalibrationRecord, Calibrator
from services.scoring.learning.drift_detector import DriftDetector, DriftRecord
from services.scoring.learning.scout_feedback import OutcomeWithDataQuality, ScoutFeedbackAnalyzer
from workers.tasks import intelligence_tasks

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

pytestmark = pytest.mark.timeout(180)

USER = uuid.UUID("5c3e8a1f-7b2d-4e9a-a6c1-0d4f2b8e9a73")
LEARNING_TASKS = (
    "weekly_feature_compute",
    "weekly_prior_update",
    "refresh_context_cache",
    "weekly_calibration",
    "weekly_drift_detection",
    "weekly_scout_feedback",
    "weekly_analyst_feedback",
)


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_price_apply_guards.py)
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
# Outcomes
# ---------------------------------------------------------------------------

ACTION = {"accepted": "accepted", "auto_applied": "accepted", "modified": "modified", "rejected": "rejected"}
ACTION["expired"] = "ignored"


@dataclass(frozen=True)
class Outcome:
    """One recommendation and the merchant's decision on it, as recommendation_outcomes holds it."""

    category: str | None = "Electronics"
    decision: str = "accepted"
    confidence: float = 0.7
    lift: float | None = None  # revenue_lift_7d, percent
    age_days: float = 10.0
    status: str | None = None  # measurement_status; by default from decision and lift
    components: tuple[float, float, float, float] | None = (0.6, 0.5, 0.4, 0.7)
    competitor_count: int | None = 3
    sentiment: float | None = 0.2
    scout_evidence: dict | None = None
    baseline: tuple[str, int, int] = ("0", 0, 0)  # revenue_before, units_sold_before, measurement_window_hours
    after_7d: tuple[str, int] | None = None  # revenue_7d_after, units_7d_after
    actual_price: str = "55.00"

    @property
    def action(self) -> str:
        return ACTION[self.decision]

    @property
    def label(self) -> str:
        return self.category or "unknown"

    @property
    def measured(self) -> bool:
        return self.action in ("accepted", "modified") and self.lift is not None

    @property
    def measurement_status(self) -> str:
        if self.status:
            return self.status
        if self.decision in ("rejected", "expired"):
            return "measured_30d"
        return "measured_7d" if self.lift is not None else "decision_recorded"


def scraped(days_before: float) -> dict:
    """Scout evidence whose newest competitor price was scraped `days_before` days before the run."""
    scouted_at = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    return {
        "scouted_at": scouted_at.isoformat(),
        "competitors": [
            {"competitor_name": "a", "price": "50.00", "scraped_at": (scouted_at - timedelta(days=30)).isoformat()},
            {
                "competitor_name": "b",
                "price": "51.00",
                "scraped_at": (scouted_at - timedelta(days=days_before)).isoformat(),
            },
        ],
    }


_E_CONFIDENCES = (0.35, 0.42, 0.48, 0.55, 0.61, 0.66, 0.72, 0.78, 0.83, 0.88, 0.91, 0.95)
_E_LIFTS = (-4.0, 2.0, -1.0, 3.5, -2.5, 5.0, 6.0, -0.5, 7.5, 8.0, 9.0, 4.0)
_E_AGES = (2.0, 3.5, 5.0, 9.0, 11.0, 13.0, 15.0, 17.0, 19.0, 21.0, 23.0, 25.0)
_G_CONFIDENCES = (0.31, 0.38, 0.44, 0.52, 0.58, 0.64, 0.71, 0.77, 0.84, 0.9)
_G_LIFTS = (1.0, -2.0, 3.0, -1.5, 2.5, 4.0, -3.0, 5.5, 6.0, 7.0)

HISTORY = (
    # Electronics: 12 accepted and measured (failures with fewer competitors), one modified
    *(
        Outcome(
            confidence=confidence,
            lift=lift,
            age_days=age,
            competitor_count=1 if lift < 0 else 4,
            components=(0.3, 0.5, 0.6, 0.4) if lift < 0 else (0.8, 0.5, 0.4, 0.7),
            scout_evidence=scraped(9.0 if lift < 0 else 1.0),
            baseline=("1000.00", 20, 168),
            after_7d=(str(Decimal("1000.00") * (1 + Decimal(str(lift)) / 100)), 20),
        )
        for confidence, lift, age in zip(_E_CONFIDENCES, _E_LIFTS, _E_AGES, strict=True)
    ),
    Outcome(decision="modified", confidence=0.6, lift=-3.0, age_days=6.0, competitor_count=1, actual_price="53.00"),
    # ... two rejected, one expired: no measurement, no components for the rejected ones
    Outcome(decision="rejected", confidence=0.5, age_days=4.0, components=None, competitor_count=0, sentiment=None),
    Outcome(decision="rejected", confidence=0.45, age_days=12.0, components=None, competitor_count=1),
    Outcome(decision="expired", confidence=0.4, age_days=14.0, competitor_count=1),
    # Garden: 10 auto-applied and measured 40-80 days ago, recorded before competitor counts were
    *(
        Outcome(
            category="Garden",
            decision="auto_applied",
            confidence=confidence,
            lift=lift,
            age_days=40.0 + 4 * index,
            competitor_count=None,
        )
        for index, (confidence, lift) in enumerate(zip(_G_CONFIDENCES, _G_LIFTS, strict=True))
    ),
    # ... and one accepted 3 days ago, not measured yet
    Outcome(category="Garden", confidence=0.66, age_days=3.0),
    # no category recorded
    Outcome(category=None, confidence=0.57, lift=2.0, age_days=5.0, components=None),
)
NOT_READ = (
    Outcome(decision="pending", confidence=0.9, lift=None, age_days=2.0),
    Outcome(confidence=0.9, age_days=2.0, status="awaiting_decision"),
    Outcome(confidence=0.9, lift=5.0, age_days=120.0),
)

DECIDED_90 = [o for o in HISTORY if o.age_days <= 90]
DECIDED_30 = [o for o in HISTORY if o.age_days <= 30]


class Database:
    """A SQLite file with recommendation_outcomes and price_recommendations."""

    def __init__(self, path):
        self.sync_engine = _with_timestamptz(create_engine(f"sqlite:///{path}", poolclass=NullPool))
        tables = [RecommendationOutcome.__table__, PriceRecommendation.__table__]
        SQLModel.metadata.create_all(self.sync_engine, tables=tables)
        self.async_engine = _with_timestamptz(create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool))
        self.async_sessions = async_sessionmaker(self.async_engine, class_=AsyncSession, expire_on_commit=False)

    @contextmanager
    def sync_session(self):
        """As db.session.get_sync_session: commit on success, roll back on error, close."""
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
                        confidence_score=Decimal(str(outcome.confidence)),
                        reasoning="test",
                        factors={},
                        valid_until=created + timedelta(days=1),
                        created_at=created,
                    )
                )
                elasticity, position, urgency, data_quality = outcome.components or (None, None, None, None)
                revenue_before, units_before, hours = outcome.baseline
                after_revenue, after_units = outcome.after_7d or (None, None)
                session.add(
                    RecommendationOutcome(
                        user_id=USER,
                        recommendation_id=recommendation_id,
                        product_id=product_id,
                        price_before=Decimal("50.00"),
                        price_after=Decimal(outcome.actual_price),
                        price_change_percent=Decimal("10.00"),
                        original_confidence=Decimal(str(outcome.confidence)),
                        merchant_decision=outcome.decision,
                        actual_price_set=Decimal(outcome.actual_price),
                        revenue_before=Decimal(revenue_before),
                        units_sold_before=units_before,
                        measurement_window_hours=hours,
                        revenue_7d_after=Decimal(after_revenue) if after_revenue is not None else None,
                        units_7d_after=after_units,
                        revenue_lift_7d=outcome.lift,
                        confidence_elasticity=elasticity,
                        confidence_position=position,
                        confidence_urgency=urgency,
                        confidence_data_quality=data_quality,
                        competitor_count=outcome.competitor_count,
                        sentiment_score=outcome.sentiment,
                        scout_evidence=outcome.scout_evidence,
                        product_category=outcome.category,
                        measurement_status=outcome.measurement_status,
                        price_applied_at=created,
                        decided_at=created,
                        measured_at=created,
                        created_at=created,
                    )
                )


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
def database(tmp_path, worker_loop, monkeypatch):
    """An empty database the learning tasks read (their session maker is replaced)."""
    database = Database(tmp_path / "learning.db")
    monkeypatch.setattr(intelligence_tasks, "_task_session_maker", lambda: database.async_sessions, raising=False)
    yield database
    worker_loop.run_until_complete(database.async_engine.dispose())
    database.sync_engine.dispose()


@pytest.fixture
def history(database):
    database.add(*HISTORY, *NOT_READ)
    return database


def run(task: str) -> dict:
    """The task's impl function, as its Celery task calls it (no arguments)."""
    return getattr(intelligence_tasks, f"{task}_impl")()


# ---------------------------------------------------------------------------
# Nothing to read
# ---------------------------------------------------------------------------


EMPTY_REASONS = {
    "weekly_feature_compute": "no decided outcomes in recommendation_outcomes in the last 90 days",
    "weekly_prior_update": (
        "category priors are not stored: each process's ScoringEngine keeps its own copy in memory, "
        "so an update made here would reach no recommendation"
    ),
    "refresh_context_cache": (
        "no shared feature cache: FeatureCache lives in one process's memory, "
        "and nothing at recommendation time reads it"
    ),
    "weekly_calibration": "no applied outcome with a measured 7-day revenue change in the last 90 days",
    "weekly_drift_detection": "no decided outcomes in recommendation_outcomes in the last 30 days",
    "weekly_scout_feedback": "no decided outcome with a recorded competitor count in the last 90 days",
    "weekly_analyst_feedback": "no decided outcome with all four confidence components in the last 90 days",
}


@pytest.mark.parametrize("task", LEARNING_TASKS)
def test_on_an_empty_database_each_job_skips_with_a_fixed_reason_logged_once(database, task, caplog):
    with caplog.at_level(logging.INFO, logger=intelligence_tasks.logger.name):
        result = run(task)

    assert result == {"status": "skipped", "reason": EMPTY_REASONS[task]}
    lines = [record.getMessage() for record in caplog.records if "skipped" in record.getMessage()]
    assert lines == [f"[IE] {task} skipped: {EMPTY_REASONS[task]}"]


def test_only_unmeasured_and_rejected_outcomes_skip_calibration(database):
    database.add(Outcome(age_days=8.0), Outcome(decision="rejected", age_days=8.0, lift=None))

    assert run("weekly_calibration") == {"status": "skipped", "reason": EMPTY_REASONS["weekly_calibration"]}
    assert run("weekly_feature_compute")["outcomes_read"] == 2


@pytest.mark.parametrize("task", LEARNING_TASKS)
def test_none_raises_on_schedule(history, task):
    """The Celery task's body: _task_wrapper re-raises whatever the impl raises."""
    outcome = intelligence_tasks._task_wrapper(task, getattr(intelligence_tasks, f"{task}_impl"))

    assert outcome["status"] == "success"
    assert outcome["result"]["status"] in ("completed", "skipped")


# ---------------------------------------------------------------------------
# With measured outcomes
# ---------------------------------------------------------------------------


def test_feature_compute_reads_every_decided_outcome_of_90_days(history):
    result = run("weekly_feature_compute")

    assert result == {
        "status": "completed",
        "outcomes_read": len(DECIDED_90),  # 28: not the pending, the undecided or the 120-day-old one
        "outcomes_with_impact": sum(1 for o in DECIDED_90 if o.lift is not None),
        "categories_processed": 3,
        "categories": ["Electronics", "Garden", "unknown"],
    }
    assert len(DECIDED_90) == 28


def test_calibration_measures_the_applied_and_measured_outcomes(history):
    expected = [CalibrationRecord(o.confidence, o.lift, o.action, o.label) for o in DECIDED_90 if o.measured]
    overall = Calibrator().measure(expected, "all")

    result = run("weekly_calibration")

    assert result["status"] == "completed"
    assert result["outcomes_read"] == len(expected) == 24
    assert result["calibration_quality"] == overall.calibration_quality
    assert overall.pearson_r is not None
    assert result["pearson_r"] == overall.pearson_r
    assert result["categories_measured"] == 3


def test_drift_detection_reads_the_last_30_days(history):
    expected = [
        DriftRecord(str(index), o.label, datetime.now(UTC) - timedelta(days=o.age_days), o.confidence, o.lift, o.action)
        for index, o in enumerate(DECIDED_30)
    ]
    reports = DriftDetector().detect_all_categories(expected)

    result = run("weekly_drift_detection")

    assert result["status"] == "completed"
    assert result["outcomes_read"] == len(DECIDED_30) == 18
    assert result["categories_checked"] == len(reports) == 3
    assert result["alerts_generated"] == sum(1 for report in reports if report.has_drift)
    assert result["drifting_categories"] == sorted(report.category for report in reports if report.has_drift)


def test_scout_feedback_reads_outcomes_with_a_competitor_count(history):
    def days(evidence):
        return 9.0 if evidence == scraped(9.0) else 1.0 if evidence else None

    expected = [
        OutcomeWithDataQuality(
            recommendation_id=str(index),
            category=o.label,
            action=o.action,
            revenue_delta_pct=o.lift,
            data_quality_score=o.components[3] if o.components else 0.5,
            competitor_count=o.competitor_count,
            sentiment_available=o.sentiment is not None,
            days_since_last_scrape=days(o.scout_evidence),
        )
        for index, o in enumerate(DECIDED_90)
        if o.competitor_count is not None
    ]
    report = ScoutFeedbackAnalyzer().analyze(expected)

    result = run("weekly_scout_feedback")

    assert result == {
        "status": "completed",
        "outcomes_read": 18,  # not the 10 Garden outcomes recorded without a competitor count
        "categories_analyzed": len(report.category_summaries),
        "failures": report.total_failures,
        "failures_with_data_gaps": report.total_failures_with_data_gaps,
        "priority_changes": len(report.significant_adjustments),
    }
    assert result["priority_changes"] > 0


def test_analyst_feedback_reads_outcomes_with_all_four_components(history):
    expected = [
        OutcomeWithComponents(str(index), o.label, o.action, o.lift, o.confidence, *o.components)
        for index, o in enumerate(DECIDED_90)
        if o.components is not None
    ]
    report = AnalystFeedbackAnalyzer().analyze(expected)

    result = run("weekly_analyst_feedback")

    assert len(expected) == 25  # not the two rejected and the uncategorised one, recorded without components
    assert result == {
        "status": "completed",
        "outcomes_read": 25,
        "categories_analyzed": len(report.category_recommendations),
        "weight_changes_recommended": len(report.categories_with_changes),
    }
    assert result["categories_analyzed"] >= 1


@pytest.mark.parametrize("task", ["weekly_prior_update", "refresh_context_cache"])
def test_priors_and_context_cache_skip_with_outcomes_too(history, task):
    assert run(task) == {"status": "skipped", "reason": EMPTY_REASONS[task]}


# ---------------------------------------------------------------------------
# The records
# ---------------------------------------------------------------------------


def _records(database) -> dict:
    """OutcomeRecords read through batch_tasks's fetcher, by recommendation confidence."""
    with database.sync_session() as session:
        from services.scoring.learning.outcome_records import decided_outcomes_query

        rows = session.execute(decided_outcomes_query(datetime.now(UTC) - timedelta(days=90))).mappings().all()
        return {record.confidence_score: record for record in map(batch_tasks.row_to_outcome_record, rows)}


def test_what_an_outcome_record_gets_from_a_row(database):
    database.add(
        Outcome(
            decision="auto_applied", confidence=0.11, lift=10.0, baseline=("300.00", 6, 48), after_7d=("1155.00", 21)
        ),
        Outcome(decision="modified", confidence=0.22, actual_price="53.00"),
        Outcome(decision="rejected", confidence=0.33, actual_price="55.00"),
        Outcome(decision="expired", confidence=0.44),
    )

    records = _records(database)

    applied, modified, rejected, expired = (records[c] for c in (0.11, 0.22, 0.33, 0.44))
    assert (applied.action, modified.action, rejected.action, expired.action) == (
        "accepted",
        "modified",
        "rejected",
        "ignored",
    )
    assert applied.recommended_change_pct == pytest.approx(0.10)
    assert (applied.recommended_price, applied.original_price) == (55.0, 50.0)
    assert (applied.revenue_before_7d, applied.units_before_7d) == (1050.0, 21)  # 48 hours scaled to 7 days
    assert (applied.revenue_after_7d, applied.units_after_7d, applied.revenue_delta_pct) == (1155.0, 21, 10.0)
    assert (modified.actual_price_set, modified.merchant_modified_to) == (53.0, 53.0)
    assert (rejected.actual_price_set, rejected.merchant_modified_to) == (None, None)
    assert (expired.revenue_before_7d, expired.units_before_7d) == (None, None)  # no baseline
    assert applied.strategy_arm is None and applied.is_exploration is False


def test_days_since_the_last_scrape_comes_from_the_scout_evidence():
    from services.scoring.learning.outcome_records import days_since_last_scrape

    assert days_since_last_scrape(scraped(9.0)) == 9.0
    assert days_since_last_scrape({"scouted_at": "2026-11-20T09:00:00+00:00", "competitors": []}) is None
    assert days_since_last_scrape(None) is None
    assert days_since_last_scrape({"match_details": {}}) is None


# ---------------------------------------------------------------------------
# batch_tasks's reader
# ---------------------------------------------------------------------------


def test_the_learning_cycle_sql_names_only_tables_and_columns_that_exist():
    sql = batch_tasks.build_outcome_fetcher_sql(30)

    assert not re.search(r"pricing_outcomes|pricing_impacts|pricing_recommendations", sql)
    assert "FROM recommendation_outcomes" in sql
    assert "NOW() - INTERVAL '30 days'" in sql
    for table in (RecommendationOutcome.__table__, PriceRecommendation.__table__):
        named = set(re.findall(rf"\b{table.name}\.(\w+)", sql))
        assert named, table.name
        assert named <= set(table.columns.keys()), named - set(table.columns.keys())


def test_the_learning_cycle_fetches_recommendation_outcomes(history, monkeypatch):
    """batch_tasks's orchestrator, with db.session's sync session on the test database."""
    monkeypatch.setitem(sys.modules, "db.session", SimpleNamespace(get_sync_session=history.sync_session))
    monkeypatch.setattr(batch_tasks, "_feature_cache", None)

    cycle = batch_tasks._get_orchestrator().run_full_cycle(cycle_id="test")

    assert cycle.success, cycle.error
    assert cycle.outcome_records_fetched == len(DECIDED_90)
    assert cycle.categories_computed == 3

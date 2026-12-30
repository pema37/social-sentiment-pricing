"""
Intelligence Environment Celery Tasks
=======================================
Phase 5 — Integration Wiring

Thin Celery wrappers around Phase 3 framework-agnostic orchestrators.
Each task: get DB session > call orchestrator > log result.

Combined Celery Beat Schedule (all phases):
  2:00 AM  — measure_7d_outcomes        (Phase 1, Daily)
  3:00 AM  — measure_14d_outcomes       (Phase 1, Daily)
  4:00 AM  — measure_30d_outcomes       (Phase 1, Daily)
  4:00 AM  — weekly_feature_compute     (Phase 3A, Sunday)
  4:30 AM  — refresh_benchmark_views    (Phase 1, Daily)
  5:00 AM  — weekly_prior_update        (Phase 3A, Sunday)
  5:30 AM  — refresh_context_cache      (Phase 3A, Sunday)
  6:00 AM  — daily_bandit_update        (Phase 3B, Daily)
  6:30 AM  — weekly_convergence_check   (Phase 3B, Sunday)
  7:00 AM  — persist_bandit_state       (Phase 3B, Daily)

Learning jobs (Blocks A and C, fixed 2026-12-11): they read recommendation_outcomes
through services/scoring/learning/outcome_records.py, on an async session of their own
(run on the worker's loop with workers.event_loop.run_async). Until then four of them
raised on every run (db.session has no SessionLocal; FeatureEngineer and PriorUpdater
take no db_session; ScoutFeedback and AnalystFeedback do not exist) and three computed
nothing from an empty list. Each one now returns
  {"status": "completed", "outcomes_read": N, ...}  or
  {"status": "skipped", "reason": <fixed text>}     (logged as one fixed line)
What they compute is returned, and logged by _task_wrapper; nothing stores it (no table
holds priors, calibration maps, drift alerts, scraping priorities or fusion weights).

Bandit jobs (Block B, fixed 2026-12-11): they raised on every run (db.session has no
SessionLocal; ExperimentManager takes no db_session and has none of the methods they called;
the reader they were meant for named pricing_outcomes, pricing_recommendations and
pricing_impacts, tables no migration creates). Now, each on async sessions of its own:
  daily_bandit_update       rebuilds every arm's posterior from all decided outcomes credited
                            to an arm (experiment_tasks.fetch_attributed_outcomes, rebuild)
  persist_bandit_state      rebuilds it the same way and writes it to bandit_state, one row
                            per category (bandit_state_store.save_bandit_state), deleting
                            the rows of categories the outcomes no longer give
  weekly_convergence_check  reads bandit_state, checks each category for a winning arm, and
                            writes converged_arm and convergence_confidence
An outcome is credited to the arm its recommendation records in factors["ie_experiment"],
written only when the recommendation used the IE's price (never today, BUG-319): until then
the first two skip with a fixed reason. None of the three raises: an error (a database error
such as bandit_state missing, or any other) returns {"status": "failed", "reason": <fixed text>,
"error_type": ...}; the log names the error's type, never its text, and has no traceback.

Location: backend/workers/tasks/intelligence_tasks.py
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from workers.event_loop import run_async

logger = logging.getLogger(__name__)

# How far back the weekly learning jobs read outcomes.
LEARNING_LOOKBACK_DAYS = 90
# Drift detection compares the last 7 days with days 7 to 30 before now (DriftDetector's
# windows), so it reads 30 days.
DRIFT_LOOKBACK_DAYS = 30

# Why a learning job did nothing. Fixed texts: each is logged as one line, as it is.
SKIP_NO_DECIDED_OUTCOMES = f"no decided outcomes in recommendation_outcomes in the last {LEARNING_LOOKBACK_DAYS} days"
SKIP_NO_MEASURED_OUTCOMES = (
    f"no applied outcome with a measured 7-day revenue change in the last {LEARNING_LOOKBACK_DAYS} days"
)
SKIP_NO_RECENT_OUTCOMES = f"no decided outcomes in recommendation_outcomes in the last {DRIFT_LOOKBACK_DAYS} days"
SKIP_NO_DATA_QUALITY_SIGNALS = (
    f"no decided outcome with a recorded competitor count in the last {LEARNING_LOOKBACK_DAYS} days"
)
SKIP_NO_COMPONENT_SCORES = (
    f"no decided outcome with all four confidence components in the last {LEARNING_LOOKBACK_DAYS} days"
)
SKIP_NO_PRIOR_STORE = (
    "category priors are not stored: each process's ScoringEngine keeps its own copy in memory, "
    "so an update made here would reach no recommendation"
)
SKIP_NO_CONTEXT_CACHE = (
    "no shared feature cache: FeatureCache lives in one process's memory, and nothing at recommendation time reads it"
)
# Why a bandit job did nothing, or failed. Fixed texts, logged as they are.
SKIP_NO_ARM_ATTRIBUTION = (
    "no decided outcome records a known strategy arm and a product category (the arm is stored only "
    "in price_recommendations.factors.ie_experiment, when the IE's price was used)"
)
SKIP_NO_BANDIT_STATE = "bandit_state holds no category: persist_bandit_state has not written any"
FAILED_DATABASE = "the database could not be read or written"
FAILED_UNEXPECTED = "the job stopped on an unexpected error"

# ---------------------------------------------------------------------------
# Task registry — import the Celery app
# ---------------------------------------------------------------------------


# Lazy import to avoid circular deps at module level
def _get_celery_app():
    from workers.celery_app import celery_app

    return celery_app


def _task_session_maker():
    """An async session maker for one run of a learning job (a NullPool engine, as each task module makes)."""
    from workers.tasks.benchmark_refresh_tasks import get_task_session_maker

    return get_task_session_maker()


def _skipped(task_name: str, reason: str) -> dict:
    logger.info("[IE] %s skipped: %s", task_name, reason)
    return {"status": "skipped", "reason": reason}


def _failed(task_name: str, reason: str, error_type: str) -> dict:
    """A bandit job that stopped: one line with the error's type, never its text (SQL, parameters, the URL)."""
    logger.error("[IE] %s failed: %s (%s)", task_name, reason, error_type)
    return {"status": "failed", "reason": reason, "error_type": error_type}


async def _read_outcomes(session_maker, lookback_days: int, **which: bool) -> list:
    """The rows of fetch_decided_outcomes(). which: its with_scout_evidence and measured_only."""
    from services.scoring.learning.outcome_records import fetch_decided_outcomes

    async with session_maker() as db:
        return await fetch_decided_outcomes(db, lookback_days, **which)


def _by_category(records) -> dict[str, list]:
    grouped: dict[str, list] = defaultdict(list)
    for record in records:
        grouped[record.category].append(record)
    return dict(grouped)


# ---------------------------------------------------------------------------
# Decorator helper for consistent error handling
# ---------------------------------------------------------------------------


def _task_wrapper(task_name: str, fn, *args, **kwargs) -> dict[str, Any]:
    """
    Standard wrapper for all IE tasks:
    - Logs start/end with duration
    - Catches and logs exceptions
    - Returns status dict for monitoring
    """
    start = time.monotonic()
    logger.info("[IE] Starting task: %s", task_name)

    try:
        result = fn(*args, **kwargs)
        duration_ms = (time.monotonic() - start) * 1000
        logger.info("[IE] Task %s completed in %.0fms: %s", task_name, duration_ms, result)
        return {
            "task": task_name,
            "status": "success",
            "duration_ms": round(duration_ms, 2),
            "timestamp": datetime.now(UTC).isoformat(),
            "result": result,
        }
    except Exception as exc:
        duration_ms = (time.monotonic() - start) * 1000
        logger.error(
            "[IE] Task %s failed after %.0fms: %s",
            task_name,
            duration_ms,
            type(exc).__name__,
            exc_info=True,
        )
        # Re-raise so Celery sees the failure and can trigger retry logic
        raise


# ===================================================================
# Phase 3 Block A: Tier 2 Batch Learning Tasks
# ===================================================================


def weekly_feature_compute_impl(session_maker=None) -> dict:
    """
    Compute CategoryFeatures from 90-day outcomes.

    Reads: every decided outcome of the last 90 days (recommendation_outcomes).
    Calls: FeatureEngineer().compute()
    Output: the categories computed (the features are not stored: no table or shared cache holds them).
    """
    return run_async(_weekly_feature_compute(session_maker or _task_session_maker()))


async def _weekly_feature_compute(session_maker) -> dict:
    from services.scoring.learning.feature_engineer import FeatureEngineer
    from services.scoring.learning.outcome_records import to_outcome_record

    rows = await _read_outcomes(session_maker, LEARNING_LOOKBACK_DAYS)
    if not rows:
        return _skipped("weekly_feature_compute", SKIP_NO_DECIDED_OUTCOMES)

    records = [to_outcome_record(row) for row in rows]
    features = FeatureEngineer().compute(records)
    return {
        "status": "completed",
        "outcomes_read": len(records),
        "outcomes_with_impact": sum(1 for record in records if record.has_impact_data),
        "categories_processed": len(features),
        "categories": sorted(features),
    }


def weekly_prior_update_impl() -> dict:
    """
    Update CategoryPriorStore from computed features: skipped.

    The priors live in each ScoringEngine's own CategoryPriorStore, in process memory; no
    table holds them, so an update made in this worker would reach no recommendation.
    """
    return _skipped("weekly_prior_update", SKIP_NO_PRIOR_STORE)


def refresh_context_cache_impl() -> dict:
    """
    Refresh the ContextInjector cache for hot-path reads: skipped.

    ContextInjector is a pure transformer and FeatureCache lives in one process's memory;
    nothing at recommendation time reads a cache (IEOrchestrator asks ContextInjector for
    get_scoring_context, which does not exist: BUG-319).
    """
    return _skipped("refresh_context_cache", SKIP_NO_CONTEXT_CACHE)


# ===================================================================
# Phase 3 Block B: Thompson Sampling Experimentation Tasks
# ===================================================================


def _run_bandit_job(task_name: str, job, session_maker) -> dict:
    """Run a bandit job's coroutine on the worker's loop; it returns, never raises."""
    from sqlalchemy.exc import SQLAlchemyError

    try:
        return run_async(job(session_maker or _task_session_maker()))
    except (SQLAlchemyError, OSError) as exc:
        return _failed(task_name, FAILED_DATABASE, type(exc).__name__)
    except Exception as exc:
        return _failed(task_name, FAILED_UNEXPECTED, type(exc).__name__)


async def _read_credited_outcomes(session_maker) -> list:
    """Every decided outcome credited to a registered strategy arm (experiment_tasks.MeasuredOutcomeRow)."""
    from services.scoring.experimentation.experiment_tasks import fetch_attributed_outcomes
    from services.scoring.experimentation.strategies import StrategyRegistry

    async with session_maker() as db:
        return await fetch_attributed_outcomes(db, StrategyRegistry().list_names())


def daily_bandit_update_impl(session_maker=None) -> dict:
    """
    Rebuild every arm's Thompson Sampling posterior from the outcomes.

    Reads: every decided outcome credited to an arm (recommendation_outcomes, the arm from the
    recommendation's factors["ie_experiment"]); no window, nothing marked.
    Calls: experiment_tasks.rebuild(): each outcome is a pull of its arm, and updates its Beta
    posterior once its result is known: a success when the price was applied (accepted,
    modified or auto-applied) and its 7-day revenue change is positive; a failure when that
    change is not positive, or when the recommendation was rejected or expired. An applied
    price whose 7-day change is not measured yet is a pull only.
    Output: the counts, per category (persist_bandit_state stores the posterior).
    """
    return _run_bandit_job("daily_bandit_update", _daily_bandit_update, session_maker)


async def _daily_bandit_update(session_maker) -> dict:
    from services.scoring.experimentation.experiment_tasks import rebuild

    rows = await _read_credited_outcomes(session_maker)
    if not rows:
        return _skipped("daily_bandit_update", SKIP_NO_ARM_ATTRIBUTION)

    _runner, update = rebuild(rows)
    if not update.success:
        return _failed("daily_bandit_update", FAILED_UNEXPECTED, update.error_type or "Exception")
    return {
        "status": "completed",
        "outcomes_read": update.outcomes_fetched - update.outcomes_skipped,
        "outcomes_observed": update.outcomes_processed,
        "successes": update.successes,
        "failures": update.failures,
        "categories": update.category_breakdown,
    }


def weekly_convergence_check_impl(session_maker=None) -> dict:
    """
    Check which categories have a statistically significant winning arm.

    Reads: bandit_state, as persist_bandit_state wrote it.
    Calls: ThompsonSamplingBandit.has_converged() for each category (ExperimentTaskRunner).
    Writes: bandit_state.converged_arm and convergence_confidence (the estimated probability
    that the winner is the best arm); both NULL for a category that has not converged.
    A row whose arm_states cannot be read is left as it is, and counted.
    """
    return _run_bandit_job("weekly_convergence_check", _weekly_convergence_check, session_maker)


async def _weekly_convergence_check(session_maker) -> dict:
    from services.scoring.experimentation.bandit_state_store import (
        load_bandit_state,
        restore_bandit,
        save_convergence,
        winning_probability,
    )
    from services.scoring.experimentation.experiment_manager import ExperimentManager
    from services.scoring.experimentation.experiment_tasks import ExperimentTaskRunner
    from services.scoring.experimentation.strategies import StrategyRegistry

    async with session_maker() as db:
        rows = await load_bandit_state(db)
        if not rows:
            return _skipped("weekly_convergence_check", SKIP_NO_BANDIT_STATE)

        bandit, unreadable = restore_bandit(rows)
        converged: list[str] = []
        checked = 0
        if bandit is not None:
            runner = ExperimentTaskRunner(ExperimentManager(registry=StrategyRegistry(), bandit=bandit), tuple)
            report = runner.run_convergence_check()
            checked = report.categories_checked
            for detail in report.convergence_details:
                category = detail["category"]
                winner = detail["winner"] if detail["converged"] else None
                confidence = winning_probability(bandit, category, winner) if winner else None
                await save_convergence(db, category, winner, confidence)
                if winner:
                    converged.append(category)
            await db.commit()

    return {
        "status": "completed",
        "categories_checked": checked,
        "categories_converged": len(converged),
        "converged_categories": sorted(converged),
        "unreadable_rows": unreadable,
    }


def persist_bandit_state_impl(session_maker=None) -> dict:
    """
    Store the posterior in bandit_state, one row per category.

    Reads: as daily_bandit_update, and rebuilds the posterior the same way (no state is
    kept between tasks).
    Writes: bandit_state.arm_states ({arm: {alpha, beta, pulls, wins, ...}}, what the
    intelligence routes read), total_pulls, last_updated and metadata; updates the
    category's row, or adds one. converged_arm is the weekly check's and is left alone.
    Deletes the row of every category no outcome is credited to any more (all of them when
    none is, and the task still skips with its fixed reason): the table holds what the
    outcomes give. Output: categories_removed, the rows deleted.
    """
    return _run_bandit_job("persist_bandit_state", _persist_bandit_state, session_maker)


async def _persist_bandit_state(session_maker) -> dict:
    from services.scoring.experimentation.bandit_state_store import remove_other_categories, save_bandit_state
    from services.scoring.experimentation.experiment_tasks import rebuild

    rows = await _read_credited_outcomes(session_maker)
    if not rows:
        async with session_maker() as db:
            removed = await remove_other_categories(db, ())
            await db.commit()
        return {**_skipped("persist_bandit_state", SKIP_NO_ARM_ATTRIBUTION), "categories_removed": removed}

    runner, update = rebuild(rows)
    if not update.success:
        return _failed("persist_bandit_state", FAILED_UNEXPECTED, update.error_type or "Exception")
    bandit = runner.manager.bandit
    async with session_maker() as db:
        persisted = await save_bandit_state(db, bandit)
        removed = await remove_other_categories(db, bandit.categories)
        await db.commit()
    return {
        "status": "completed",
        "outcomes_read": update.outcomes_fetched - update.outcomes_skipped,
        "categories_persisted": persisted,
        "categories_removed": removed,
    }


# ===================================================================
# Phase 3 Block C: Backward Learning Tasks
# ===================================================================


def weekly_calibration_impl(session_maker=None) -> dict:
    """
    Measure confidence calibration, overall and per category.

    Reads: the last 90 days' outcomes whose price was applied and whose 7-day revenue
    change is measured (recommendation_outcomes).
    Calls: Calibrator().measure()
    Output: calibration quality (no map is stored: no table holds calibration maps).
    """
    return run_async(_weekly_calibration(session_maker or _task_session_maker()))


async def _weekly_calibration(session_maker) -> dict:
    from services.scoring.learning.calibrator import Calibrator
    from services.scoring.learning.outcome_records import to_calibration_record

    rows = await _read_outcomes(session_maker, LEARNING_LOOKBACK_DAYS, measured_only=True)
    records = [to_calibration_record(row) for row in rows]
    if not records:
        return _skipped("weekly_calibration", SKIP_NO_MEASURED_OUTCOMES)

    calibrator = Calibrator()
    overall = calibrator.measure(records, "all")
    by_category = {
        category: calibrator.measure(category_records, category)
        for category, category_records in _by_category(records).items()
    }
    return {
        "status": "completed",
        "outcomes_read": len(records),
        "calibration_quality": overall.calibration_quality,
        "pearson_r": overall.pearson_r,
        "categories_measured": len(by_category),
        "categories_needing_calibration": sorted(
            category for category, report in by_category.items() if report.needs_calibration
        ),
    }


def weekly_drift_detection_impl(session_maker=None) -> dict:
    """
    Run drift detection: correlation drop, KS shift, acceptance trends.

    Reads: every decided outcome of the last 30 days (recommendation_outcomes).
    Calls: DriftDetector().detect_all_categories()
    Output: the categories drifting (the alerts are not stored: no table holds them).
    """
    return run_async(_weekly_drift_detection(session_maker or _task_session_maker()))


async def _weekly_drift_detection(session_maker) -> dict:
    from services.scoring.learning.drift_detector import DriftDetector, DriftSeverity
    from services.scoring.learning.outcome_records import to_drift_record

    rows = await _read_outcomes(session_maker, DRIFT_LOOKBACK_DAYS)
    if not rows:
        return _skipped("weekly_drift_detection", SKIP_NO_RECENT_OUTCOMES)

    records = [to_drift_record(row) for row in rows]
    reports = DriftDetector().detect_all_categories(records)
    drifting = [report for report in reports if report.has_drift]
    return {
        "status": "completed",
        "outcomes_read": len(records),
        "categories_checked": len(reports),
        "alerts_generated": len(drifting),
        "critical_alerts": sum(1 for report in drifting if report.overall_severity == DriftSeverity.CRITICAL),
        "drifting_categories": sorted(report.category for report in drifting),
    }


def weekly_scout_feedback_impl(session_maker=None) -> dict:
    """
    Backward learning: correlate failures with data gaps.

    Reads: the last 90 days' decided outcomes whose competitor count was recorded, with
    their Scout evidence (recommendation_outcomes).
    Calls: ScoutFeedbackAnalyzer().analyze()
    Output: the scraping priority changes found (no scraping scheduler reads them yet).
    """
    return run_async(_weekly_scout_feedback(session_maker or _task_session_maker()))


async def _weekly_scout_feedback(session_maker) -> dict:
    from services.scoring.learning.outcome_records import has_data_quality_signals, to_data_quality_record
    from services.scoring.learning.scout_feedback import ScoutFeedbackAnalyzer

    rows = await _read_outcomes(session_maker, LEARNING_LOOKBACK_DAYS, with_scout_evidence=True)
    records = [to_data_quality_record(row) for row in rows if has_data_quality_signals(row)]
    if not records:
        return _skipped("weekly_scout_feedback", SKIP_NO_DATA_QUALITY_SIGNALS)

    report = ScoutFeedbackAnalyzer().analyze(records)
    return {
        "status": "completed",
        "outcomes_read": len(records),
        "categories_analyzed": len(report.category_summaries),
        "failures": report.total_failures,
        "failures_with_data_gaps": report.total_failures_with_data_gaps,
        "priority_changes": len(report.significant_adjustments),
    }


def weekly_analyst_feedback_impl(session_maker=None) -> dict:
    """
    Backward learning: correlate component scores with outcomes.

    Reads: the last 90 days' decided outcomes with all four confidence components
    (recommendation_outcomes).
    Calls: AnalystFeedbackAnalyzer().analyze()
    Output: the categories whose fusion weights should change (nothing applies them yet).
    """
    return run_async(_weekly_analyst_feedback(session_maker or _task_session_maker()))


async def _weekly_analyst_feedback(session_maker) -> dict:
    from services.scoring.learning.analyst_feedback import AnalystFeedbackAnalyzer
    from services.scoring.learning.outcome_records import has_component_scores, to_component_record

    rows = await _read_outcomes(session_maker, LEARNING_LOOKBACK_DAYS)
    records = [to_component_record(row) for row in rows if has_component_scores(row)]
    if not records:
        return _skipped("weekly_analyst_feedback", SKIP_NO_COMPONENT_SCORES)

    report = AnalystFeedbackAnalyzer().analyze(records)
    return {
        "status": "completed",
        "outcomes_read": len(records),
        "categories_analyzed": len(report.category_recommendations),
        "weight_changes_recommended": len(report.categories_with_changes),
    }


# ===================================================================
# Register all tasks with Celery
# ===================================================================

# Get the Celery app
app = _get_celery_app()


# -- Phase 3 Block A --
@app.task(name="ie.weekly_feature_compute", bind=True, max_retries=2, default_retry_delay=300, acks_late=True)
def weekly_feature_compute(self):
    return _task_wrapper("weekly_feature_compute", weekly_feature_compute_impl)


@app.task(name="ie.weekly_prior_update", bind=True, max_retries=2, default_retry_delay=300, acks_late=True)
def weekly_prior_update(self):
    return _task_wrapper("weekly_prior_update", weekly_prior_update_impl)


@app.task(name="ie.refresh_context_cache", bind=True, max_retries=2, default_retry_delay=60, acks_late=True)
def refresh_context_cache(self):
    return _task_wrapper("refresh_context_cache", refresh_context_cache_impl)


# -- Phase 3 Block B --
@app.task(name="ie.daily_bandit_update", bind=True, max_retries=3, default_retry_delay=120, acks_late=True)
def daily_bandit_update(self):
    return _task_wrapper("daily_bandit_update", daily_bandit_update_impl)


@app.task(name="ie.weekly_convergence_check", bind=True, max_retries=2, default_retry_delay=300, acks_late=True)
def weekly_convergence_check(self):
    return _task_wrapper("weekly_convergence_check", weekly_convergence_check_impl)


@app.task(name="ie.persist_bandit_state", bind=True, max_retries=3, default_retry_delay=60, acks_late=True)
def persist_bandit_state(self):
    return _task_wrapper("persist_bandit_state", persist_bandit_state_impl)


# -- Phase 3 Block C --
@app.task(name="ie.weekly_calibration", bind=True, max_retries=2, default_retry_delay=300, acks_late=True)
def weekly_calibration(self):
    return _task_wrapper("weekly_calibration", weekly_calibration_impl)


@app.task(name="ie.weekly_drift_detection", bind=True, max_retries=2, default_retry_delay=300, acks_late=True)
def weekly_drift_detection(self):
    return _task_wrapper("weekly_drift_detection", weekly_drift_detection_impl)


@app.task(name="ie.weekly_scout_feedback", bind=True, max_retries=2, default_retry_delay=300, acks_late=True)
def weekly_scout_feedback(self):
    return _task_wrapper("weekly_scout_feedback", weekly_scout_feedback_impl)


@app.task(name="ie.weekly_analyst_feedback", bind=True, max_retries=2, default_retry_delay=300, acks_late=True)
def weekly_analyst_feedback(self):
    return _task_wrapper("weekly_analyst_feedback", weekly_analyst_feedback_impl)


# ===================================================================
# Beat schedule entries to merge into celery_app.py
# ===================================================================

# options.expires, in seconds, is a little less than the time to an entry's next run, as in
# celery_app.py: a job no worker took by then is dropped (2026-12-23).
IE_BEAT_SCHEDULE = {
    # Phase 3 Block A: Tier 2 Batch Learning (Sunday)
    "ie-weekly-feature-compute": {
        "task": "ie.weekly_feature_compute",
        "schedule": {
            "minute": 0,
            "hour": 4,
            "day_of_week": 0,  # Sunday
        },
        "options": {"expires": 518400},
    },
    "ie-weekly-prior-update": {
        "task": "ie.weekly_prior_update",
        "schedule": {
            "minute": 0,
            "hour": 5,
            "day_of_week": 0,
        },
        "options": {"expires": 518400},
    },
    "ie-refresh-context-cache": {
        "task": "ie.refresh_context_cache",
        "schedule": {
            "minute": 30,
            "hour": 5,
            "day_of_week": 0,
        },
        "options": {"expires": 518400},
    },
    # Phase 3 Block B: Thompson Sampling (Daily / Sunday)
    "ie-daily-bandit-update": {
        "task": "ie.daily_bandit_update",
        "schedule": {
            "minute": 0,
            "hour": 6,
        },
        "options": {"expires": 82800},
    },
    "ie-weekly-convergence-check": {
        "task": "ie.weekly_convergence_check",
        "schedule": {
            "minute": 30,
            "hour": 6,
            "day_of_week": 0,
        },
        "options": {"expires": 518400},
    },
    "ie-persist-bandit-state": {
        "task": "ie.persist_bandit_state",
        "schedule": {
            "minute": 0,
            "hour": 7,
        },
        "options": {"expires": 82800},
    },
    # Phase 3 Block C: Backward Learning (Sunday)
    "ie-weekly-calibration": {
        "task": "ie.weekly_calibration",
        "schedule": {
            "minute": 30,
            "hour": 7,
            "day_of_week": 0,
        },
        "options": {"expires": 518400},
    },
    "ie-weekly-drift-detection": {
        "task": "ie.weekly_drift_detection",
        "schedule": {
            "minute": 0,
            "hour": 8,
            "day_of_week": 0,
        },
        "options": {"expires": 518400},
    },
    "ie-weekly-scout-feedback": {
        "task": "ie.weekly_scout_feedback",
        "schedule": {
            "minute": 30,
            "hour": 8,
            "day_of_week": 0,
        },
        "options": {"expires": 518400},
    },
    "ie-weekly-analyst-feedback": {
        "task": "ie.weekly_analyst_feedback",
        "schedule": {
            "minute": 0,
            "hour": 9,
            "day_of_week": 0,
        },
        "options": {"expires": 518400},
    },
}


# ===================================================================
# Merge helper — call this from celery_app.py
# ===================================================================


def register_ie_beat_schedule(app_instance) -> None:
    """
    Merge IE beat schedules into the existing Celery Beat configuration.

    Usage in celery_app.py:
        from workers.tasks.intelligence_tasks import register_ie_beat_schedule
        register_ie_beat_schedule(celery_app)
    """
    from celery.schedules import crontab

    existing = getattr(app_instance.conf, "beat_schedule", {}) or {}

    for name, config in IE_BEAT_SCHEDULE.items():
        sched = config["schedule"]
        existing[name] = {
            "task": config["task"],
            "schedule": crontab(
                minute=sched.get("minute", 0),
                hour=sched.get("hour", 0),
                day_of_week=sched.get("day_of_week", "*"),
            ),
            "options": dict(config.get("options", {})),
        }

    app_instance.conf.beat_schedule = existing
    logger.info("[IE] Registered %d beat schedule entries", len(IE_BEAT_SCHEDULE))

"""
Experiment Tasks — Background jobs for the experimentation system.

Schedule (the Celery tasks ie.* in workers/tasks/intelligence_tasks.py, IE_BEAT_SCHEDULE):
  - daily_bandit_update:       Daily 06:00 UTC
  - weekly_convergence_check:  Sunday 06:30 UTC
  - persist_bandit_state:      Daily 07:00 UTC

These tasks complement the learning cycle (batch_tasks.py):
  - batch_tasks runs Sunday 04:00-05:30 (features → priors → cache)
  - experiment_tasks runs daily 06:00-07:00 (outcomes → bandit → persist)

Fixed 2026-12-11. The posterior is rebuilt, not added to: each run starts every arm at its
prior and feeds it all the decided outcomes credited to an arm (rebuild()), so nothing has to
be marked as processed and two runs give the same posterior. Outcomes are read from
recommendation_outcomes (fetch_attributed_outcomes()); before, the reader named
pricing_outcomes, pricing_recommendations and pricing_impacts, tables no migration creates,
and took the arm and the processed flag from pricing_outcomes (strategy_arm, is_exploration,
bandit_processed). recommendation_outcomes had columns of those names from migration ie003
until eb1b1cb111ad dropped them.

Success is bandit.py's: the recommendation was acted on (accepted, modified or, since
2026-12-11, auto-applied) and its measured 7-day revenue change is positive. A rejected or
expired recommendation is a failure (before, too: the runner fed every outcome it was given
to the bandit, and one not acted on was never a success). An applied price whose 7-day change
is not measured yet is a pull of its arm, not yet a result (MeasuredOutcomeRow.observed).

Which arm an outcome is credited to: the one its recommendation records,
price_recommendations.factors["ie_experiment"]["strategy_name"]. No column holds an arm (the
outcome's strategist_evidence carries a copy of the same factors when the typed Strategist
evidence was built). The recommendation service writes it only when it used the IE's price,
which never happens today (BUG-319), so no outcome is credited to any arm yet.
ExperimentManager keeps assignments in memory only, and the experiment_assignments table was
dropped (eb1b1cb111ad) and never restored. An outcome without an arm the registry knows, or
without a product category (an arm is chosen per category; the category the IE chose for is
not recorded, so the outcome's product_category stands for it), is not credited to any arm:
nothing is made up for it.

Phase 3 Intelligence Environment — Block B, File 8.

Place at: backend/services/scoring/experimentation/experiment_tasks.py
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .bandit import ThompsonSamplingBandit
from .experiment_manager import (
    ExperimentAssignment,
    ExperimentManager,
)
from .strategies import StrategyRegistry

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import Select

logger = logging.getLogger(__name__)

# merchant_decision values of a recorded decision (pending and awaiting_decision are not one):
# those whose price was applied (and is measured afterwards), and those whose price was not
# (a failure of the arm as soon as the decision is recorded).
APPLIED_ACTIONS = ("accepted", "modified", "auto_applied")
NOT_APPLIED_ACTIONS = ("rejected", "expired")
DECIDED_ACTIONS = APPLIED_ACTIONS + NOT_APPLIED_ACTIONS

# Where the recommendation service records the arm the IE chose:
# price_recommendations.factors["ie_experiment"]["strategy_name"].
ARM_PATH = ("ie_experiment", "strategy_name")


# ──────────────────────────────────────────────────────────
# TASK RESULTS
# ──────────────────────────────────────────────────────────


@dataclass
class BanditUpdateResult:
    """Result of a daily bandit update cycle."""

    task_id: str
    started_at: datetime
    completed_at: datetime | None = None

    # Processing stats
    outcomes_fetched: int = 0
    outcomes_processed: int = 0  # Observed: they updated the posterior
    outcomes_skipped: int = 0  # No category, or an arm the bandit does not have
    successes: int = 0
    failures: int = 0

    # Per-category breakdown
    category_breakdown: dict[str, dict[str, int]] = field(default_factory=dict)
    """{ category: { selections: N, successes: N, failures: N, total: N } }
    selections: outcomes credited to an arm (pulls); total: the observed ones."""

    # Timing
    fetch_time_ms: float = 0
    process_time_ms: float = 0
    total_time_ms: float = 0

    success: bool = False
    error: str | None = None
    error_type: str | None = None

    @property
    def summary(self) -> str:
        status = "SUCCESS" if self.success else f"FAILED: {self.error}"
        return (
            f"BanditUpdate {self.task_id}: {status} | "
            f"{self.outcomes_fetched} fetched → "
            f"{self.outcomes_processed} processed "
            f"({self.successes} wins, {self.failures} losses) | "
            f"{self.total_time_ms:.0f}ms"
        )


@dataclass
class ConvergenceReport:
    """Result of a weekly convergence check."""

    task_id: str
    checked_at: datetime
    categories_checked: int = 0
    categories_converged: int = 0
    convergence_details: list[dict] = field(default_factory=list)
    """[ { category, converged, winner, leader, arms_summary } ]"""

    @property
    def summary(self) -> str:
        return f"Convergence {self.task_id}: {self.categories_converged}/{self.categories_checked} converged"


@dataclass
class PersistenceResult:
    """Result of persisting bandit state."""

    task_id: str
    persisted_at: datetime
    categories_persisted: int = 0
    state_size_bytes: int = 0
    success: bool = False
    error: str | None = None


# ──────────────────────────────────────────────────────────
# OUTCOME ROW STRUCTURE (from DB query)
# ──────────────────────────────────────────────────────────


@dataclass
class MeasuredOutcomeRow:
    """
    A decided outcome credited to a strategy arm, ready for bandit processing.

    One row of attributed_outcomes_query(): a recommendation_outcomes row with a recorded
    decision whose recommendation records the arm the IE chose for it
    (price_recommendations.factors["ie_experiment"]). Each one is a pull of that arm; the
    observed ones (see observed) also update its posterior.
    """

    recommendation_id: str
    category: str
    strategy_name: str
    is_exploration: bool
    revenue_delta_pct: float | None  # recommendation_outcomes.revenue_lift_7d, percent
    action: str  # merchant_decision: accepted, modified, auto_applied, rejected, expired

    @property
    def applied(self) -> bool:
        """The recommendation was acted on: its price was accepted, modified or auto-applied."""
        return self.action in APPLIED_ACTIONS

    @property
    def observed(self) -> bool:
        """
        The outcome's result is known, so it updates the arm's posterior: the recommendation
        was not acted on (rejected or expired: a failure), or its price was applied and the
        7-day revenue change measured. An applied price still waiting for its measurement is
        a pull, not yet a result.
        """
        if self.action in NOT_APPLIED_ACTIONS:
            return True
        return self.applied and self.revenue_delta_pct is not None

    @property
    def success(self) -> bool:
        """
        A recommendation is successful if (bandit.py's definition):
        - It was acted on: its price was applied (accepted, modified, or auto-applied: until
          2026-12-11 an auto-applied outcome was never a success)
        - Revenue impact is positive
        A rejected or expired recommendation is a failure.
        """
        return self.applied and self.revenue_delta_pct is not None and self.revenue_delta_pct > 0

    @property
    def reward(self) -> float:
        """Revenue lift as reward signal."""
        return self.revenue_delta_pct if self.revenue_delta_pct is not None else 0.0


# ──────────────────────────────────────────────────────────
# EXPERIMENT TASK RUNNER
# ──────────────────────────────────────────────────────────


class ExperimentTaskRunner:
    """
    Framework-agnostic runner for experiment background tasks.

    Like LearningCycleOrchestrator in batch_tasks.py, this separates
    task logic from Celery. Dependencies are injected.

    Usage:
        runner = ExperimentTaskRunner(
            experiment_manager=manager,
            outcome_fetcher=lambda: query_db_for_unprocessed_outcomes(),
            state_persister=lambda state: save_to_db(state),
        )
        result = runner.run_daily_update()
    """

    def __init__(
        self,
        experiment_manager: ExperimentManager,
        outcome_fetcher: Callable[[], Sequence[MeasuredOutcomeRow]],
        state_persister: Callable[[dict], bool] | None = None,
    ):
        self._manager = experiment_manager
        self._fetcher = outcome_fetcher
        self._persister = state_persister
        self._history: list[BanditUpdateResult] = []

    @property
    def manager(self) -> ExperimentManager:
        return self._manager

    @property
    def history(self) -> list[BanditUpdateResult]:
        return list(self._history)

    # ──────────────────────────────────────────────
    # DAILY BANDIT UPDATE
    # ──────────────────────────────────────────────

    def run_daily_update(self, task_id: str | None = None) -> BanditUpdateResult:
        """
        Feed the fetched outcomes to the bandit.

        Steps:
        1. Fetch the decided outcomes credited to an arm
        2. For each: count a pull of its arm in its category; if its result is known
           (observed: rejected or expired, or applied with a measured 7-day revenue
           change), determine success/failure and update the arm's posterior
        3. Log per-category breakdown

        Given a fresh bandit and all such outcomes (rebuild()), the result is the posterior
        the outcomes give: nothing needs marking, and running it again changes nothing.

        An error stops the update: the result says failed, with the error's type only
        (error, error_type), and the log line names the type, never the error's text.

        Returns BanditUpdateResult with full audit trail.
        """
        if task_id is None:
            task_id = datetime.now(UTC).strftime("bandit_%Y%m%d_%H%M%S")

        result = BanditUpdateResult(
            task_id=task_id,
            started_at=datetime.now(UTC),
        )
        total_start = time.monotonic()

        try:
            # ── Step 1: Fetch outcomes ──
            t0 = time.monotonic()
            rows = self._fetcher()
            result.outcomes_fetched = len(rows)
            result.fetch_time_ms = (time.monotonic() - t0) * 1000

            if not rows:
                result.success = True
                result.completed_at = datetime.now(UTC)
                result.total_time_ms = (time.monotonic() - total_start) * 1000
                self._history.append(result)
                return result

            # ── Step 2: Process through experiment manager ──
            t1 = time.monotonic()
            category_counts: dict[str, dict[str, int]] = {}
            bandit = self._manager.bandit
            arm_names = set(bandit.arm_names)

            for row in rows:
                if not row.category or row.strategy_name not in arm_names:
                    result.outcomes_skipped += 1
                    continue

                # Every credited outcome is a pull of its arm: the selection itself is not stored.
                bandit.get_arm_state(row.category, row.strategy_name).n_selections += 1
                cat = row.category
                if cat not in category_counts:
                    category_counts[cat] = {"selections": 0, "successes": 0, "failures": 0, "total": 0}
                category_counts[cat]["selections"] += 1
                if not row.observed:
                    continue

                proc_result = self._manager.process_outcome(
                    recommendation_id=row.recommendation_id,
                    success=row.success,
                    reward=row.reward,
                    assignment=ExperimentAssignment(
                        recommendation_id=row.recommendation_id,
                        category=row.category,
                        strategy_name=row.strategy_name,
                        is_exploration=row.is_exploration,
                        assigned_at=datetime.now(UTC),
                        selection_reason="db_replay",
                    ),
                )

                if proc_result is None:
                    result.outcomes_skipped += 1
                    continue

                result.outcomes_processed += 1
                if row.success:
                    result.successes += 1
                else:
                    result.failures += 1

                # Per-category tracking
                category_counts[cat]["total"] += 1
                if row.success:
                    category_counts[cat]["successes"] += 1
                else:
                    category_counts[cat]["failures"] += 1

            result.category_breakdown = category_counts
            result.process_time_ms = (time.monotonic() - t1) * 1000
            result.success = True

        except Exception as e:
            # The type only: the text of an error can carry what it was raised on (SQL,
            # parameters, a URL), and the summary below is logged too.
            result.error = type(e).__name__
            result.error_type = type(e).__name__
            logger.error("Bandit update %s failed (%s)", task_id, result.error_type)

        result.completed_at = datetime.now(UTC)
        result.total_time_ms = (time.monotonic() - total_start) * 1000
        self._history.append(result)
        logger.info(result.summary)

        return result

    # ──────────────────────────────────────────────
    # WEEKLY CONVERGENCE CHECK
    # ──────────────────────────────────────────────

    def run_convergence_check(self, task_id: str | None = None) -> ConvergenceReport:
        """
        Check which categories have converged on a winning strategy.

        Convergence means one strategy is statistically significantly
        better than others (see ThompsonSamplingBandit.has_converged).

        When a category converges:
        - The winner can be locked in (stop experimenting)
        - Or exploration can continue at reduced rate for monitoring
        """
        if task_id is None:
            task_id = datetime.now(UTC).strftime("conv_%Y%m%d_%H%M%S")

        report = ConvergenceReport(
            task_id=task_id,
            checked_at=datetime.now(UTC),
        )

        bandit = self._manager.bandit

        for category in bandit.categories:
            converged, winner = bandit.has_converged(category)
            status = self._manager.get_category_status(category)

            detail = {
                "category": category,
                "converged": converged,
                "winner": winner,
                "leader": status.get("leader"),
                "total_selections": status.get("total_selections", 0),
                "total_updates": status.get("total_updates", 0),
                "arms_summary": {
                    arm["strategy_name"]: {
                        "mean": arm["mean"],
                        "n_selections": arm["n_selections"],
                        "n_updates": arm["n_updates"],
                    }
                    for arm in status.get("arms", [])
                },
            }

            report.convergence_details.append(detail)
            report.categories_checked += 1
            if converged:
                report.categories_converged += 1

        logger.info(report.summary)
        return report

    # ──────────────────────────────────────────────
    # STATE PERSISTENCE
    # ──────────────────────────────────────────────

    def run_persist_state(self, task_id: str | None = None) -> PersistenceResult:
        """
        Hand the bandit state to the injected state_persister.

        The bandit state (all arm α/β values across categories) is
        serialized to JSON and handed over; ThompsonSamplingBandit.from_dict()
        restores it. The persist_bandit_state task does not use this: it writes
        bandit_state through bandit_state_store.save_bandit_state(), and nothing
        restores a bandit from it at startup (the IE builds a new bandit for every
        recommendation).
        """
        if task_id is None:
            task_id = datetime.now(UTC).strftime("persist_%Y%m%d_%H%M%S")

        result = PersistenceResult(
            task_id=task_id,
            persisted_at=datetime.now(UTC),
        )

        try:
            state = self._manager.bandit.to_dict()
            result.categories_persisted = len(state.get("categories", {}))

            import json

            state_json = json.dumps(state)
            result.state_size_bytes = len(state_json.encode("utf-8"))

            if self._persister is not None:
                self._persister(state)

            result.success = True

        except Exception as e:
            result.error = f"{type(e).__name__}: {e!s}"
            logger.exception("State persistence %s failed: %s", task_id, type(e).__name__)

        return result


# ──────────────────────────────────────────────────────────
# READING the outcomes credited to an arm (recommendation_outcomes)
# ──────────────────────────────────────────────────────────


def attributed_outcomes_query(arm_names: Sequence[str]) -> Select:
    """
    Every decided outcome whose recommendation records one of `arm_names`, oldest first.

    From recommendation_outcomes: a recorded decision (DECIDED_ACTIONS; not pending, not
    awaiting one) and a product category. The arm (and is_exploration) come from the
    recommendation's factors["ie_experiment"], joined from price_recommendations. Labelled
    for row_to_measured_outcome(). All of them, not a window: the posterior is rebuilt
    from every outcome on each run.
    """
    from sqlalchemy import select

    from models.price_recommendation import PriceRecommendation
    from models.recommendation_outcome import MeasurementStatus, RecommendationOutcome

    arm = PriceRecommendation.factors[ARM_PATH].as_string()
    return (
        select(
            RecommendationOutcome.recommendation_id,
            RecommendationOutcome.product_category.label("category"),
            arm.label("strategy_name"),
            PriceRecommendation.factors[ARM_PATH[0]].label("experiment"),
            RecommendationOutcome.revenue_lift_7d.label("revenue_delta_pct"),
            RecommendationOutcome.merchant_decision.label("action"),
        )
        .select_from(RecommendationOutcome)
        .join(PriceRecommendation, PriceRecommendation.id == RecommendationOutcome.recommendation_id)
        .where(
            arm.in_(tuple(arm_names)),
            RecommendationOutcome.product_category.is_not(None),
            RecommendationOutcome.product_category != "",
            RecommendationOutcome.merchant_decision.in_(DECIDED_ACTIONS),
            RecommendationOutcome.measurement_status != MeasurementStatus.AWAITING_DECISION.value,
        )
        .order_by(RecommendationOutcome.created_at, RecommendationOutcome.id)
    )


async def fetch_attributed_outcomes(db: AsyncSession, arm_names: Sequence[str]) -> list[MeasuredOutcomeRow]:
    """The rows of attributed_outcomes_query(), as MeasuredOutcomeRow."""
    result = await db.execute(attributed_outcomes_query(arm_names))
    return [row_to_measured_outcome(row) for row in result.mappings()]


def row_to_measured_outcome(row: Mapping[str, Any]) -> MeasuredOutcomeRow:
    """Convert a row of attributed_outcomes_query() (or a dict with its keys) to MeasuredOutcomeRow."""
    experiment = row.get("experiment")
    if isinstance(experiment, Mapping):
        is_exploration = bool(experiment.get("is_exploration", False))
    else:
        is_exploration = bool(row.get("is_exploration", False))
    return MeasuredOutcomeRow(
        recommendation_id=str(row["recommendation_id"]),
        category=str(row.get("category") or ""),
        strategy_name=str(row["strategy_name"]),
        is_exploration=is_exploration,
        revenue_delta_pct=(float(row["revenue_delta_pct"]) if row.get("revenue_delta_pct") is not None else None),
        action=str(row.get("action", "unknown")),
    )


def rebuild(rows: Sequence[MeasuredOutcomeRow]) -> tuple[ExperimentTaskRunner, BanditUpdateResult]:
    """
    The posterior the outcomes give: a new bandit, every registered strategy an arm at its
    prior (as create_ie_orchestrator builds it), fed every row through run_daily_update().
    """
    registry = StrategyRegistry()
    manager = ExperimentManager(registry=registry, bandit=ThompsonSamplingBandit(arm_names=registry.list_names()))
    runner = ExperimentTaskRunner(manager, outcome_fetcher=lambda: rows)
    return runner, runner.run_daily_update()


# ──────────────────────────────────────────────────────────
# CELERY BEAT SCHEDULE
# ──────────────────────────────────────────────────────────

# Not registered anywhere, and its task names do not exist: the schedule in force is
# IE_BEAT_SCHEDULE in workers/tasks/intelligence_tasks.py (tasks ie.daily_bandit_update,
# ie.weekly_convergence_check, ie.persist_bandit_state).
CELERY_BEAT_SCHEDULE = {
    "daily-bandit-update": {
        "task": "services.scoring.experimentation.experiment_tasks.daily_bandit_update",
        "schedule": {
            "minute": 0,
            "hour": 6,
        },
        "description": "Process measured outcomes through Thompson Sampling bandit",
    },
    "weekly-convergence-check": {
        "task": "services.scoring.experimentation.experiment_tasks.weekly_convergence_check",
        "schedule": {
            "minute": 30,
            "hour": 6,
            "day_of_week": 0,  # Sunday
        },
        "description": "Check which categories have converged on winning strategy",
    },
    "daily-persist-bandit-state": {
        "task": "services.scoring.experimentation.experiment_tasks.persist_bandit_state",
        "schedule": {
            "minute": 0,
            "hour": 7,
        },
        "description": "Persist bandit state to DB for crash recovery",
    },
}

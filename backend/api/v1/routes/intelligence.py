"""
Intelligence Environment API Endpoints
=======================================
Phase 5 — Integration Wiring

Dashboard endpoints for:
  - Experiment status (per category)
  - Calibration reports
  - Drift alerts
  - Category performance overview
  - IE pipeline health

Location: backend/api/v1/routes/intelligence.py

All endpoints require authentication via get_current_user dependency.

FIXED (2026-03-28): Moved `datetime` import out of TYPE_CHECKING block so
  that IEHealthStatus.model_rebuild() and IEDashboard.model_rebuild() can
  resolve the `datetime` annotation at runtime. With `from __future__ import
  annotations`, all annotations are strings — model_rebuild() evaluates them
  at call time and needs `datetime` in scope.

FIXED (2026-12-14): Each optional read (the health section's experiment
  counts, the categories, the dashboard's calibration report, the category
  detail's experiment) runs in its own SAVEPOINT (see _optional_read). On
  PostgreSQL a failed statement aborts the transaction, so one failed read
  made every later read of the request fail as well.

FIXED (2026-12-16): The category routes read mv_category_benchmarks by the columns migration
  ie002 creates (product_category, merchant_count, total_outcomes, avg_lift_7d, ...); they named
  columns the view does not have, so on a migrated database the top categories were always [] and
  a category's detail always 500. The view and bandit_state pool every merchant's outcomes in a
  category, so a merchant sees a category's pooled figures, or its experiment, only when at least
  MIN_MERCHANTS merchants contributed to them (k-anonymity, as services/pricing/outcome_benchmarks.py).
  Each arm of an experiment holds the outcomes credited to that arm only, so the minimum holds for
  every arm that holds outcomes (_experiment_categories_shown): one arm below it hides the experiment.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from core.deps import get_current_user
from db.session import get_session
from services.pricing.outcome_benchmarks import DEFAULT_K_ANONYMITY
from services.scoring.ie_flags import ie_enabled_for

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import Select

logger = logging.getLogger(__name__)

# k-anonymity. mv_category_benchmarks and bandit_state each pool the outcomes of every merchant
# selling in a category. A merchant is shown a category's pooled figures (or its experiment) only
# when at least this many merchants contributed to them: the minimum outcome_benchmarks applies to
# the same view, so that no merchant sees figures pooled from fewer merchants.
MIN_MERCHANTS = DEFAULT_K_ANONYMITY

router = APIRouter(prefix="/intelligence", tags=["Intelligence Environment"])


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class ExperimentArmStatus(BaseModel):
    """Status of a single Thompson Sampling arm."""

    arm_name: str
    alpha: float = Field(description="Beta distribution alpha (successes + prior)")
    beta: float = Field(description="Beta distribution beta (failures + prior)")
    pulls: int = Field(description="Total assignments to this arm")
    wins: int = Field(description="Total successful outcomes")
    expected_reward: float = Field(description="alpha / (alpha + beta)")
    is_leader: bool = Field(description="Currently the best-performing arm")


class ExperimentStatus(BaseModel):
    """Experiment status for a product category."""

    category_id: str
    total_pulls: int
    converged: bool
    converged_arm: str | None = None
    convergence_confidence: float | None = None
    arms: list[ExperimentArmStatus]
    last_updated: datetime | None = None
    exploration_rate: float = Field(default=0.05, description="% of pulls reserved for exploration")


class CalibrationReport(BaseModel):
    """Calibration accuracy for a category or global."""

    category_id: str | None = None
    sample_count: int
    pearson_r: float | None = Field(None, description="Correlation between confidence and outcomes")
    calibration_method: str
    confidence_bands: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Per-band accuracy: [{band: '0.7-0.8', predicted: 0.75, actual: 0.68, count: 42}]",
    )
    is_reliable: bool = Field(description="True if sample_count >= 30")
    overconfidence_score: float | None = Field(None, description="Positive = overconfident, negative = underconfident")
    last_calibrated: datetime | None = None


class DriftAlert(BaseModel):
    """Drift detection alert."""

    alert_id: str
    category_id: str
    drift_type: str = Field(description="correlation_drop | distribution_shift | acceptance_change | lift_decline")
    severity: str = Field(description="info | warning | critical")
    metric_name: str
    current_value: float
    threshold: float
    message: str
    detected_at: datetime
    requires_action: bool


class CategoryPerformance(BaseModel):
    """
    Performance summary for a product category, from mv_category_benchmarks (migration ie002).

    The figures pool every merchant's outcomes in the category over the last 90 days (inconclusive
    outcomes left out). A category is listed only when at least MIN_MERCHANTS merchants have
    outcomes in it.
    """

    category_id: str
    category_name: str | None = None
    total_recommendations: int = Field(
        description="Recommendations with a positive, negative or neutral outcome in the category (all merchants)"
    )
    acceptance_rate: float | None = Field(
        default=None,
        description="Always null: the benchmark holds no merchant decisions (positive outcomes are not acceptances)",
    )
    avg_confidence: float = Field(description="Average confidence of those recommendations, 0-1")
    avg_revenue_lift_7d: float | None = Field(
        default=None, description="Average 7-day revenue lift, percent (10.0 = +10%)"
    )
    avg_revenue_lift_14d: float | None = Field(default=None, description="Average 14-day revenue lift, percent")
    avg_revenue_lift_30d: float | None = Field(default=None, description="Average 30-day revenue lift, percent")
    confidence_accuracy_corr: float | None = Field(
        default=None, description="Always null: the benchmark holds no confidence/accuracy correlation"
    )
    active_experiment: bool
    converged_strategy: str | None = None
    data_quality_score: float = Field(description="0-1: the outcomes counted / 50, at most 1 (sample size)")
    merchant_count: int = Field(description=f"Merchants with outcomes in this category (at least {MIN_MERCHANTS})")


class IEHealthStatus(BaseModel):
    """Overall health of the Intelligence Environment pipeline."""

    status: str = Field(description="healthy | degraded | unhealthy: whether its parts can be loaded")
    in_use: bool = Field(description="Whether it recommends this merchant's prices (services/scoring/ie_flags.py)")
    scoring_engine_healthy: bool
    experiment_manager_healthy: bool
    calibrator_healthy: bool
    context_injector_healthy: bool
    last_measurement_run: datetime | None = None
    last_learning_cycle: datetime | None = None
    last_bandit_update: datetime | None = None
    last_calibration: datetime | None = None
    active_experiments: int
    converged_categories: int
    total_categories: int
    drift_alerts_active: int
    pipeline_version: str


IEHealthStatus.model_rebuild()


class IEDashboard(BaseModel):
    """Combined dashboard payload — single API call for the frontend."""

    health: IEHealthStatus
    top_categories: list[CategoryPerformance]
    active_drift_alerts: list[DriftAlert]
    recent_calibration: CalibrationReport | None = None


IEDashboard.model_rebuild()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/health", response_model=IEHealthStatus)
async def get_ie_health(
    db: AsyncSession = Depends(get_session),
    current_user: Any = Depends(get_current_user),
):
    """
    Get overall health status of the Intelligence Environment.

    Checks:
    - Scoring engine importability
    - Last Celery task run times
    - Active experiment count
    - Drift alert count
    """
    try:
        health = await _build_health_status(db, current_user)
        return health
    except Exception as exc:
        # The type only: an exception's text (and its traceback) can quote a statement and its parameters.
        logger.error("IE health check failed: %s", type(exc).__name__)
        return IEHealthStatus(
            status="unhealthy",
            in_use=ie_enabled_for(current_user.id),
            scoring_engine_healthy=False,
            experiment_manager_healthy=False,
            calibrator_healthy=False,
            context_injector_healthy=False,
            active_experiments=0,
            converged_categories=0,
            total_categories=0,
            drift_alerts_active=0,
            pipeline_version="unknown",
        )


@router.get("/dashboard", response_model=IEDashboard)
async def get_ie_dashboard(
    db: AsyncSession = Depends(get_session),
    current_user: Any = Depends(get_current_user),
    top_n: int = Query(default=10, ge=1, le=50, description="Number of top categories to return"),
):
    """
    Combined dashboard payload — single call for the frontend.

    Returns health, top categories by recommendation volume,
    active drift alerts, and latest calibration report. Each section's read runs
    in its own savepoint: a failed read costs only its own section (_optional_read).
    """
    health = await _build_health_status(db, current_user)
    categories = await _get_top_categories(db, current_user, top_n)
    alerts = await _get_active_drift_alerts(db, current_user)
    # _get_calibration_reports catches its database errors itself (an "error" report); its
    # savepoint is rolled back to all the same, which leaves the transaction usable.
    calibration = await _optional_read(
        db,
        "the latest calibration report",
        lambda: _get_latest_calibration(db, current_user),
        lambda: CalibrationReport(sample_count=0, calibration_method="error", is_reliable=False),
    )

    return IEDashboard(
        health=health,
        top_categories=categories,
        active_drift_alerts=alerts,
        recent_calibration=calibration,
    )


@router.get("/experiments", response_model=list[ExperimentStatus])
async def get_experiment_statuses(
    db: AsyncSession = Depends(get_session),
    current_user: Any = Depends(get_current_user),
    category_id: str | None = Query(default=None, description="Filter by category"),
):
    """
    Get Thompson Sampling experiment status for all (or specific) categories.

    Returns per-arm statistics including expected reward, pull counts,
    and convergence detection. bandit_state pools every merchant's outcomes in a category: a
    category is shown only when each of its arms that holds outcomes was built from at least
    MIN_MERCHANTS merchants' outcomes (_experiment_categories_shown); none is shown when that
    cannot be read.
    """
    from sqlalchemy import JSON, bindparam, text

    shown = await _optional_read(
        db,
        "the merchants behind bandit_state (experiments)",
        lambda: _experiment_categories_shown(db, category_id),
        set,
    )
    if not shown:
        return []

    base_sql = """
        SELECT
            bs.category_id,
            bs.arm_states,
            bs.total_pulls,
            bs.converged_arm,
            bs.convergence_confidence,
            bs.last_updated,
            bs.metadata
        FROM bandit_state bs
        WHERE bs.category_id IN (
            SELECT DISTINCT p.category FROM products p
            WHERE p.user_id = :user_id AND p.category IS NOT NULL
        )
    """
    if category_id:
        base_sql += " AND bs.category_id = :category_id"
    base_sql += " AND bs.category_id IN :shown"
    base_sql += " ORDER BY bs.total_pulls DESC"
    # JSON-typed, so the JSONB documents arrive as dicts whatever the driver (asyncpg decodes them itself).
    query = text(base_sql).bindparams(bindparam("shown", expanding=True)).columns(arm_states=JSON, metadata=JSON)

    params: dict[str, Any] = {"user_id": str(current_user.id), "shown": sorted(shown)}
    if category_id:
        params["category_id"] = category_id

    result = await db.execute(query, params)
    rows = result.fetchall()

    statuses = []
    for row in rows:
        arm_states = row.arm_states or {}
        arms = []
        max_reward = 0.0
        for arm_name, state in arm_states.items():
            alpha = state.get("alpha", 1)
            beta_val = state.get("beta", 19)
            expected = alpha / (alpha + beta_val) if (alpha + beta_val) > 0 else 0
            max_reward = max(max_reward, expected)
            arms.append(
                ExperimentArmStatus(
                    arm_name=arm_name,
                    alpha=alpha,
                    beta=beta_val,
                    pulls=state.get("pulls", 0),
                    wins=state.get("wins", 0),
                    expected_reward=round(expected, 4),
                    is_leader=False,
                )
            )

        for arm in arms:
            # expected_reward is rounded to 4 places: compare it with the rounded maximum.
            if arm.expected_reward == round(max_reward, 4) and max_reward > 0:
                arm.is_leader = True
                break

        metadata = row.metadata or {}
        statuses.append(
            ExperimentStatus(
                category_id=row.category_id,
                total_pulls=row.total_pulls or 0,
                converged=row.converged_arm is not None,
                converged_arm=row.converged_arm,
                convergence_confidence=row.convergence_confidence,
                arms=arms,
                last_updated=row.last_updated,
                exploration_rate=metadata.get("exploration_rate", 0.05),
            )
        )

    return statuses


@router.get("/experiments/{category_id}", response_model=ExperimentStatus)
async def get_experiment_status(
    category_id: str,
    db: AsyncSession = Depends(get_session),
    current_user: Any = Depends(get_current_user),
):
    """Get experiment status for a specific category."""
    statuses = await get_experiment_statuses(db, current_user, category_id)
    if not statuses:
        raise HTTPException(status_code=404, detail=f"No experiment found for category {category_id}")
    return statuses[0]


@router.get("/calibration", response_model=list[CalibrationReport])
async def get_calibration_reports(
    db: AsyncSession = Depends(get_session),
    current_user: Any = Depends(get_current_user),
    category_id: str | None = Query(default=None),
    days: int | None = Query(
        default=None,
        ge=1,
        le=365,
        description="Count only outcomes recorded in the last N days (1-365). Without it, outcomes of any date.",
    ),
):
    """
    Get calibration accuracy reports.

    Shows how well predicted confidence correlates with actual outcomes,
    broken down by confidence bands. With `days`, only outcomes recorded in the
    last `days` days count (the Intelligence page sends its time range).
    """
    reports = await _get_calibration_reports(db, current_user, category_id, days=days)
    return reports


@router.get("/drift-alerts", response_model=list[DriftAlert])
async def get_drift_alerts(
    db: AsyncSession = Depends(get_session),
    current_user: Any = Depends(get_current_user),
    severity: str | None = Query(default=None, description="Filter: info | warning | critical"),
    active_only: bool = Query(default=True, description="Only show unresolved alerts"),
):
    """
    Get drift detection alerts.

    Types:
    - correlation_drop: confidence-outcome correlation below threshold
    - distribution_shift: KS statistic detected scoring distribution change
    - acceptance_change: merchant acceptance rate shifted significantly
    - lift_decline: revenue lift trending downward
    """
    alerts = await _get_active_drift_alerts(db, current_user, severity)
    return alerts


@router.get("/categories", response_model=list[CategoryPerformance])
async def get_category_performance(
    db: AsyncSession = Depends(get_session),
    current_user: Any = Depends(get_current_user),
    min_recommendations: int = Query(
        default=5, ge=1, le=1_000_000, description="Only categories with at least this many outcomes"
    ),
):
    """
    Get performance metrics for all product categories.

    Reads from mv_category_benchmarks materialized view for fast lookups.
    """
    categories = await _get_top_categories(db, current_user, limit=100, min_recommendations=min_recommendations)
    return categories


@router.get("/categories/{category_id}", response_model=CategoryPerformance)
async def get_category_detail(
    category_id: str,
    db: AsyncSession = Depends(get_session),
    current_user: Any = Depends(get_current_user),
):
    """
    Get detailed performance for a specific category.

    404 as well when fewer than MIN_MERCHANTS merchants have outcomes in it (k-anonymity: the
    figures pool every merchant's outcomes). The experiment is reported only when the category's
    bandit_state was built from at least MIN_MERCHANTS merchants' outcomes.
    """
    from sqlalchemy import text

    query = text("""
        SELECT
            cb.product_category,
            cb.merchant_count,
            cb.total_outcomes,
            cb.avg_confidence,
            cb.avg_lift_7d,
            cb.avg_lift_14d,
            cb.avg_lift_30d
        FROM mv_category_benchmarks cb
        WHERE cb.product_category = :category_id
        AND cb.merchant_count >= :min_merchants
        AND cb.product_category IN (
            SELECT DISTINCT p.category FROM products p
            WHERE p.user_id = :user_id AND p.category IS NOT NULL
        )
    """)

    result = await db.execute(
        query, {"category_id": category_id, "min_merchants": MIN_MERCHANTS, "user_id": str(current_user.id)}
    )
    row = result.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail=f"No data for category {category_id}")

    async def read_experiment():
        # bandit_state pools every merchant's outcomes too: below the minimum, no experiment is reported.
        if category_id not in await _experiment_categories_shown(db, category_id):
            return None
        exp_result = await db.execute(
            text("SELECT converged_arm FROM bandit_state WHERE category_id = :cid"),
            {"cid": category_id},
        )
        return exp_result.fetchone()

    # Optional, as in the health section: an unreadable bandit_state counts as no experiment.
    exp_row = await _optional_read(db, "bandit_state (category detail)", read_experiment, lambda: None)

    return _category_from_benchmark(
        row,
        active_experiment=(exp_row is not None and exp_row.converged_arm is None if exp_row else False),
        converged_strategy=exp_row.converged_arm if exp_row else None,
    )


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

_T = TypeVar("_T")
_NOT_READ: Any = object()


async def _optional_read(
    db: AsyncSession, what: str, read: Callable[[], Awaitable[_T]], fallback: Callable[[], _T]
) -> _T:
    """
    Run one optional read of a request in its own SAVEPOINT: if it fails, only its own section falls back.

    Fixed 2026-12-14. On PostgreSQL an error in a statement aborts the whole transaction: every
    later statement fails ("current transaction is aborted, commands ignored until end of
    transaction block") until ROLLBACK or ROLLBACK TO SAVEPOINT. The dashboard reads its sections
    in one request session, so one failed read used to cost every section read after it.

    The savepoint always ends with ROLLBACK TO SAVEPOINT, never RELEASE. These reads write nothing,
    and PostgreSQL accepts ROLLBACK TO SAVEPOINT in an aborted transaction, so the request's
    transaction is usable afterwards whether `read` succeeded, raised, or caught a database error
    itself (_get_calibration_reports does). In that last case RELEASE would be refused, and
    SQLAlchemy does not roll back to the savepoint after a refused RELEASE.

    Returns what `read` returned, or fallback() if it raised or no savepoint could be started.
    `what` names the read in the log. Logged: the exception's type only, because a database error's
    text quotes the statement and its parameters.
    """
    try:
        savepoint = await db.begin_nested()
    except Exception as exc:
        logger.warning("Failed to read %s: %s", what, type(exc).__name__)
        return fallback()
    value: Any = _NOT_READ
    try:
        value = await read()
    except Exception as exc:
        logger.warning("Failed to read %s: %s", what, type(exc).__name__)
    finally:
        try:
            await savepoint.rollback()
        except Exception as exc:
            logger.warning("Rolling back to the savepoint of %s failed: %s", what, type(exc).__name__)
    return fallback() if value is _NOT_READ else value


def _rounded(value: Any) -> float | None:
    """A numeric figure of the view (Decimal) as a float rounded to 3 places; None stays None (0 stays 0)."""
    return None if value is None else round(float(value), 3)


def _category_from_benchmark(
    row: Any, *, active_experiment: bool = False, converged_strategy: str | None = None
) -> CategoryPerformance:
    """
    One mv_category_benchmarks row (the columns migration ie002 creates) as a CategoryPerformance.

    avg_lift_* are percentages (the average of recommendation_outcomes.revenue_lift_*, which
    OutcomeMeasurementService stores as (after - baseline) / baseline * 100): sent as they are.
    acceptance_rate and confidence_accuracy_corr have no source in the view: null. positive_count
    counts positive outcomes, not accepted recommendations, so it is not sent as an acceptance.
    """
    total = int(row.total_outcomes or 0)
    return CategoryPerformance(
        category_id=row.product_category,
        total_recommendations=total,
        acceptance_rate=None,
        avg_confidence=_rounded(row.avg_confidence) or 0.0,
        avg_revenue_lift_7d=_rounded(row.avg_lift_7d),
        avg_revenue_lift_14d=_rounded(row.avg_lift_14d),
        avg_revenue_lift_30d=_rounded(row.avg_lift_30d),
        confidence_accuracy_corr=None,
        active_experiment=active_experiment,
        converged_strategy=converged_strategy,
        data_quality_score=min(1.0, total / 50),
        merchant_count=int(row.merchant_count),
    )


def _experiment_arms_query(category_id: str | None = None) -> Select:
    """
    (category_id, strategy_name) of the bandit_state arms credited with outcomes of at least MIN_MERCHANTS merchants.

    bandit_state has one row per category, rebuilt daily (persist_bandit_state) from every merchant's
    outcomes credited to an arm (experiment_tasks.attributed_outcomes_query); each arm of arm_states
    (alpha, beta, pulls, wins) comes from the outcomes credited to that arm only. The row records no
    merchant, so the merchants are counted on the same query, per arm: distinct user_id among the
    outcomes credited to the arm and decided no later than the row's last_updated (the last
    rebuild). An outcome decided after it is not in the stored state and is not counted; one without
    decided_at is not counted either. The count can be too low (the arm then counts as below the
    minimum), never too high for outcomes that still exist.
    """
    from sqlalchemy import and_, distinct, func, select

    from models.recommendation_outcome import RecommendationOutcome
    from services.scoring.experimentation.bandit_state_store import BANDIT_STATE
    from services.scoring.experimentation.experiment_tasks import attributed_outcomes_query
    from services.scoring.experimentation.strategies import StrategyRegistry

    credited = (
        attributed_outcomes_query(StrategyRegistry().list_names())
        .add_columns(
            RecommendationOutcome.user_id.label("merchant_id"),
            RecommendationOutcome.decided_at.label("decided_at"),
        )
        .order_by(None)
        .subquery("credited")
    )
    state = BANDIT_STATE.c
    query = (
        select(state.category_id, credited.c.strategy_name)
        .select_from(
            BANDIT_STATE.join(
                credited,
                and_(credited.c.category == state.category_id, credited.c.decided_at <= state.last_updated),
            )
        )
        .group_by(state.category_id, credited.c.strategy_name)
        .having(func.count(distinct(credited.c.merchant_id)) >= MIN_MERCHANTS)
    )
    if category_id is not None:
        query = query.where(state.category_id == category_id)
    return query


# The figures of a stored arm (stored_arm: ArmState.to_dict() plus pulls and wins) that are non-zero
# once an outcome has been credited to it.
_ARM_OUTCOME_FIGURES = ("pulls", "wins", "n_selections", "n_rewards", "n_updates", "total_reward")


def _arm_holds_outcomes(stored: Any) -> bool:
    """True when a stored arm holds credited outcomes, or cannot be read (then it is assumed to)."""
    if not isinstance(stored, dict):
        return True
    for figure in _ARM_OUTCOME_FIGURES:
        value = stored.get(figure)
        if value is None:
            continue
        try:
            if float(value) != 0:
                return True
        except (TypeError, ValueError):
            return True
    return False


async def _experiment_categories_shown(db: AsyncSession, category_id: str | None = None) -> set[str]:
    """
    The categories whose bandit_state may be shown; raises if unreadable.

    k-anonymity per arm, since each arm's figures come from the outcomes credited to it alone: a
    category is shown only when at least one arm is credited with outcomes of MIN_MERCHANTS merchants
    (_experiment_arms_query; so is the category) and every stored arm that holds outcomes is. A
    category with one arm below the minimum is hidden whole: its total_pulls, converged_arm and
    convergence_confidence pool that arm's figures too. An arm at the prior (no outcome) does not count.
    """
    from sqlalchemy import select

    from services.scoring.experimentation.bandit_state_store import BANDIT_STATE

    arms_result = await db.execute(_experiment_arms_query(category_id))
    arms_at_minimum: dict[str, set[str]] = {}
    for row_category, strategy_name in arms_result.all():
        arms_at_minimum.setdefault(row_category, set()).add(strategy_name)
    if not arms_at_minimum:
        return set()

    state = BANDIT_STATE.c
    states_result = await db.execute(
        select(state.category_id, state.arm_states).where(state.category_id.in_(sorted(arms_at_minimum)))
    )
    shown = set()
    for row_category, arm_states in states_result.all():
        if not isinstance(arm_states, dict):
            continue
        counted = arms_at_minimum[row_category]
        if all(name in counted for name, stored in arm_states.items() if _arm_holds_outcomes(stored)):
            shown.add(row_category)
    return shown


async def _build_health_status(db: AsyncSession, user: Any) -> IEHealthStatus:
    """Build the IE health status by checking component availability."""
    from sqlalchemy import bindparam, text

    scoring_healthy = True
    try:
        from services.scoring.engine import ScoringEngine  # noqa: F401
    except Exception:
        scoring_healthy = False

    experiment_healthy = True
    try:
        from services.scoring.experimentation.experiment_manager import ExperimentManager  # noqa: F401
    except Exception:
        experiment_healthy = False

    calibrator_healthy = True
    try:
        from services.scoring.learning.calibrator import Calibrator  # noqa: F401
    except Exception:
        calibrator_healthy = False

    context_healthy = True
    try:
        from services.scoring.learning.context_injector import ContextInjector  # noqa: F401
    except Exception:
        context_healthy = False

    async def count_experiments() -> tuple[int, int]:
        # Only the experiments the experiment routes show (pooled from at least MIN_MERCHANTS merchants).
        shown = await _experiment_categories_shown(db)
        if not shown:
            return (0, 0)
        result = await db.execute(
            text("""
                SELECT COUNT(*) as total, COUNT(converged_arm) as converged
                FROM bandit_state
                WHERE category_id IN (
                    SELECT DISTINCT p.category FROM products p
                    WHERE p.user_id = :user_id AND p.category IS NOT NULL
                )
                AND category_id IN :shown
            """).bindparams(bindparam("shown", expanding=True)),
            {"user_id": str(user.id), "shown": sorted(shown)},
        )
        row = result.fetchone()
        return (row.total, row.converged) if row else (0, 0)

    # No experiment counted when bandit_state (or the merchants behind it) cannot be read.
    total_cats, converged_cats = await _optional_read(db, "bandit_state (IE health)", count_experiments, lambda: (0, 0))
    active_experiments = total_cats - converged_cats

    all_healthy = all([scoring_healthy, experiment_healthy, calibrator_healthy, context_healthy])
    some_healthy = any([scoring_healthy, experiment_healthy, calibrator_healthy, context_healthy])
    status = "healthy" if all_healthy else ("degraded" if some_healthy else "unhealthy")

    return IEHealthStatus(
        status=status,
        in_use=ie_enabled_for(user.id),
        scoring_engine_healthy=scoring_healthy,
        experiment_manager_healthy=experiment_healthy,
        calibrator_healthy=calibrator_healthy,
        context_injector_healthy=context_healthy,
        active_experiments=active_experiments,
        converged_categories=converged_cats,
        total_categories=total_cats,
        drift_alerts_active=0,
        pipeline_version="ie-v1.0",
    )


async def _get_top_categories(
    db: AsyncSession, user: Any, limit: int = 10, min_recommendations: int = 5
) -> list[CategoryPerformance]:
    """
    Read category performance from mv_category_benchmarks; [] when it cannot be read.

    The user's categories (products.category) with at least `min_recommendations` outcomes and at
    least MIN_MERCHANTS merchants (k-anonymity: the view pools every merchant's outcomes), most
    outcomes first.

    The experiment fields are read as the category detail reads them: from bandit_state, only for
    the categories _experiment_categories_shown allows, in one query for the whole list; an
    unreadable bandit_state counts as no experiment. FIX (2026-12-21, BUG-622): they were never
    read here, so every row of the list and of the dashboard reported no experiment.
    """
    from sqlalchemy import select, text

    from services.scoring.experimentation.bandit_state_store import BANDIT_STATE

    async def read_categories() -> list[Any]:
        result = await db.execute(
            text("""
                SELECT
                    cb.product_category,
                    cb.merchant_count,
                    cb.total_outcomes,
                    cb.avg_confidence,
                    cb.avg_lift_7d,
                    cb.avg_lift_14d,
                    cb.avg_lift_30d
                FROM mv_category_benchmarks cb
                WHERE cb.total_outcomes >= :min_recs
                AND cb.merchant_count >= :min_merchants
                AND cb.product_category IN (
                    SELECT DISTINCT p.category FROM products p
                    WHERE p.user_id = :user_id AND p.category IS NOT NULL
                )
                ORDER BY cb.total_outcomes DESC, cb.product_category
                LIMIT :lim
            """),
            {
                "min_recs": min_recommendations,
                "min_merchants": MIN_MERCHANTS,
                "lim": limit,
                "user_id": str(user.id),
            },
        )
        return result.fetchall()

    rows = await _optional_read(db, "mv_category_benchmarks", read_categories, list)
    if not rows:
        return []

    async def read_experiments() -> dict[str, str | None]:
        """category_id -> converged_arm (None while the experiment runs), for the listed categories
        whose experiment may be shown."""
        shown = {row.product_category for row in rows} & await _experiment_categories_shown(db)
        if not shown:
            return {}
        state = BANDIT_STATE.c
        result = await db.execute(
            select(state.category_id, state.converged_arm).where(state.category_id.in_(sorted(shown)))
        )
        return {category: arm for category, arm in result.all()}

    experiments = await _optional_read(db, "bandit_state (category list)", read_experiments, dict)
    return [
        _category_from_benchmark(
            row,
            active_experiment=row.product_category in experiments and experiments[row.product_category] is None,
            converged_strategy=experiments.get(row.product_category),
        )
        for row in rows
    ]


async def _get_active_drift_alerts(db: AsyncSession, user: Any, severity: str | None = None) -> list[DriftAlert]:
    """
    Get active drift alerts.

    NOTE: Until the drift_detector has a persistence layer this returns empty.
    Phase 5+ should persist alerts to a drift_alerts table.
    """
    return []


async def _get_calibration_reports(
    db: AsyncSession, user: Any, category_id: str | None = None, days: int | None = None
) -> list[CalibrationReport]:
    """
    Get calibration reports.

    Computes per-band accuracy from recommendation_outcomes (fixed 2026-12-11: it read
    pricing_outcomes, pricing_recommendations and pricing_impacts, tables no migration
    creates, so every report was "error"). Counted: the user's outcomes whose price was
    applied (merchant_decision accepted, modified or auto_applied) and whose 7-day revenue
    lift is measured. The confidence is original_confidence (0-1); a success is a 7-day
    revenue lift above 0. category_id compares product_category. With `days`, only outcomes
    created in the last `days` days count; without it, outcomes of any date. The latest 500
    either way. A database error is reported as calibration_method "error" and logged by
    its type only (its text carries the statement and the user's id).
    """
    from services.pricing.outcome_calibration import OutcomeCalibrationService

    since = datetime.now(UTC) - timedelta(days=days) if days is not None else None

    try:
        samples = await OutcomeCalibrationService(db).get_calibration_samples(
            user.id, product_category=category_id, since=since
        )

        if not samples:
            return [
                CalibrationReport(
                    category_id=category_id,
                    sample_count=0,
                    calibration_method="insufficient_data",
                    is_reliable=False,
                )
            ]

        bands: dict[str, dict] = {}
        confidences = []
        outcomes = []

        for conf, lift_7d in samples:
            success = 1 if lift_7d > 0 else 0

            confidences.append(conf)
            outcomes.append(success)

            band_lower = int(conf * 10) / 10
            band_upper = band_lower + 0.1
            band_key = f"{band_lower:.1f}-{band_upper:.1f}"

            if band_key not in bands:
                bands[band_key] = {"predicted_sum": 0, "actual_sum": 0, "count": 0}
            bands[band_key]["predicted_sum"] += conf
            bands[band_key]["actual_sum"] += success
            bands[band_key]["count"] += 1

        n = len(confidences)
        pearson_r = None
        if n >= 10:
            mean_c = sum(confidences) / n
            mean_o = sum(outcomes) / n
            num = sum((c - mean_c) * (o - mean_o) for c, o in zip(confidences, outcomes))
            den_c = sum((c - mean_c) ** 2 for c in confidences) ** 0.5
            den_o = sum((o - mean_o) ** 2 for o in outcomes) ** 0.5
            if den_c > 0 and den_o > 0:
                pearson_r = round(num / (den_c * den_o), 4)

        band_list = []
        overconfidence_sum = 0
        for band_key, data in sorted(bands.items()):
            predicted = data["predicted_sum"] / data["count"]
            actual = data["actual_sum"] / data["count"]
            overconfidence_sum += (predicted - actual) * data["count"]
            band_list.append(
                {
                    "band": band_key,
                    "predicted": round(predicted, 3),
                    "actual": round(actual, 3),
                    "count": data["count"],
                }
            )

        return [
            CalibrationReport(
                category_id=category_id,
                sample_count=n,
                pearson_r=pearson_r,
                calibration_method="isotonic" if n >= 30 else "insufficient_data",
                confidence_bands=band_list,
                is_reliable=n >= 30,
                overconfidence_score=round(overconfidence_sum / n, 4) if n > 0 else None,
            )
        ]

    except Exception as exc:
        logger.warning("Calibration report query failed: %s", type(exc).__name__)
        return [
            CalibrationReport(
                category_id=category_id,
                sample_count=0,
                calibration_method="error",
                is_reliable=False,
            )
        ]


async def _get_latest_calibration(db: AsyncSession, user: Any) -> CalibrationReport | None:
    """Get the most recent global calibration report."""
    reports = await _get_calibration_reports(db, user, category_id=None)
    return reports[0] if reports else None

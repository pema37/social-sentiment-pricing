"""
Outcome records for the weekly learning jobs, read from recommendation_outcomes.

Fixed 2026-12-11: the learning loop's reader (batch_tasks.build_outcome_fetcher_sql) read
pricing_recommendations, pricing_outcomes and pricing_impacts, tables no migration creates,
and the IE beat tasks (workers/tasks/intelligence_tasks.py) read nothing. Every learning job
now reads recommendation_outcomes, the table record_merchant_decision writes and the
7d/14d/30d measurement task fills, through decided_outcomes_query(). The only column it
lacks, the recommended price (an outcome keeps the price set), comes from price_recommendations.

What the learning modules' inputs get from a recommendation_outcomes row:

  action                 merchant_decision: accepted and auto_applied (the price applied as
                         recommended) -> "accepted"; modified; rejected; expired -> "ignored".
                         Pending decisions, and rows still awaiting one, are not read.
  category               product_category (products.category when the decision was recorded),
                         "unknown" when it was empty
  confidence_score       original_confidence (0-1)
  revenue_delta_pct      revenue_lift_7d: the 7-day revenue change on the baseline, in percent
  recommended_change_pct price_change_percent / 100 (a fraction, +0.05 = 5%)
  *_before_7d            the baseline (revenue_before, units_sold_before over
                         measurement_window_hours) scaled to 7 days; None without a baseline
  *_after_7d, margins    revenue_7d_after, units_7d_after, margin_before, margin_7d_after
  component scores       confidence_elasticity, _position, _urgency, _data_quality
  data quality signals   competitor_count, sentiment_score (None: no sentiment data),
                         confidence_data_quality (else data_completeness), and the scrape
                         times in scout_evidence

Not recorded anywhere, so the learning inputs keep their defaults (the gaps):
  * strategy_arm / is_exploration: the columns were dropped by migration eb1b1cb111ad;
  * price_data_completeness / sentiment_data_completeness of the Scout: not stored;
  * the fusion weights in force for a recommendation: not stored (the defaults of
    OutcomeWithComponents are ScoreFusion's current weights).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from models.price_recommendation import PriceRecommendation
from models.recommendation_outcome import MeasurementStatus, MerchantDecision, RecommendationOutcome

from .analyst_feedback import OutcomeWithComponents
from .calibrator import CalibrationRecord
from .drift_detector import DriftRecord
from .feature_engineer import OutcomeRecord
from .scout_feedback import OutcomeWithDataQuality

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import ColumnElement, Select

logger = logging.getLogger(__name__)

# merchant_decision -> the learning modules' action ("accepted", "modified", "rejected", "ignored").
ACTIONS = {
    MerchantDecision.ACCEPTED.value: "accepted",
    MerchantDecision.AUTO_APPLIED.value: "accepted",
    MerchantDecision.MODIFIED.value: "modified",
    MerchantDecision.REJECTED.value: "rejected",
    MerchantDecision.EXPIRED.value: "ignored",
}
ACTED_ON = ("accepted", "modified")

UNKNOWN_CATEGORY = "unknown"

# The learning modules' measurement window.
_WINDOW_HOURS = 7 * 24

# The most outcomes one job reads, the newest. A row takes about 2 KB of the worker's memory, and
# since 2026-12-29 every recommendation that runs out leaves one (BUG-925). A job that uses the
# measured ones only asks for those (measured_only), or the others would take their places.
MAX_OUTCOMES = 50_000

_COLUMNS = (
    RecommendationOutcome.recommendation_id,
    RecommendationOutcome.product_id,
    RecommendationOutcome.product_category,
    RecommendationOutcome.created_at,
    RecommendationOutcome.price_before,
    RecommendationOutcome.price_change_percent,
    RecommendationOutcome.original_confidence,
    RecommendationOutcome.merchant_decision,
    RecommendationOutcome.actual_price_set,
    RecommendationOutcome.revenue_before,
    RecommendationOutcome.units_sold_before,
    RecommendationOutcome.measurement_window_hours,
    RecommendationOutcome.revenue_7d_after,
    RecommendationOutcome.units_7d_after,
    RecommendationOutcome.revenue_lift_7d,
    RecommendationOutcome.margin_before,
    RecommendationOutcome.margin_7d_after,
    RecommendationOutcome.confidence_elasticity,
    RecommendationOutcome.confidence_position,
    RecommendationOutcome.confidence_urgency,
    RecommendationOutcome.confidence_data_quality,
    RecommendationOutcome.sentiment_score,
    RecommendationOutcome.competitor_count,
    RecommendationOutcome.data_completeness,
    PriceRecommendation.recommended_price,
)


# ──────────────────────────────────────────────────────────
# READING
# ──────────────────────────────────────────────────────────


def decided_outcomes_query(
    cutoff: datetime | ColumnElement, *, with_scout_evidence: bool = False, measured_only: bool = False
) -> Select:
    """Every merchant's decided outcomes created at or after `cutoff`, newest first.

    One row per outcome with the columns the converters below read (and scout_evidence when
    asked for), its recommendation's recommended_price joined from price_recommendations.
    measured_only: those whose price was applied and whose 7-day revenue change is measured.
    """
    columns = (*_COLUMNS, RecommendationOutcome.scout_evidence) if with_scout_evidence else _COLUMNS
    query = (
        select(*columns)
        .select_from(RecommendationOutcome)
        .outerjoin(PriceRecommendation, PriceRecommendation.id == RecommendationOutcome.recommendation_id)
        .where(
            RecommendationOutcome.created_at >= cutoff,
            RecommendationOutcome.merchant_decision.in_(tuple(ACTIONS)),
            RecommendationOutcome.measurement_status != MeasurementStatus.AWAITING_DECISION.value,
        )
        .order_by(RecommendationOutcome.created_at.desc())
    )
    if measured_only:
        applied = [decision for decision, action in ACTIONS.items() if action in ACTED_ON]
        query = query.where(
            RecommendationOutcome.merchant_decision.in_(applied), RecommendationOutcome.revenue_lift_7d.is_not(None)
        )
    return query


async def fetch_decided_outcomes(
    db: AsyncSession,
    lookback_days: int,
    *,
    now: datetime | None = None,
    with_scout_evidence: bool = False,
    measured_only: bool = False,
) -> list[Any]:
    """The rows of decided_outcomes_query() for the last `lookback_days` days, at most MAX_OUTCOMES."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=lookback_days)
    query = decided_outcomes_query(cutoff, with_scout_evidence=with_scout_evidence, measured_only=measured_only)
    rows = list((await db.execute(query.limit(MAX_OUTCOMES))).all())
    if len(rows) == MAX_OUTCOMES:
        logger.warning(
            "Learning: read only the newest %d outcomes of the last %d days, back to %s",
            MAX_OUTCOMES,
            lookback_days,
            rows[-1].created_at,
        )
    return rows


# ──────────────────────────────────────────────────────────
# CONVERTING (a row of decided_outcomes_query, or a mapping with the same keys)
# ──────────────────────────────────────────────────────────


def action_of(row: Any) -> str:
    return ACTIONS[_row(row).merchant_decision]


def is_acted_on(row: Any) -> bool:
    """The price was applied: accepted (or auto-applied) or modified."""
    return action_of(row) in ACTED_ON


def to_outcome_record(row: Any) -> OutcomeRecord:
    row = _row(row)
    action = action_of(row)
    acted_on = action in ACTED_ON
    original_price = float(row.price_before)
    change = float(row.price_change_percent) / 100
    if row.recommended_price is not None:
        recommended_price = float(row.recommended_price)
    else:
        recommended_price = round(original_price * (1 + change), 2)
    scale = _WINDOW_HOURS / row.measurement_window_hours if (row.measurement_window_hours or 0) > 0 else None
    price_set = _float(row.actual_price_set)

    return OutcomeRecord(
        recommendation_id=str(row.recommendation_id),
        category=_category(row),
        created_at=_aware(row.created_at),
        recommended_price=recommended_price,
        original_price=original_price,
        recommended_change_pct=change,
        confidence_score=float(row.original_confidence),
        action=action,
        actual_price_set=price_set if acted_on else None,
        merchant_modified_to=price_set if action == "modified" else None,
        revenue_before_7d=float(row.revenue_before) * scale if scale is not None else None,
        revenue_after_7d=_float(row.revenue_7d_after),
        revenue_delta_pct=_float(row.revenue_lift_7d),
        units_before_7d=round(row.units_sold_before * scale) if scale is not None else None,
        units_after_7d=row.units_7d_after,
        margin_before=_float(row.margin_before),
        margin_after=_float(row.margin_7d_after),
        strategy_arm=None,  # no column holds it since migration eb1b1cb111ad
        is_exploration=False,
    )


def to_calibration_record(row: Any) -> CalibrationRecord:
    row = _row(row)
    return CalibrationRecord(
        confidence_score=float(row.original_confidence),
        revenue_delta_pct=_float(row.revenue_lift_7d),
        action=action_of(row),
        category=_category(row),
    )


def to_drift_record(row: Any) -> DriftRecord:
    row = _row(row)
    return DriftRecord(
        recommendation_id=str(row.recommendation_id),
        category=_category(row),
        timestamp=_aware(row.created_at),
        confidence_score=float(row.original_confidence),
        revenue_delta_pct=_float(row.revenue_lift_7d),
        action=action_of(row),
    )


def has_data_quality_signals(row: Any) -> bool:
    """Its competitor count was recorded: without it, any outcome would look like a data gap."""
    return _row(row).competitor_count is not None


def to_data_quality_record(row: Any) -> OutcomeWithDataQuality:
    row = _row(row)
    data_quality = row.confidence_data_quality if row.confidence_data_quality is not None else row.data_completeness
    return OutcomeWithDataQuality(
        recommendation_id=str(row.recommendation_id),
        category=_category(row),
        product_id=str(row.product_id) if row.product_id is not None else None,
        action=action_of(row),
        revenue_delta_pct=_float(row.revenue_lift_7d),
        data_quality_score=float(data_quality) if data_quality is not None else 0.5,
        competitor_count=int(row.competitor_count),
        sentiment_available=row.sentiment_score is not None,
        days_since_last_scrape=days_since_last_scrape(getattr(row, "scout_evidence", None)),
        # price_data_completeness, sentiment_data_completeness: not recorded (defaults)
    )


def has_component_scores(row: Any) -> bool:
    """All four confidence components were recorded."""
    row = _row(row)
    return None not in (
        row.confidence_elasticity,
        row.confidence_position,
        row.confidence_urgency,
        row.confidence_data_quality,
    )


def to_component_record(row: Any) -> OutcomeWithComponents:
    row = _row(row)
    return OutcomeWithComponents(
        recommendation_id=str(row.recommendation_id),
        category=_category(row),
        action=action_of(row),
        revenue_delta_pct=_float(row.revenue_lift_7d),
        confidence_score=float(row.original_confidence),
        elasticity_score=float(row.confidence_elasticity),
        position_score=float(row.confidence_position),
        urgency_score=float(row.confidence_urgency),
        data_quality_score=float(row.confidence_data_quality),
        # the weights: not recorded per recommendation (defaults = ScoreFusion's)
    )


def days_since_last_scrape(scout_evidence: Any) -> float | None:
    """Days between the Scout's run and its newest competitor price (ScoutOutput.to_evidence())."""
    if not isinstance(scout_evidence, Mapping):
        return None
    scouted_at = _parse_time(scout_evidence.get("scouted_at"))
    competitors = scout_evidence.get("competitors")
    if scouted_at is None or not isinstance(competitors, list):
        return None
    scraped = [
        _parse_time(competitor.get("scraped_at")) for competitor in competitors if isinstance(competitor, Mapping)
    ]
    scraped = [moment for moment in scraped if moment is not None]
    if not scraped:
        return None
    return round(max((scouted_at - max(scraped)).total_seconds() / 86400, 0.0), 2)


# ──────────────────────────────────────────────────────────
# HELPERS
# ──────────────────────────────────────────────────────────


def _row(row: Any) -> Any:
    return SimpleNamespace(**row) if isinstance(row, Mapping) else row


def _category(row: Any) -> str:
    return row.product_category or UNKNOWN_CATEGORY


def _float(value: Any) -> float | None:
    return float(value) if value is not None else None


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _aware(value)
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None

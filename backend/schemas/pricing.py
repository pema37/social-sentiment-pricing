# backend/schemas/pricing.py
"""
Pricing Schemas - DTOs for rules, recommendations, and settings.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from core.text_limits import at_most_bytes, no_longer_than
from models.price_recommendation import RecommendationStatus
from models.pricing_rule import RuleAction, RuleType
from models.recommendation_outcome import OutcomeLabel
from schemas.common import at_most
from schemas.product import MAX_PRICE

# ═══════════════════════════════════════════════════════════════
# PRICING RULE SCHEMAS
# ═══════════════════════════════════════════════════════════════


# The largest value an INTEGER column holds; a larger one used to fail at the commit (503).
MAX_INTEGER = 2_147_483_647
# The most decimal places a NUMERIC column holds; a number with more of them failed at the commit (503).
MAX_DECIMAL_PLACES = 16_383
# Far above a store's revenue in a week. The change in percent of 1e30, or from 1e-20, failed (500):
# a revenue is bounded and in whole cents.
MAX_REVENUE = Decimal("999999999999.99")
MAX_COUNT = 1_000_000_000  # mentions, a post's reach or engagement
# A year. The evaluator reads a longer cooldown stored earlier as this one.
MAX_COOLDOWN_HOURS = 8760

_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_HOUR = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"

RuleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Category = Annotated[str, StringConstraints(min_length=1, max_length=100)]

# The products and categories a rule names. The rules are read again for each product that is priced: a rule with 250,000
# categories made that slow (BUG-673). And a page of them has a hundred rules with all they name: with 10,000 products
# and 1,000 categories in each it was an answer of 47 MB and more (BUG-675).
RuleProducts = Annotated[
    list[str],  # UUID strings
    Field(max_length=3_000, fail_fast=True),
    no_longer_than(
        3_000, "A rule can have at most 3,000 products. Choose fewer, or apply it by category or to all products."
    ),
]
RuleCategories = Annotated[
    list[Category],
    Field(max_length=1_000, fail_fast=True),
    at_most_bytes(50_000, "All categories together"),
    no_longer_than(1_000, "A rule can have at most 1,000 categories. Choose fewer, or apply it to all products."),
]


class _RuleValues(BaseModel):
    """
    What a new rule and an edit have in common: the products, the conditions and the price bounds.

    Each value is checked by itself here, so that the answer names the field. What depends on
    several values: services/pricing/rule_checks.py.
    """

    # Which products: one, chosen ones, categories, or all (applies_to_all_products).
    product_id: UUID | None = None
    applies_to_products: RuleProducts | None = None
    applies_to_categories: RuleCategories | None = None

    description: str | None = Field(default=None, max_length=500)

    sentiment_threshold: Decimal | None = Field(default=None, ge=-1, le=1)
    sentiment_direction: Literal["above", "below"] | None = None

    competitor_id: UUID | None = Field(
        default=None, description="The competitor whose price counts; without one, the lowest competitor price"
    )
    competitor_margin_percent: Decimal | None = Field(
        default=None,
        ge=0,
        lt=100,
        description="Percent below the competitor for undercut_competitor, else action_value",
    )
    price_position: Literal["below", "match", "above"] | None = Field(
        default=None,
        description=(
            "Only while the product's price is below, about the same as (within 1 %) or above the competitor's. "
            "Not looked at for match_competitor and undercut_competitor"
        ),
    )

    time_days: str | None = Field(
        default=None, max_length=200, description="Weekdays in UTC, like monday,friday or mon,fri; none means every day"
    )
    time_start: str | None = Field(default=None, pattern=_HOUR, description="HH:MM in UTC, with time_end")
    time_end: str | None = Field(default=None, pattern=_HOUR, description="HH:MM in UTC; may lie after midnight")

    volume_threshold: int | None = Field(
        default=None, ge=1, le=100_000, description="Percent of the usual mentions a day: 200 is twice as many"
    )

    viral_threshold_reach: int | None = Field(default=None, ge=0, le=MAX_INTEGER)
    viral_threshold_engagement: int | None = Field(default=None, ge=0, le=MAX_INTEGER)
    viral_sentiment_min: Decimal | None = Field(default=None, ge=-1, le=1)

    min_price: Decimal | None = Field(default=None, gt=0, le=MAX_PRICE)
    max_price: Decimal | None = Field(default=None, gt=0, le=MAX_PRICE)

    @field_validator("applies_to_products")
    @classmethod
    def _product_ids(cls, value: list[str] | None) -> list[str] | None:
        """Each id once and as the evaluator compares it: str(product.id)."""
        return None if value is None else list(dict.fromkeys(str(UUID(product_id)) for product_id in value))

    @field_validator("time_days")
    @classmethod
    def _weekdays(cls, value: str | None) -> str | None:
        """
        "Mon, friday" as "monday,friday"; None, which means every day, for none and for all seven
        (their names do not fit the column).
        """
        if value is None:
            return None
        chosen = set()
        for part in filter(None, (part.strip().lower() for part in value.split(","))):
            day = next((day for day in _DAYS if part in (day, day[:3])), None)
            if day is None:
                raise ValueError(f"'{part[:20]}' is not a day of the week. Use monday, tuesday, ... or mon, tue, ...")
            chosen.add(day)
        return ",".join(day for day in _DAYS if day in chosen) if 0 < len(chosen) < 7 else None

    @field_validator(
        "sentiment_threshold",
        "competitor_margin_percent",
        "viral_sentiment_min",
        "min_price",
        "max_price",
        "action_value",
        "max_change_percent",
        check_fields=False,  # the last two are fields of the classes below
    )
    @classmethod
    def _fits_its_column(cls, value: Decimal | None) -> Decimal | None:
        """Not by Field(decimal_places=...), which does not count zeros at the end: the column does."""
        if value is not None and -value.as_tuple().exponent > MAX_DECIMAL_PLACES:
            raise ValueError(f"Use at most {MAX_DECIMAL_PLACES} decimal places")
        return value


class PricingRuleCreate(_RuleValues):
    applies_to_all_products: bool = False

    name: RuleName
    rule_type: RuleType
    is_active: bool = True
    priority: int = Field(default=0, ge=0, le=100)

    volume_window_hours: int | None = Field(default=24, ge=1, le=720)

    action: RuleAction
    action_value: Decimal

    max_change_percent: Decimal = Field(default=Decimal("15.0"), gt=0, le=100)
    cooldown_hours: int = Field(default=24, ge=0, le=MAX_COOLDOWN_HOURS)


class PricingRuleUpdate(_RuleValues):
    """The values to change. null empties one; what every rule has cannot be emptied."""

    applies_to_all_products: bool | None = None

    name: RuleName | None = None
    rule_type: RuleType | None = None
    is_active: bool | None = None
    priority: int | None = Field(default=None, ge=0, le=100)

    volume_window_hours: int | None = Field(default=None, ge=1, le=720)

    action: RuleAction | None = None
    action_value: Decimal | None = None

    max_change_percent: Decimal | None = Field(default=None, gt=0, le=100)
    cooldown_hours: int | None = Field(default=None, ge=0, le=MAX_COOLDOWN_HOURS)

    @field_validator(
        "applies_to_all_products",
        "name",
        "rule_type",
        "is_active",
        "priority",
        "action",
        "action_value",
        "max_change_percent",
        "cooldown_hours",
    )
    @classmethod
    def _every_rule_has_one(cls, value):
        """Runs for a value that was sent, not for the default: None is a null in the request."""
        if value is None:
            raise ValueError("This value cannot be empty")
        return value


class PricingRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID
    product_id: UUID | None  # Now optional

    # NEW: Scoping fields
    applies_to_all_products: bool = False
    applies_to_products: list[str] | None = None
    applies_to_categories: list[str] | None = None

    name: str
    description: str | None
    rule_type: RuleType
    is_active: bool
    priority: int

    sentiment_threshold: Decimal | None
    sentiment_direction: str | None

    competitor_id: UUID | None
    competitor_margin_percent: Decimal | None
    price_position: str | None

    time_days: str | None
    time_start: str | None
    time_end: str | None

    volume_threshold: int | None
    volume_window_hours: int | None

    viral_threshold_reach: int | None
    viral_threshold_engagement: int | None
    viral_sentiment_min: Decimal | None

    action: RuleAction
    action_value: Decimal

    min_price: Decimal | None
    max_price: Decimal | None
    max_change_percent: Decimal
    cooldown_hours: int
    last_triggered_at: datetime | None

    created_at: datetime
    updated_at: datetime | None


# ═══════════════════════════════════════════════════════════════
# PRICE RECOMMENDATION SCHEMAS
# ═══════════════════════════════════════════════════════════════


class PriceRecommendationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID
    product_id: UUID
    triggered_rule_id: UUID | None

    # Add defaults for safety
    current_price: Decimal = Decimal("0")
    recommended_price: Decimal = Decimal("0")
    change_percent: Decimal = Decimal("0")
    confidence_score: Decimal = Decimal("0")

    reasoning: str = ""
    factors: dict = Field(default_factory=dict)

    status: RecommendationStatus
    requires_approval: bool
    valid_until: datetime

    reviewed_by: UUID | None
    reviewed_at: datetime | None
    rejection_reason: str | None

    applied_at: datetime | None
    applied_to_platform: str | None

    created_at: datetime


class RecommendationApprove(BaseModel):
    """Approve a pending recommendation."""

    pass


class RecommendationReject(BaseModel):
    """Reject a pending recommendation."""

    reason: str | None = Field(default=None, max_length=500)


class RecommendationListParams(BaseModel):
    """Query params for listing recommendations."""

    status: RecommendationStatus | None = None
    product_id: UUID | None = None
    limit: int = Field(default=20, le=100)
    offset: int = 0


# ═══════════════════════════════════════════════════════════════
# PRICING SETTINGS SCHEMAS
# ═══════════════════════════════════════════════════════════════


class PricingSettingsUpdate(BaseModel):
    """The settings to change. null empties one of the optional settings; for another the route answers 422."""

    auto_approve_enabled: bool | None = None
    auto_approve_max_increase: Decimal | None = Field(default=None, ge=0, le=100)
    auto_approve_max_decrease: Decimal | None = Field(default=None, ge=0, le=100)
    auto_approve_min_confidence: Decimal | None = Field(default=None, ge=0, le=1)
    min_margin_percent: Decimal | None = Field(default=None, ge=0, le=100)

    max_auto_changes_per_day: int | None = Field(default=None, ge=0, le=100_000)
    global_cooldown_hours: int | None = Field(default=None, ge=0, le=MAX_COOLDOWN_HOURS, description="0 turns it off")

    blackout_hours_start: int | None = Field(default=None, ge=0, le=23)
    blackout_hours_end: int | None = Field(default=None, ge=0, le=23)

    require_approval_above_price: Decimal | None = Field(default=None, ge=0, le=MAX_PRICE)
    recommendation_valid_hours: int | None = Field(default=None, ge=1, le=8760)

    notify_on_auto_apply: bool | None = None
    notify_on_pending: bool | None = None
    # As long as the columns are: PostgreSQL refuses a longer text at the commit (503).
    notification_email: str | None = Field(default=None, max_length=255)
    notification_slack_webhook: str | None = Field(default=None, max_length=500)


class PricingSettingsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID

    auto_approve_enabled: bool
    auto_approve_max_increase: Decimal
    auto_approve_max_decrease: Decimal
    auto_approve_min_confidence: Decimal
    min_margin_percent: Decimal

    max_auto_changes_per_day: int
    global_cooldown_hours: int

    blackout_hours_start: int | None
    blackout_hours_end: int | None

    require_approval_above_price: Decimal | None
    recommendation_valid_hours: int

    notify_on_auto_apply: bool
    notify_on_pending: bool
    notification_email: str | None
    notification_slack_webhook: str | None

    created_at: datetime
    updated_at: datetime | None


# ═══════════════════════════════════════════════════════════════
# RULE TEST SCHEMAS
# ═══════════════════════════════════════════════════════════════


class MockSignals(BaseModel):
    """Optional mock signals for rule testing, in the bounds of real ones (absurd ones answered 500)."""

    sentiment_score: Decimal | None = Field(default=None, ge=-1, le=1)
    sentiment_change_24h: Decimal | None = Field(default=None, ge=-2, le=2)
    mention_count_24h: int | None = Field(default=None, ge=0, le=MAX_COUNT)
    mention_baseline: int | None = Field(default=None, ge=0, le=MAX_COUNT)
    viral_detected: bool | None = None
    viral_reach: int | None = Field(default=None, ge=0, le=MAX_COUNT)
    viral_engagement: int | None = Field(default=None, ge=0, le=MAX_COUNT)
    viral_sentiment: Decimal | None = Field(default=None, ge=-1, le=1)
    competitor_prices: Annotated[dict[str, Annotated[Decimal, Field(ge=0, le=MAX_PRICE)]], at_most(1000)] | None = None


class RuleTestRequest(BaseModel):
    """Request body for testing a rule."""

    mock_signals: MockSignals | None = None


class RuleTestResponse(BaseModel):
    """Response from testing a rule."""

    rule_id: UUID
    rule_name: str
    would_trigger: bool
    match_details: dict | None = None
    signals_used: dict
    calculated_price: Decimal | None = None
    change_percent: Decimal | None = None
    reason: str | None = None


# ═══════════════════════════════════════════════════════════════
# PRICING SIMULATION SCHEMAS
# ═══════════════════════════════════════════════════════════════


class SimulationRequest(BaseModel):
    """Request body for price simulation."""

    product_id: UUID
    mock_signals: MockSignals | None = None


class SimulationResponse(BaseModel):
    """Response from pricing simulation."""

    product_id: UUID
    product_name: str
    current_price: Decimal
    rules_evaluated: int
    rules_triggered: int
    triggered_rules: list[RuleTestResponse]
    best_recommendation: dict | None = None


# ═══════════════════════════════════════════════════════════════
# OUTCOME TRACKING SCHEMAS
# ═══════════════════════════════════════════════════════════════


class OutcomeRecordRequest(BaseModel):
    """Request to record outcome metrics."""

    sales_count_before: int = Field(ge=0, le=MAX_INTEGER)
    units_sold_before: int = Field(ge=0, le=MAX_INTEGER)
    revenue_before: Decimal = Field(ge=0, le=MAX_REVENUE, decimal_places=2)
    sales_count_after: int = Field(ge=0, le=MAX_INTEGER)
    units_sold_after: int = Field(ge=0, le=MAX_INTEGER)
    revenue_after: Decimal = Field(ge=0, le=MAX_REVENUE, decimal_places=2)
    measurement_window_hours: int = Field(default=48, ge=1, le=168)


class OutcomeResponse(BaseModel):
    """
    Response for a recorded outcome: every column of models/recommendation_outcome.py but
    price_applied_in, which only its measurement reads.

    FIXED (2026-12-11, BUG-478 backend half): the frontend's RecommendationOutcome type
    (frontend/types/outcome.ts) reads the measurement windows, the confidence decomposition,
    the analyst snapshot, the merchant decision, the margins, the agents' evidence and the
    measurement status, which this response did not send. The fields added have the model's
    defaults, so a response built from the earlier fields only stays valid. The text fields
    are plain strings, as the model stores them.
    """

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID
    recommendation_id: UUID
    product_id: UUID
    rule_id: UUID | None
    rule_type: str | None
    recommendation_source: str = "rule_based"

    price_before: Decimal
    price_after: Decimal
    price_change_percent: Decimal

    sales_count_before: int
    units_sold_before: int
    revenue_before: Decimal
    avg_daily_sales_before: Decimal = Decimal("0")

    sales_count_after: int
    units_sold_after: int
    revenue_after: Decimal
    avg_daily_sales_after: Decimal = Decimal("0")

    revenue_change: Decimal
    revenue_change_percent: Decimal | None
    units_change: int
    units_change_percent: Decimal | None

    outcome_score: Decimal
    outcome_label: OutcomeLabel
    original_confidence: Decimal

    # Confidence decomposition
    confidence_elasticity: float | None = None
    confidence_position: float | None = None
    confidence_urgency: float | None = None
    confidence_data_quality: float | None = None

    # Analyst scoring snapshot
    elasticity_estimate: float | None = None
    urgency_score: float | None = None
    sentiment_score: float | None = None
    competitive_position_index: float | None = None
    competitor_count: int | None = None
    data_completeness: float | None = None

    # Merchant decision
    merchant_decision: str = "accepted"
    actual_price_set: Decimal | None = None
    merchant_modification_percent: float | None = None
    decided_at: datetime | None = None

    # Measurement windows
    revenue_7d_after: Decimal | None = None
    revenue_14d_after: Decimal | None = None
    revenue_30d_after: Decimal | None = None
    units_7d_after: int | None = None
    units_14d_after: int | None = None
    units_30d_after: int | None = None
    revenue_lift_7d: float | None = None
    revenue_lift_14d: float | None = None
    revenue_lift_30d: float | None = None

    # Margins
    margin_before: Decimal | None = None
    margin_7d_after: Decimal | None = None
    margin_30d_after: Decimal | None = None
    margin_delta: float | None = None

    # The agents' evidence (JSONB)
    scout_evidence: dict | None = None
    analyst_evidence: dict | None = None
    strategist_evidence: dict | None = None

    product_category: str | None = None
    store_platform: str | None = None
    measurement_status: str = "awaiting_decision"

    price_applied_at: datetime
    measurement_window_hours: int
    measured_at: datetime
    created_at: datetime


class RulePerformanceResponse(BaseModel):
    """Performance stats for a single rule."""

    rule_id: UUID
    rule_name: str
    rule_type: str

    total_outcomes: int
    positive_outcomes: int
    negative_outcomes: int
    neutral_outcomes: int

    success_rate: Decimal
    avg_outcome_score: Decimal
    avg_revenue_change_percent: Decimal | None

    total_revenue_impact: Decimal | None  # None while none is measured
    avg_confidence: Decimal
    confidence_accuracy_correlation: Decimal | None


class AccuracyStatsResponse(BaseModel):
    """Overall accuracy statistics."""

    period_days: int
    total_outcomes: int

    positive_count: int
    negative_count: int
    neutral_count: int
    inconclusive_count: int

    overall_success_rate: Decimal
    avg_outcome_score: Decimal

    total_revenue_impact: Decimal | None  # the 7 days after each change less those before; None while none is measured
    avg_revenue_change_percent: Decimal | None

    by_rule_type: dict
    top_performing_rules: list[dict]
    worst_performing_rules: list[dict]

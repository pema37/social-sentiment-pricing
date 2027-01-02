# backend/services/pricing/rule_evaluator.py
"""
Rule Evaluator - Evaluates pricing rules against market signals.

Updated to support rule scoping:
- applies_to_all_products: Rule applies to all user's products
- applies_to_products: Rule applies to specific product IDs
- applies_to_categories: Rule applies to products in specific categories
- product_id: Legacy single-product targeting (still supported)

PATCHED 2026-01-07: Fixed duplicate competitor UUID issue
- Added name-based competitor matching when UUID doesn't match directly
- Handles cases where multiple competitor entries exist with same name (e.g., "Amazon")

FIXED (2026-12-24): the cooldown counts per rule and product (a rule for several products recommended
a price for one of them per cooldown); the price position is a condition (it was stored and never
looked at), but not of a rule saved before (in_force); hours may pass midnight; of two rules with the
same priority the newer one counts.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import func, select

from models.competitor import Competitor
from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.product import Product

logger = logging.getLogger(__name__)

# The longest cooldown the API takes (schemas/pricing.py). One stored before that bound can be so
# long that its end is past the last date Python knows.
_LONGEST_COOLDOWN = timedelta(hours=8760)

# Up to this far from the competitor's price, in percent of it, the product's price is about the same.
_SAME_PRICE_PERCENT = Decimal("1")

# How far an undercut goes below the competitor when the rule names no percentage.
DEFAULT_UNDERCUT_PERCENT = Decimal("5.00")

# In the rules saved from this day on the price position and an undercut's action_value count (in_force).
# Where the old form still saved rules after it, this has to be the time of the deploy instead.
_VALUES_COUNT_FROM = datetime(2026, 12, 24, tzinfo=UTC)


def _as_utc(moment: datetime) -> datetime:
    """Stored times are UTC; SQLite gives them back without a zone."""
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def in_force(rule: PricingRule) -> dict:
    """
    The price position and the action_value the rule goes by: the stored ones, except in a rule last
    saved before 2026-12-24, which goes on as it did: without a position, and with 5 % for an undercut
    (competitor_margin_percent still wins).

    The engine never looked at the position or at an undercut's value until then, and the form did not
    say so: it sent a position with every competitor rule ("below" unless the merchant chose another),
    and asked for an "Action Value (e.g., 29.99)" for an undercut. Read as they are now, they would stop rules, or cut a
    price by 29.99 %, without anybody having chosen it. An edit stores what is in force first
    (update_rule in routes/pricing/rules.py), so what the merchant leaves as it is stays, and what
    they choose counts.
    """
    values = {"price_position": rule.price_position, "action_value": rule.action_value}
    saved = rule.updated_at or rule.created_at
    if saved and _as_utc(saved) < _VALUES_COUNT_FROM:
        values["price_position"] = None
        if rule.action == RuleAction.UNDERCUT_COMPETITOR:
            values["action_value"] = DEFAULT_UNDERCUT_PERCENT
    return values


def undercut_percent(rule: PricingRule) -> Decimal:
    """How far an undercut goes: competitor_margin_percent, else the action's value (the form's), else 5 %."""
    return rule.competitor_margin_percent or in_force(rule)["action_value"] or DEFAULT_UNDERCUT_PERCENT


def _cooldown(rule: PricingRule) -> timedelta:
    return min(timedelta(hours=rule.cooldown_hours or 0), _LONGEST_COOLDOWN)


@dataclass
class MarketSignals:
    """All market signals used for rule evaluation."""

    # Sentiment signals
    sentiment_score: Decimal | None = None
    sentiment_change_24h: Decimal | None = None

    # Volume signals
    mention_count_24h: int = 0
    mention_baseline: int = 0  # Average daily mentions over past 7 days

    # Viral signals
    viral_detected: bool = False
    viral_reach: int = 0
    viral_engagement: int = 0
    viral_sentiment: Decimal | None = None

    # Competitor signals
    competitor_prices: dict[UUID, Decimal] = field(default_factory=dict)

    # Trend signals
    trend_direction: str | None = None  # "up", "down", "stable"
    trend_strength: Decimal = Decimal("0")  # 0-1 scale
    trend_velocity: Decimal = Decimal("0")  # Rate of change
    mention_growth_rate: Decimal = Decimal("0")  # % change in mentions
    sentiment_momentum: Decimal = Decimal("0")  # Sentiment trend direction
    is_trending: bool = False  # Is this product currently trending?

    # Cross-platform price signals (platform_name -> price)
    platform_prices: dict[str, Decimal] = field(default_factory=dict)

    # Of the product's price and of competitor_prices, ISO 4217; None while no store has said it
    currency: str | None = None


class RuleEvaluator:
    """Evaluates pricing rules against market signals."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_active_rules(
        self, product_id: UUID, user_id: UUID, product_category: str | None = None
    ) -> list[PricingRule]:
        """
        Get all active rules that apply to a product, ordered by priority; with the same priority
        (the form gives every rule 10) the newer one comes first, as in the merchant's list.

        A rule applies to a product if ANY of these conditions are true:
        1. applies_to_all_products is True
        2. product_id matches the rule's product_id (legacy)
        3. product_id is in applies_to_products list
        4. product_category is in applies_to_categories list
        """

        # Build query for rules that could apply to this product. The order is complete: without it
        # which of two equal rules set a price was chance, and changed with every recommendation.
        stmt = (
            select(PricingRule)
            .where(PricingRule.user_id == user_id, PricingRule.is_active)
            .order_by(PricingRule.priority.desc(), PricingRule.created_at.desc(), PricingRule.id)
        )

        result = await self.db.execute(stmt)
        all_rules = list(result.scalars().all())

        # Filter rules that apply to this product
        applicable_rules = []
        product_id_str = str(product_id)

        for rule in all_rules:
            # Check if rule applies to this product
            if self._rule_applies_to_product(rule, product_id, product_id_str, product_category):
                applicable_rules.append(rule)

        return applicable_rules

    def _rule_applies_to_product(
        self, rule: PricingRule, product_id: UUID, product_id_str: str, product_category: str | None
    ) -> bool:
        """Check if a rule applies to a specific product."""

        # 1. Check applies_to_all_products flag
        if rule.applies_to_all_products:
            return True

        # 2. Check legacy single product_id
        if rule.product_id and rule.product_id == product_id:
            return True

        # 3. Check applies_to_products list
        if rule.applies_to_products and product_id_str in rule.applies_to_products:
            return True

        # 4. Check applies_to_categories list
        return bool(rule.applies_to_categories and product_category and product_category in rule.applies_to_categories)

    async def find_matching_rule(
        self, product: Product, user_id: UUID, signals: MarketSignals
    ) -> tuple[PricingRule | None, dict | None]:
        """
        Find the highest priority rule that matches current signals and gives a price. One whose action
        gives none is passed over: it held back the rules below it and the competitor fallback.
        """
        from .recommendation_helpers import gives_no_price  # it imports this module

        # Get rules with category context
        rules = await self.get_active_rules(product.id, user_id, product.category)
        waiting = await self.cooldown_ends(rules, product.id)

        for rule in rules:
            if rule.id in waiting:
                continue

            # PATCHED: Now async to support name-based competitor matching
            match_details = await self._evaluate_rule(rule, product, signals)
            if match_details and not gives_no_price(product, rule, signals, match_details):
                # Check cross-platform price consistency
                mismatch = self._check_cross_platform_consistency(signals)
                if mismatch:
                    match_details["cross_platform_mismatch"] = mismatch
                return rule, match_details

        return None, None

    async def cooldown_ends(self, rules: list[PricingRule], product_id: UUID) -> dict[UUID, datetime]:
        """
        Until when each of the rules waits before it recommends another price for the product. A rule
        that need not wait is left out.

        The cooldown runs from the rule's latest recommendation for this product, whatever became of
        it. The rule's last_triggered_at is the latest for any product: when that is over, so is the
        product's, and nothing is read.
        """
        now = datetime.now(UTC)
        cooldowns = {
            rule.id: _cooldown(rule)
            for rule in rules
            if rule.last_triggered_at and _as_utc(rule.last_triggered_at) + _cooldown(rule) > now
        }
        if not cooldowns:
            return {}
        result = await self.db.execute(
            select(PriceRecommendation.triggered_rule_id, func.max(PriceRecommendation.created_at))
            .where(PriceRecommendation.product_id == product_id)
            .where(PriceRecommendation.triggered_rule_id.in_(list(cooldowns)))
            .group_by(PriceRecommendation.triggered_rule_id)
        )
        ends = {rule_id: _as_utc(latest) + cooldowns[rule_id] for rule_id, latest in result.all()}
        return {rule_id: end for rule_id, end in ends.items() if end > now}

    def _check_cross_platform_consistency(self, signals: MarketSignals) -> dict | None:
        """
        Check if product prices are consistent across connected platforms.

        Returns mismatch details if prices differ by more than 1%, None otherwise.
        """
        if len(signals.platform_prices) < 2:
            return None

        prices = list(signals.platform_prices.items())
        max_price = max(p for _, p in prices)
        min_price = min(p for _, p in prices)

        if min_price <= 0:
            return None

        diff_pct = float((max_price - min_price) / min_price * 100)

        if diff_pct > 1.0:
            return {
                "platforms": {name: float(price) for name, price in prices},
                "max_price": float(max_price),
                "min_price": float(min_price),
                "diff_percent": round(diff_pct, 2),
                "warning": "Product has inconsistent prices across platforms",
            }

        return None

    async def _evaluate_rule(self, rule: PricingRule, product: Product, signals: MarketSignals) -> dict | None:
        """Evaluate a single rule. Returns match details if triggered, None otherwise."""

        if rule.rule_type == RuleType.SENTIMENT_THRESHOLD:
            return self._eval_sentiment_threshold(rule, signals)

        elif rule.rule_type == RuleType.COMPETITOR_RELATIVE:
            # PATCHED: Now async to support name-based matching
            details = await self._eval_competitor_relative(rule, signals)
            return details if details and self._in_price_position(rule, product, details) else None

        elif rule.rule_type == RuleType.TIME_BASED:
            return self._eval_time_based(rule)

        elif rule.rule_type == RuleType.VOLUME_SURGE:
            return self._eval_volume_surge(rule, signals)

        elif rule.rule_type == RuleType.VIRAL_DETECTION:
            return self._eval_viral_detection(rule, signals)

        return None

    def _eval_sentiment_threshold(self, rule: PricingRule, signals: MarketSignals) -> dict | None:
        """Evaluate sentiment threshold rule."""

        if signals.sentiment_score is None:
            return None

        threshold = rule.sentiment_threshold
        if threshold is None:
            return None  # Cannot evaluate without a threshold

        direction = rule.sentiment_direction or "above"

        triggered = False
        if (direction == "above" and signals.sentiment_score >= threshold) or (
            direction == "below" and signals.sentiment_score <= threshold
        ):
            triggered = True

        if triggered:
            return {
                "rule_type": "sentiment_threshold",
                "sentiment_score": float(signals.sentiment_score),
                "threshold": float(threshold),
                "direction": direction,
            }

        return None

    async def _eval_competitor_relative(self, rule: PricingRule, signals: MarketSignals) -> dict | None:
        """
        Evaluate competitor-relative pricing rule.

        PATCHED: Now matches by competitor NAME when UUID doesn't match directly.
        This handles cases where duplicate competitor entries exist (e.g., multiple "Amazon" UUIDs).
        """
        # A price of 0 is no price, nor is a made-up one that is 0 as a float (the match details hold floats)
        prices = {
            competitor_id: price for competitor_id, price in signals.competitor_prices.items() if float(price) > 0
        }
        position = in_force(rule)["price_position"]
        # Only an undercut has a percentage: the one its price is calculated with.
        is_undercut = rule.action == RuleAction.UNDERCUT_COMPETITOR
        margin = {"margin_percent": float(undercut_percent(rule))} if is_undercut else {}

        # If a specific competitor is set on the rule
        if rule.competitor_id:
            # First try direct UUID match (fast path)
            if rule.competitor_id in prices:
                competitor_price = prices[rule.competitor_id]
                logger.debug(f"Competitor rule matched by UUID: {rule.competitor_id}")
                return {
                    "rule_type": "competitor_relative",
                    "competitor_id": str(rule.competitor_id),
                    "competitor_price": float(competitor_price),
                    **margin,
                    "price_position": position,
                }

            # UUID didn't match - try matching by competitor NAME
            # This handles duplicate competitor entries (e.g., multiple "Amazon" UUIDs)
            logger.debug(
                f"Competitor UUID {rule.competitor_id} not in signals, "
                f"attempting name-based match. Available: {list(signals.competitor_prices.keys())}"
            )
            matched = await self._match_competitor_by_name(rule.competitor_id, prices)
            if matched:
                logger.info(
                    f"Competitor rule matched by NAME: rule uses {rule.competitor_id}, "
                    f"matched to {matched['competitor_id']} ({matched['name']})"
                )
                return {
                    "rule_type": "competitor_relative",
                    "competitor_id": str(matched["competitor_id"]),
                    "competitor_price": float(matched["price"]),
                    **margin,
                    "price_position": position,
                    "matched_by": "name",  # Flag for debugging
                    "original_competitor_id": str(rule.competitor_id),  # For audit trail
                }

        # If no specific competitor, check if ANY competitor price is available
        if not rule.competitor_id and prices:
            # Use the lowest competitor price
            min_price = min(prices.values())
            min_competitor_id = next(k for k, v in prices.items() if v == min_price)
            logger.debug(f"Competitor rule using lowest price from {min_competitor_id}: ${min_price}")
            return {
                "rule_type": "competitor_relative",
                "competitor_id": str(min_competitor_id),
                "competitor_price": float(min_price),
                **margin,
                "price_position": position,
            }

        logger.debug(
            f"Competitor rule not matched: competitor_id={rule.competitor_id}, available={list(signals.competitor_prices.keys())}"
        )
        return None

    @staticmethod
    def _in_price_position(rule: PricingRule, product: Product, details: dict) -> bool:
        """
        Whether the product's price lies where the rule asks: below, about the same as ("match",
        within 1 %) or above the competitor's price that matched. Without a position: always.

        details: what _eval_competitor_relative found. Not asked of a rule that matches or undercuts
        the competitor: its action names the price.
        """
        position = details["price_position"]
        if not position or rule.action in (RuleAction.MATCH_COMPETITOR, RuleAction.UNDERCUT_COMPETITOR):
            return True
        competitor_price = Decimal(str(details["competitor_price"]))
        difference = (product.current_price - competitor_price) / competitor_price * 100
        if abs(difference) <= _SAME_PRICE_PERCENT:
            return position == "match"
        return position == ("below" if difference < 0 else "above")

    async def _match_competitor_by_name(
        self, rule_competitor_id: UUID, available_competitor_prices: dict[UUID, Decimal]
    ) -> dict | None:
        """
        Find a matching competitor by name when UUIDs don't match directly.

        This handles the case where:
        - Rule targets competitor_id A (name="Amazon")
        - Product's competitor data uses competitor_id B (name="Amazon")
        - UUIDs differ but they're the same logical competitor

        Returns:
            {"competitor_id": UUID, "price": Decimal, "name": str} or None
        """
        if not available_competitor_prices:
            return None

        # Get the name of the rule's target competitor
        stmt = select(Competitor.name).where(Competitor.id == rule_competitor_id)
        result = await self.db.execute(stmt)
        target_name = result.scalar()

        if not target_name:
            logger.warning(f"Competitor {rule_competitor_id} not found in database")
            return None

        # Normalize for comparison (lowercase, strip whitespace)
        target_name_normalized = target_name.lower().strip()
        logger.debug(f"Looking for competitor name match: '{target_name}'")

        # Get names for all available competitor prices
        available_ids = list(available_competitor_prices.keys())
        stmt = select(Competitor.id, Competitor.name).where(Competitor.id.in_(available_ids))
        result = await self.db.execute(stmt)
        available_competitors = result.all()

        # Find matching competitor by name: of several the lowest price (of equal ones the smaller id)
        found = min(
            (
                (available_competitor_prices[comp_id], comp_id, comp_name)
                for comp_id, comp_name in available_competitors
                if comp_name and comp_name.lower().strip() == target_name_normalized
            ),
            default=None,
        )
        if found:
            price, comp_id, comp_name = found
            logger.debug(f"Found name match: {comp_id} ('{comp_name}')")
            return {"competitor_id": comp_id, "price": price, "name": comp_name}

        logger.debug(f"No name match found for '{target_name}' among {[c[1] for c in available_competitors]}")
        return None

    def _eval_time_based(self, rule: PricingRule) -> dict | None:
        """Evaluate time-based rule."""

        now = datetime.now(UTC)
        day = now

        # Check time range
        if rule.time_start and rule.time_end:
            current_time = now.strftime("%H:%M")
            if rule.time_start <= rule.time_end:
                within = rule.time_start <= current_time <= rule.time_end
            elif current_time <= rule.time_end:  # over midnight, like 22:00 to 06:00: the day before's night
                within, day = True, now - timedelta(days=1)
            else:
                within = current_time >= rule.time_start
            if not within:
                return None

        # Check day of week
        if rule.time_days:
            # The first three letters: a rule stored before 2026-12-24 can say "Mon"
            days = [d.strip().lower()[:3] for d in rule.time_days.split(",")]
            if day.strftime("%A").lower()[:3] not in days:
                return None

        return {
            "rule_type": "time_based",
            "current_time": now.isoformat(),
            "time_days": rule.time_days,
            "time_start": rule.time_start,
            "time_end": rule.time_end,
        }

    def _eval_volume_surge(self, rule: PricingRule, signals: MarketSignals) -> dict | None:
        """Evaluate volume surge rule."""

        if signals.mention_baseline == 0:
            return None

        surge_ratio = signals.mention_count_24h / signals.mention_baseline
        threshold_ratio = (rule.volume_threshold or 200) / 100

        if surge_ratio >= threshold_ratio:
            return {
                "rule_type": "volume_surge",
                "mention_count_24h": signals.mention_count_24h,
                "baseline": signals.mention_baseline,
                "surge_ratio": float(surge_ratio),
                "threshold_ratio": float(threshold_ratio),
            }

        return None

    def _eval_viral_detection(self, rule: PricingRule, signals: MarketSignals) -> dict | None:
        """
        Evaluate viral detection rule: by the rule's own numbers, else by what counts as viral for every product.

        Reddit does not tell how many people a post reaches, so a rule that asks for a reach never acts. The form
        asked for nothing else until 2026-12-31 (BUG-735); now it asks for votes and comments, and the API
        refuses a reach (rule_checks.py).
        """
        reach, engagement = rule.viral_threshold_reach or 0, rule.viral_threshold_engagement or 0
        if reach or engagement:
            viral = signals.viral_reach >= reach and signals.viral_engagement >= engagement
        else:
            viral = signals.viral_detected
        if not viral:
            return None

        # A rule that asks for a mood waits until one of the posts is scored.
        mood, wanted = signals.viral_sentiment, rule.viral_sentiment_min
        if wanted is not None and (mood is None or mood < wanted):
            return None

        return {
            "rule_type": "viral_detection",
            "viral_reach": signals.viral_reach or None,  # None: nobody tells it
            "viral_engagement": signals.viral_engagement,
            "viral_sentiment": None if mood is None else float(mood),
        }

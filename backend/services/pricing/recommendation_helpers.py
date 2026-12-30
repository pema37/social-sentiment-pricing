# backend/services/pricing/recommendation_helpers.py
"""
Recommendation Helpers - Price calculation, boundaries, and reasoning generation.

Pure functions for price calculation logic, separated from orchestration.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from models.pricing_rule import PricingRule, RuleAction
from models.product import Product

from .rule_evaluator import MarketSignals, undercut_percent

_CENT = Decimal("0.01")


def _whole_cents(bound, rounding: str) -> Decimal:
    """A price bound to the cent, rounded the way given (ROUND_CEILING for a minimum, ROUND_FLOOR
    for a maximum, so the cent stays inside the bound)."""
    value = bound if isinstance(bound, Decimal) else Decimal(str(bound))
    return value.quantize(_CENT, rounding=rounding)


def is_new_price(price: Decimal, product: Product) -> bool:
    """Whether a price inside the bounds is one to recommend: above 0, and not the product's own."""
    return price > 0 and price != product.current_price


def gives_no_price(product: Product, rule: PricingRule, signals: MarketSignals, match_details: dict) -> bool:
    """
    Whether the action of a rule that matches gives no price at all: a stored "set to 0", "100 % less"
    or undercut of 100 %, the price of a competitor without one, less than half a cent, or more than can
    be counted in cents. A generation passes such a rule over. The product's own price is a price: that
    rule is at its goal.
    """
    if not product.current_price:
        return False  # the product has no price to change, whatever the rule
    try:
        price = PriceCalculator.calculate_new_price(product, rule, signals, match_details)
        return price is None or BoundaryEnforcer.apply_boundaries(price, product, rule) <= 0
    except ArithmeticError:  # Decimal refuses a stored 1e30: the API took any number until 2026-12-24
        return True


class PriceCalculator:
    """Handles price calculations based on rules."""

    @staticmethod
    def calculate_new_price(
        product: Product, rule: PricingRule, signals: MarketSignals, match_details: dict | None = None
    ) -> Decimal | None:
        """
        Calculate new price based on rule action.

        match_details: what RuleEvaluator found for the rule. It names the competitor whose price
        matched, which can be another entry than the rule's own ("Any" competitor, or the same name).
        """
        current = product.current_price

        # A stored rule can ask for a price of 0 or less (the form of before 2026-12-24 stored "$29.99"
        # as 0). It gives no price: brought to the bounds, it would cut the price at every cooldown.
        action_handlers = {
            RuleAction.INCREASE_PERCENT: lambda: current * (1 + rule.action_value / 100),
            RuleAction.DECREASE_PERCENT: lambda: (
                current * (1 - rule.action_value / 100) if rule.action_value < 100 else None
            ),
            RuleAction.SET_ABSOLUTE: lambda: rule.action_value if rule.action_value > 0 else None,
            RuleAction.MATCH_COMPETITOR: lambda: PriceCalculator._match_competitor(rule, signals, match_details),
            RuleAction.UNDERCUT_COMPETITOR: lambda: PriceCalculator._undercut_competitor(rule, signals, match_details),
        }

        handler = action_handlers.get(rule.action)
        if handler:
            return handler()
        return None

    @staticmethod
    def _competitor_price(
        rule: PricingRule, signals: MarketSignals, match_details: dict | None = None
    ) -> Decimal | None:
        """
        The competitor's price the rule goes by: of the competitor that matched, else of the rule's
        own. A rule without a competitor goes by the lowest price. None without such a price.
        """
        prices = {str(competitor_id): price for competitor_id, price in signals.competitor_prices.items() if price > 0}
        for competitor_id in ((match_details or {}).get("competitor_id"), rule.competitor_id):
            if competitor_id and str(competitor_id) in prices:
                return prices[str(competitor_id)]
        return None if rule.competitor_id else min(prices.values(), default=None)

    @staticmethod
    def _match_competitor(
        rule: PricingRule, signals: MarketSignals, match_details: dict | None = None
    ) -> Decimal | None:
        """Match competitor price exactly."""
        return PriceCalculator._competitor_price(rule, signals, match_details)

    @staticmethod
    def _undercut_competitor(
        rule: PricingRule, signals: MarketSignals, match_details: dict | None = None
    ) -> Decimal | None:
        """Price below the competitor's by undercut_percent; None at 100 % and more, which leave nothing of it."""
        competitor_price = PriceCalculator._competitor_price(rule, signals, match_details)
        percent = undercut_percent(rule)
        if competitor_price is None or percent >= 100:
            return None
        return competitor_price * (1 - percent / 100)


class BoundaryEnforcer:
    """Enforces price boundaries and constraints."""

    @staticmethod
    def apply_boundaries(price: Decimal, product: Product, rule: PricingRule) -> Decimal:
        """
        Apply the max change limit, then the min/max boundaries.

        FIXED (2026-12-11, pricing-r3-6): the cap was applied after the min/max clamp and could
        move the price back out of the bounds (30.00 with a new minimum of 40.00 and a 10 % cap
        gave 33.00, which every apply refuses). The bounds come last now, so they win over the
        cap: never below min_price or above max_price (CLAUDE.md).

        FIXED (2026-12-11): the price was rounded to the cent after the clamp, which could take
        it past a bound with a fraction of a cent (a rule's min_price/max_price column is a plain
        NUMERIC: a maximum of 40.005 gave 40.01). The price is rounded first and then held
        between the minimum rounded up to the cent and the maximum rounded down: a whole cent
        inside the bounds as stored, which ApprovalService._check_bounds compares with. For
        bounds in whole cents (a product's are NUMERIC(10, 2)) the result is the same as before.
        """
        # Rule boundaries override product boundaries
        min_price = rule.min_price or product.min_price
        max_price = rule.max_price or product.max_price

        # Apply max change percent
        price = BoundaryEnforcer._apply_max_change(price, product, rule)

        # Round to 2 decimal places
        price = price.quantize(_CENT, rounding=ROUND_HALF_UP)

        # Apply min/max, each to the cent inside it. When no cent lies between them (or they
        # cross), the maximum wins, as before.
        if min_price:
            lowest = _whole_cents(min_price, ROUND_CEILING)
            if price < lowest:
                price = lowest
        if max_price:
            highest = _whole_cents(max_price, ROUND_FLOOR)
            if price > highest:
                price = highest
        return price

    @staticmethod
    def _apply_max_change(price: Decimal, product: Product, rule: PricingRule) -> Decimal:
        """Ensure price doesn't exceed max allowed change."""
        max_change = rule.max_change_percent / 100
        min_allowed = product.current_price * (1 - max_change)
        max_allowed = product.current_price * (1 + max_change)
        return max(min_allowed, min(max_allowed, price))

    @staticmethod
    def calculate_change_percent(current: Decimal, new: Decimal) -> Decimal:
        """Calculate percentage change between prices."""
        change = ((new - current) / current) * 100
        return change.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class ReasoningGenerator:
    """Generates human-readable recommendation explanations."""

    @staticmethod
    def generate(
        product: Product,
        rule: PricingRule,
        match_details: dict,
        new_price: Decimal,
        change_percent: Decimal,
        signals: MarketSignals,
    ) -> str:
        """Generate human-readable reasoning for recommendation."""
        direction = "increase" if change_percent > 0 else "decrease"
        abs_change = abs(change_percent)

        base = (
            f"Recommending {abs_change}% price {direction} for {product.name} "
            f"(${product.current_price} → ${new_price}). "
        )

        rule_type = match_details.get("rule_type", "")
        detail = ReasoningGenerator._get_rule_type_detail(rule_type, match_details, rule)

        return base + detail

    @staticmethod
    def _get_rule_type_detail(rule_type: str, match_details: dict, rule: PricingRule) -> str:
        """Get rule-specific explanation detail."""
        generators = {
            "sentiment_threshold": ReasoningGenerator._sentiment_detail,
            "competitor_relative": lambda details: ReasoningGenerator._competitor_detail(details, rule),
            "time_based": ReasoningGenerator._time_based_detail,
            "volume_surge": ReasoningGenerator._volume_detail,
            "viral_detection": ReasoningGenerator._viral_detail,
        }

        generator = generators.get(rule_type)
        if generator:
            return generator(match_details)

        return f"Rule '{rule.name}' triggered."

    @staticmethod
    def _sentiment_detail(details: dict) -> str:
        sentiment = details.get("sentiment_score", 0)
        threshold = details.get("threshold", 0)
        direction = "above" if details.get("direction") == "above" else "below"
        return f"Sentiment score ({sentiment:.2f}) is {direction} threshold ({threshold})."

    @staticmethod
    def _competitor_detail(details: dict, rule: PricingRule) -> str:
        comp_price = details.get("competitor_price", 0)
        if rule.action == RuleAction.UNDERCUT_COMPETITOR:
            percent = float(undercut_percent(rule))
            return f"The rule goes {percent:g}% below the competitor's price (${comp_price:.2f})."
        return f"Adjusting relative to competitor price (${comp_price:.2f})."

    @staticmethod
    def _time_based_detail(details: dict) -> str:
        days = [day.strip().capitalize() for day in (details.get("time_days") or "").split(",") if day.strip()]
        when = ", ".join(days) or "every day"
        if details.get("time_start") and details.get("time_end"):
            when += f", {details['time_start']} to {details['time_end']} UTC"
        return f"Time-based rule active ({when})."

    @staticmethod
    def _volume_detail(details: dict) -> str:
        count, usual = details.get("mention_count_24h", 0), details.get("baseline", 0)
        ratio, threshold = details.get("surge_ratio", 0), details.get("threshold_ratio", 0)
        return (
            f"Volume surge detected: {count} mentions in 24 hours, {ratio:.1f} times the usual {usual} "
            f"(threshold: {threshold:g} times)."
        )

    @staticmethod
    def _viral_detail(details: dict) -> str:
        reach = details.get("viral_reach", 0)
        return f"Viral content detected (reach: {reach:,})."

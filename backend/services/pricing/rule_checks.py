# backend/services/pricing/rule_checks.py
"""
Rule Checks - whether the values of a pricing rule can work together.

schemas/pricing.py checks each value by itself. What depends on several of them is checked here, for a
new rule and for a stored one with the changes of an edit (api/v1/routes/pricing/rules.py).
"""

from collections.abc import Mapping
from typing import Any

from models.pricing_rule import RuleAction, RuleType
from schemas.product import MAX_PRICE

# The values rule_problem() reads, and the votes of a viral rule: beside a stored reach they would change nothing.
CHECKED_TOGETHER = (
    "rule_type",
    "sentiment_threshold",
    "time_start",
    "time_end",
    "viral_threshold_reach",
    "viral_threshold_engagement",
    "action",
    "action_value",
    "competitor_margin_percent",
    "min_price",
    "max_price",
)


def rule_problem(values: Mapping[str, Any]) -> str | None:
    """
    Why a rule with these values cannot work, in words for the merchant; None when it can.

    values: the names of CHECKED_TOGETHER, from the request or the stored rule.
    """
    if values["rule_type"] == RuleType.SENTIMENT_THRESHOLD and values["sentiment_threshold"] is None:
        return "A sentiment rule needs a sentiment threshold."

    if values["rule_type"] == RuleType.VIRAL_DETECTION and values["viral_threshold_reach"]:
        # Such a rule never acts (RuleEvaluator, BUG-735).
        return (
            "Reddit does not tell how many people a post reaches. "
            "Leave the reach empty and enter a number of votes and comments instead."
        )

    # The evaluator looks at the hours only when it has both.
    if bool(values["time_start"]) != bool(values["time_end"]):
        return "Enter both a start and an end time, or neither."

    minimum, maximum = values["min_price"], values["max_price"]
    if minimum is not None and maximum is not None and minimum > maximum:
        return "The minimum price is above the maximum price."

    return _action_problem(values["action"], values["action_value"], values["competitor_margin_percent"])


def _action_problem(action: str, value, competitor_margin) -> str | None:
    if action == RuleAction.SET_ABSOLUTE:
        if value <= 0:
            return "Enter a price above 0 for the rule to set."
        if value > MAX_PRICE:
            return f"The price the rule sets can be at most {MAX_PRICE}."
    elif action == RuleAction.INCREASE_PERCENT:
        if value <= 0:
            return "Enter a percentage above 0 for the increase."
        if value > 100:
            return "The increase can be at most 100%."
    elif action == RuleAction.DECREASE_PERCENT:
        if value <= 0:
            return "Enter a percentage above 0 for the decrease."
        if value >= 100:
            return "The decrease must be below 100%."
    elif action == RuleAction.UNDERCUT_COMPETITOR and not competitor_margin:
        # competitor_margin_percent wins (PriceCalculator); the form sends action_value.
        if value <= 0:
            return "Enter a percentage above 0 for the undercut."
        if value >= 100:
            return "The undercut must be below 100%."
    # Whatever the action: match_competitor and an undercut with a margin do not look at the value.
    # Compared, not computed: abs() of a number like 1e1000000 raises decimal.Overflow.
    if not -MAX_PRICE <= value <= MAX_PRICE:
        return f"The action's value can be at most {MAX_PRICE}."
    return None

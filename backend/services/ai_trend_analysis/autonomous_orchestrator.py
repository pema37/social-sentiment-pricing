"""
Autonomous Pricing Agent Orchestrator
VETROX AGENTIC 3.0 - Track 3: The Hand (Tool Use & Web3)

Three-agent pipeline that observes markets, reasons about pricing,
and decides on a price — without human prompting.

Scout → Analyst → Strategist → simulated on-chain write

A demo: four of the Scout's and the Analyst's functions, and the Strategist's
calculate_optimal_price, answer with fixed or simulated values, and the on-chain write is
simulated (a made-up transaction hash; nothing reaches a chain, the database or a store).
What a run sends to a client says so: a decision that rests on simulated values carries
simulated_inputs and says so first, and a write is reported as a simulated on-chain write
that changed no store price.
"""

import asyncio
import json
import logging
import math
import traceback
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from enum import StrEnum
from pathlib import PurePath
from typing import TYPE_CHECKING, NamedTuple, TypeVar

from google.genai import types  # request configs and tool declarations (data classes); no calls
from pydantic import BaseModel, Field, ValidationError

from core.config import settings
from services.ai_generator import GeminiUnavailableError, ai_generator, error_summary

if TYPE_CHECKING:
    from services.ai_generator import AIGeneratorService

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Gemini requests
# ---------------------------------------------------------------------------

# Every model call goes through services/ai_generator.py, the app's one AI entry point
# (BUG-358): AIGeneratorService.generate_content_with_config, with no model of its own, so the
# model is services.ai_generator.GEMINI_MODEL (gemini-3.6-flash; gemini-2.0-flash was shut
# down on 2026-06-01 and Google lists gemini-3.6-flash as its replacement).
# Thinking levels: Google's thinking table gives gemini-3.6-flash "On (medium)" by default and the
# levels minimal, low, medium and high. The Scout runs on "minimal" (fast data gathering), the
# Analyst on "medium", the Strategist on "high". "minimal" is not supported on Gemini 4 models or
# gemini-3.8-flash: revisit the Scout's level before any move to either.
# The 3.6 guide: the API ignores temperature, top_p and top_k (future model generations answer
# 400 to them) and candidate_count is unsupported in Gemini 3+, so the agent configs set none of them.


# ---------------------------------------------------------------------------
# Structured Schemas for Agent-to-Agent Communication
# ---------------------------------------------------------------------------


class AgentPhase(StrEnum):
    SCOUT = "scout"
    ANALYST = "analyst"
    STRATEGIST = "strategist"
    EXECUTION = "execution"


class MarketSignal(BaseModel):
    """Scout Agent output — structured market intelligence."""

    competitor_name: str = Field(description="Name of the competitor detected")
    competitor_price: float = Field(description="Current competitor price in USD")
    price_change_pct: float = Field(description="Percentage change from last known price")
    signal_type: str = Field(description="Type: price_drop, price_increase, new_product, stockout")
    product_category: str = Field(description="Product category being monitored")
    source: str = Field(description="Data source: google_search, api, scraper")
    confidence: float = Field(ge=0.0, le=1.0, description="Signal confidence score")
    raw_data: dict = Field(default_factory=dict, description="Raw scraped/fetched data")
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class MarketAssessment(BaseModel):
    """Analyst Agent output — risk and opportunity assessment."""

    sentiment_score: float = Field(ge=-1.0, le=1.0, description="Aggregated sentiment (-1 bearish to 1 bullish)")
    sentiment_label: str = Field(description="human-readable: bearish, neutral, bullish")
    demand_elasticity: float = Field(description="Price sensitivity coefficient")
    risk_level: str = Field(description="low, medium, high, critical")
    risk_factors: list[str] = Field(default_factory=list, description="Identified risk factors")
    opportunity_score: float = Field(ge=0.0, le=1.0, description="Opportunity to capture margin")
    market_context: str = Field(description="Brief market narrative for the Strategist")
    recommended_direction: str = Field(description="increase, decrease, hold")
    max_safe_change_pct: float = Field(description="Maximum safe price change percentage")


class PricingDecision(BaseModel):
    """Strategist Agent output — the final autonomous pricing action."""

    recommended_price: float = Field(description="Optimal price in USD")
    current_price: float = Field(description="Current price before change")
    change_pct: float = Field(description="Price change percentage")
    confidence_score: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "The Strategist's confidence written with the price; when nothing was written, the confidence "
            "that stopped the write, or else the Scout signal's"
        ),
    )
    reasoning: str = Field(description="Full chain-of-thought reasoning")
    action: str = Field(description="execute, hold, escalate")
    risk_acknowledgment: str = Field(description="Known risks of this decision")
    expected_revenue_impact: str = Field(
        description="Illustrative only: a fixed rule of thumb (0.8 times the price change), not a forecast"
    )
    tx_hash: str | None = Field(
        default=None,
        description="Transaction hash of the simulated on-chain write, if one was made (nothing is sent to a chain)",
    )
    executed_at: str | None = Field(default=None, description="ISO timestamp of the simulated on-chain write")
    simulated_inputs: bool = Field(
        default=False,
        description="True when the decision rests on simulated demo data (a function answered with simulated values)",
    )


class AgentStreamEvent(BaseModel):
    """SSE event for real-time agent reasoning display."""

    agent: str
    phase: str
    content: str
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    is_complete: bool = False
    data: dict | None = None


# What a merchant is told when a run stops. Fixed text: nothing an exception says reaches them.
PIPELINE_FAILED_MESSAGE = "The pipeline failed before completing. No price was changed."
_AGENT_STOPPED_MESSAGES = {
    "scout": "The Scout agent's answer could not be read, so the pipeline stopped before pricing. No price was changed.",
    "analyst": (
        "The Analyst agent's answer could not be read, so the pipeline stopped before pricing. No price was changed."
    ),
    "strategist": (
        "The Strategist agent's answer could not be read, so the pipeline stopped without a pricing decision. "
        "No price was changed."
    ),
}


# What a decision's reasoning starts with: fixed notices, never the model's words, then the
# model's own text. The first says the decision rests on simulated demo data; the second what
# happened to the price.
SIMULATED_DATA_NOTICE = "Based on simulated demo data."
NOT_REQUESTED_NOTICE = (
    "Not executed: the Strategist did not request a price change. Review this recommendation before changing a price."
)
HOLD_NOTICE = "No price change: the Analyst recommended holding the price."
SIMULATED_WRITE_MESSAGE = "Simulated on-chain write: nothing was sent to a blockchain, and no store price was changed."
PIPELINE_COMPLETE_WRITTEN = (
    "✅ Autonomous pipeline complete. The price change was a simulated on-chain write: no store price was changed."
)
PIPELINE_COMPLETE_NOT_WRITTEN = "✅ Autonomous pipeline complete. No price was changed."
# How a decision's expected_revenue_impact starts after a write: its figure is a fixed rule (0.8 times the change).
ILLUSTRATIVE_IMPACT = "Illustrative only (a fixed rule of thumb, not a forecast)"


def _written_notice(price: float) -> str:
    return f"Simulated on-chain write of ${price:.2f}: no store price was changed."


def _refused_notice(reason: str) -> str:
    """`reason`: fixed words (from _check_write), with the prices they name; never the model's text."""
    return f"Not executed: {reason}. Review this recommendation before changing a price."


@dataclass
class _Run:
    """
    What one pipeline run has learned so far. The orchestrator is shared (one per process), so
    this goes through the run's own calls, never on it.
    """

    simulated_inputs: bool = False  # a function answered with simulated (demo) values


class AgentResponseError(RuntimeError):
    """
    An agent's answer could not be used, so the pipeline stopped: no decision, no price change.

    str(error) says what was wrong with the answer, for the server log; it never quotes the
    answer. `public_message` is the fixed text a merchant may be shown.
    """

    def __init__(self, agent: str, detail: str):
        super().__init__(detail)
        self.agent = agent
        self.public_message = _AGENT_STOPPED_MESSAGES[agent]


class _UnusableAnswerError(ValueError):
    """An answer that was read but cannot be acted on. The message never quotes the answer."""


_DIRECTIONS = ("increase", "decrease", "hold")
_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _problem_with(error: Exception) -> str:
    """What was wrong with an agent's answer, for the server log: never the answer itself."""
    if isinstance(error, ValidationError):  # its own message quotes the input
        problems = error.errors(include_url=False, include_context=False, include_input=False)
        return "; ".join(f"{'.'.join(str(part) for part in p['loc']) or 'answer'}: {p['msg']}" for p in problems)
    if isinstance(error, json.JSONDecodeError):
        return f"not JSON ({error.msg} at line {error.lineno} column {error.colno})"
    if isinstance(error, _UnusableAnswerError):
        return str(error)
    return type(error).__name__


def _agent_error(agent: str, problem: str) -> AgentResponseError:
    """The error that stops the run, logged with what was wrong with `agent`'s answer (never the answer)."""
    detail = f"{agent.capitalize()} agent produced unparseable response: {problem}"
    logger.error("[AUTONOMOUS] %s", detail)
    return AgentResponseError(agent, detail)


def _parse_answer(
    agent: str, model: type[_ModelT], response, check: Callable[[_ModelT], _ModelT] | None = None
) -> _ModelT:
    """
    Validate an agent's JSON answer into `model` (then `check` it); AgentResponseError when it
    cannot be used. The log then also says how the answer ended, when it did not end normally.
    """
    text = response.text
    try:
        if text is None:
            raise _UnusableAnswerError("the answer has no text")
        answer = model.model_validate(json.loads(text))
        return check(answer) if check else answer
    except Exception as error:
        finish = _early_finish(response)
        ended = f"; the answer ended early (finish reason {finish})" if finish else ""
        raise _agent_error(agent, _problem_with(error) + ended) from error


def _answer_parts(response) -> list:
    """The parts of the model's answer (its first candidate); none when the answer has no content."""
    candidates = getattr(response, "candidates", None) or []
    content = getattr(candidates[0], "content", None) if candidates else None
    return list(getattr(content, "parts", None) or [])


def _has_text(part) -> bool:
    """A part that carries answer text: a text that is not blank (whitespace is no answer) and not a thought."""
    text = getattr(part, "text", None)
    return isinstance(text, str) and bool(text.strip()) and getattr(part, "thought", None) is not True


def _function_calls_without_text(response) -> list:
    """
    The function calls in an answer that has no text; none when it has text.

    An answer with text is the agent's answer: that is where the tool loop stops. When the model
    calls a function it answers without text (google-genai's response.text is then None).
    """
    parts = _answer_parts(response)
    has_text = any(_has_text(part) for part in parts)
    return [] if has_text else [part.function_call for part in parts if getattr(part, "function_call", None)]


WRITE_FUNCTION = "write_price_to_chain"


def _strategist_calls_to_run(response) -> list:
    """
    The Strategist's function calls to run: every call in its answer, text or no text (it may
    explain before it calls); none when the answer calls write_price_to_chain. That function is
    never run as a tool: a call to it ends the tool loop, and the orchestrator checks it
    (_check_write) before the simulated write.
    """
    calls = [part.function_call for part in _answer_parts(response) if getattr(part, "function_call", None)]
    return [] if any(call.name == WRITE_FUNCTION for call in calls) else calls


def _early_finish(response) -> str | None:
    """
    How an answer that did not end normally ended: its finish reason when that is not STOP
    (blocked, cut off by a token limit, a malformed function call...). None when it ended
    normally, or gives no reason.
    """
    candidates = getattr(response, "candidates", None) or []
    reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    if reason is None or reason == "STOP":  # google-genai's FinishReason is a str enum
        return None
    return str(getattr(reason, "value", reason))[:40]


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


_CENT = Decimal("0.01")


def _to_cent(value: Decimal, rounding: str) -> float:
    """`value` rounded to the cent, up (ROUND_CEILING) or down (ROUND_FLOOR); NaN when it is not a finite price."""
    try:
        return float(value.quantize(_CENT, rounding=rounding))
    except InvalidOperation:  # infinite, or too large to round to the cent
        return math.nan


def _minimum_price(cost_basis: float, margin_floor_pct: float) -> float:
    """
    cost_basis * (1 + margin_floor_pct / 100), rounded up to the cent: no lower price may be
    written, and it is the minimum price the Strategist is told. NaN when it is not a number.
    Computed in decimal: in floats, 10.01 * 1.15 is 11.511499999999998.
    """
    if not (_is_number(cost_basis) and _is_number(margin_floor_pct)):
        return math.nan
    return _to_cent(Decimal(str(cost_basis)) * (1 + Decimal(str(margin_floor_pct)) / 100), ROUND_CEILING)


def _price_bounds(current_price: float, direction: str, max_change_pct: float, floor: float) -> tuple[float, float]:
    """
    The lowest and highest price the Strategist may write: moved by at most max_change_pct (the
    Analyst's max_safe_change_pct), in the recommended `direction` only, and not below `floor`.

    A bound is rounded to the cent toward the current price, in decimal, so that a price at the
    bound never moves further than the maximum safe change (to the nearest cent, 99.99 lowered
    by 15% was 84.99, a 15.0015% cut). When the lowest is above the highest, no price may be
    written: so too when the current price, the change, the floor or a bound is not a finite
    number (max() passes over a NaN floor; 1.6e308 raised by 20% overflows).
    """
    if not (_is_number(current_price) and _is_number(max_change_pct) and _is_number(floor)):
        return math.inf, -math.inf
    price = Decimal(str(current_price))
    change = price * Decimal(str(max_change_pct)) / 100
    lowest = _to_cent(price - change, ROUND_CEILING) if direction == "decrease" else current_price
    highest = _to_cent(price + change, ROUND_FLOOR) if direction == "increase" else current_price
    if not (_is_number(lowest) and _is_number(highest)):
        return math.inf, -math.inf
    return max(lowest, floor), highest


def _into_cents(value: float, rounding: str) -> float:
    """`value` rounded to the cent (up with ROUND_CEILING, down with ROUND_FLOOR); as it is when it cannot be."""
    cent = _to_cent(Decimal(str(value)), rounding) if _is_number(value) else math.nan
    return cent if _is_number(cent) else value


def _allowed_range(
    current_price: float, direction: str, max_change_pct: float, floor: float
) -> tuple[float, float] | None:
    """
    The prices the Strategist may write, lowest and highest (_price_bounds): the range its prompt
    states and its write is checked against. None when no price change is allowed: the Analyst
    recommends holding, the range is empty or holds the current price alone, or a bound is not a
    finite number.

    Both ends are prices to the cent, rounded into the range: one end is the current price, and a
    current price with a fraction of a cent was stated as a price outside it (99.996 as $100.00, a
    price above it, refused for a decrease). Writes are rounded to the cent before they are
    checked, so this leaves out no price that could be written.
    """
    if direction not in ("increase", "decrease"):
        return None
    lowest, highest = _price_bounds(current_price, direction, max_change_pct, floor)
    lowest, highest = _into_cents(lowest, ROUND_CEILING), _into_cents(highest, ROUND_FLOOR)
    if not lowest <= highest or lowest == highest == current_price:
        return None
    return lowest, highest


def _minimum_price_line(floor: float) -> str:
    """The CONSTRAINTS line that states the minimum price: "unknown" when it is not a number (it said "$nan")."""
    if not _is_number(floor):
        return "- Minimum price: unknown (no price change is allowed)"
    return f"- Minimum price: ${floor:.2f}"


def _allowed_range_line(allowed: tuple[float, float] | None, direction: str) -> str:
    """The CONSTRAINTS line that tells the Strategist the allowed range, in the style of the minimum-price line."""
    if allowed is None:
        return "- Allowed new price: none (no price change is allowed)"
    lowest, highest = allowed
    return f"- Allowed new price: ${lowest:.2f} to ${highest:.2f} ({direction} only)"


# The Strategist prompt's rule: "Confidence must be > 0.7 to auto-execute; otherwise escalate".
CONFIDENCE_TO_EXECUTE = 0.7


class _WriteCheck(NamedTuple):
    """What _check_write decided about the Strategist's write_price_to_chain call."""

    price: float | None  # the price to write, rounded to the cent; None when the write is refused
    confidence: float  # the one written with the price; when refused, the one the decision reports
    refusal: str | None = None  # why the write is refused, in fixed words


def _check_write(
    calls: list, current_price: float, assessment: MarketAssessment, floor: float, signal_confidence: float
) -> _WriteCheck:
    """
    The price and the confidence to write for the Strategist's write_price_to_chain call (`calls`:
    the calls to it in its answer), or the reason the write is refused, in fixed words: the model's
    own text never reaches the notice built from it.

    The price is rounded to the cent (the price written and reported). The prompt's rule does not
    say whose confidence must be above 0.7, the Scout signal's (which the model is shown) or the
    Strategist's own (which it passes in the call): both must be. The Strategist's own is a
    required argument and must be a number from 0 to 1; one it leaves out or cannot state is
    refused, never replaced by the Scout signal's. A refusal for a confidence says whose failed,
    and the decision reports that one (otherwise the Scout signal's, when nothing is written).
    Then the write must follow the Analyst's recommended direction, not go below the minimum price,
    and stay within the allowed range (_allowed_range): no price outside it is clamped into it.
    """

    def refused(reason: str, reported: float = signal_confidence) -> _WriteCheck:
        return _WriteCheck(price=None, confidence=reported, refusal=reason)

    if len(calls) > 1:
        return refused("the Strategist requested more than one price")
    args = calls[0].args if isinstance(calls[0].args, dict) else {}
    price = args.get("new_price")
    if not _is_number(price):
        return refused("the requested price is not a number")
    price = round(float(price), 2)
    confidence = args.get("confidence")
    if not _is_number(confidence) or not 0 <= confidence <= 1:
        return refused("the Strategist gave no confidence from 0 to 1")
    confidence = float(confidence)
    if not signal_confidence > CONFIDENCE_TO_EXECUTE:
        return refused(f"the Scout signal's confidence is not above {CONFIDENCE_TO_EXECUTE}")
    if not confidence > CONFIDENCE_TO_EXECUTE:
        return refused(f"the Strategist's confidence is not above {CONFIDENCE_TO_EXECUTE}", confidence)
    direction = assessment.recommended_direction
    if direction == "hold":
        return refused("the Analyst recommended holding the price")
    if not (_is_number(current_price) and _is_number(floor)):
        return refused("no price change is allowed")
    if price == current_price:
        return refused("the requested price is the current price")
    if (direction == "decrease" and price > current_price) or (direction == "increase" and price < current_price):
        return refused(f"the requested price goes against the Analyst's recommended direction ({direction})")
    if price < floor:
        return refused(f"the requested price is below the minimum price (${floor:.2f})")
    allowed = _allowed_range(current_price, direction, assessment.max_safe_change_pct, floor)
    if allowed is None:
        return refused("no price change is allowed")
    lowest, highest = allowed
    if not lowest <= price <= highest:
        return refused(f"the requested price is outside the allowed range (${lowest:.2f} to ${highest:.2f})")
    return _WriteCheck(price=price, confidence=confidence)


def _check_assessment(assessment: MarketAssessment) -> MarketAssessment:
    """
    The direction and the safe-change bound the Strategist acts on, usable as given or not at all.

    Raises _UnusableAnswerError for a direction other than increase, decrease or hold (after trimming
    and lower-casing), and for a max_safe_change_pct that is not a finite number from 0 to 100,
    or that is 100 or more for a decrease (the price would reach zero).
    """
    direction = assessment.recommended_direction.strip().lower()
    if direction not in _DIRECTIONS:
        raise _UnusableAnswerError("recommended_direction is not one of increase, decrease, hold")
    limit = assessment.max_safe_change_pct
    if not math.isfinite(limit) or not 0 <= limit <= 100:
        raise _UnusableAnswerError("max_safe_change_pct is not a number from 0 to 100")
    if direction == "decrease" and limit >= 100:
        raise _UnusableAnswerError("max_safe_change_pct of 100 or more for a decrease")
    return assessment.model_copy(update={"recommended_direction": direction})


def _response_schema(model: type[BaseModel], *, leave_out: frozenset[str] = frozenset()) -> dict:
    """
    The JSON schema an agent is asked to answer in: `model`'s schema without the `leave_out` fields.

    google-genai refuses a response schema that contains additionalProperties before it sends
    anything to the Gemini Developer API, so a free-form dict field (MarketSignal.raw_data) is
    left out; it has a default, and the model need not produce it. Built afresh for each agent
    run, because the SDK rewrites the schema dict it is given, in place; the tool rounds of a
    run send that same dict again, and the rewrite gives the same schema the second time
    (tests/test_autonomous_sdk_wire.py compares those request bodies).
    """
    schema = model.model_json_schema()
    for name in leave_out:
        del schema["properties"][name]
    if "required" in schema:
        schema["required"] = [name for name in schema["required"] if name not in leave_out]
    return schema


# ---------------------------------------------------------------------------
# Tool Declarations for Each Agent
# ---------------------------------------------------------------------------

SCOUT_TOOLS = [
    types.Tool(google_search=types.GoogleSearch()),  # Grounding in real-time web data
]


# The Scout's MarketSignal and the Analyst's MarketAssessment as function parameters. Every
# OBJECT parameter, at any depth, has its properties: the Gemini API answers 400
# INVALID_ARGUMENT to an OBJECT schema without them. MarketSignal's raw_data (free-form) and
# timestamp are left out. Built afresh for each use: no two declarations share a dict.
def _signal_parameter(description: str) -> dict:
    return {
        "type": "object",
        "description": description,
        "properties": {
            "competitor_name": {"type": "string", "description": "Name of the competitor"},
            "competitor_price": {"type": "number", "description": "Competitor price in USD"},
            "price_change_pct": {"type": "number", "description": "Percentage change from the last known price"},
            "signal_type": {"type": "string", "description": "price_drop, price_increase, new_product or stockout"},
            "product_category": {"type": "string", "description": "Product category"},
            "source": {"type": "string", "description": "Data source"},
            "confidence": {"type": "number", "description": "Signal confidence, 0 to 1"},
        },
    }


def _assessment_parameter(description: str) -> dict:
    return {
        "type": "object",
        "description": description,
        "properties": {
            "sentiment_score": {"type": "number", "description": "Sentiment, -1 (bearish) to 1 (bullish)"},
            "sentiment_label": {"type": "string", "description": "bearish, neutral or bullish"},
            "demand_elasticity": {"type": "number", "description": "Price sensitivity coefficient"},
            "risk_level": {"type": "string", "description": "low, medium, high or critical"},
            "risk_factors": {"type": "array", "items": {"type": "string"}, "description": "Identified risk factors"},
            "opportunity_score": {"type": "number", "description": "Opportunity to capture margin, 0 to 1"},
            "market_context": {"type": "string", "description": "Brief market narrative"},
            "recommended_direction": {"type": "string", "description": "increase, decrease or hold"},
            "max_safe_change_pct": {"type": "number", "description": "Maximum safe price change, in percent"},
        },
        # The one field the handler reads (it used to assume "decrease" when it was missing).
        "required": ["recommended_direction"],
    }


SCOUT_FUNCTION_DECLARATIONS = [
    {
        "name": "fetch_competitor_price",
        "description": "Fetch the current price of a competitor's product from monitoring APIs",
        "parameters": {
            "type": "object",
            "properties": {
                "competitor_url": {"type": "string", "description": "URL of the competitor product page"},
                "product_category": {"type": "string", "description": "Product category to search"},
            },
            "required": ["product_category"],
        },
    },
    {
        "name": "detect_price_change",
        "description": "Compare current price against last known price to detect changes",
        "parameters": {
            "type": "object",
            "properties": {
                "current_price": {"type": "number", "description": "Current detected price"},
                "last_known_price": {"type": "number", "description": "Previously recorded price"},
                "product_id": {"type": "string", "description": "Internal product identifier"},
            },
            "required": ["current_price", "last_known_price", "product_id"],
        },
    },
]

ANALYST_FUNCTION_DECLARATIONS = [
    {
        "name": "analyze_sentiment",
        "description": "Run sentiment analysis on social media mentions for a product category",
        "parameters": {
            "type": "object",
            "properties": {
                "product_category": {"type": "string"},
                "timeframe_hours": {"type": "integer", "description": "Hours of history to analyze"},
            },
            "required": ["product_category"],
        },
    },
    {
        "name": "calculate_elasticity",
        "description": "Calculate price elasticity of demand based on historical price-volume data",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {"type": "string"},
                "price_history": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string", "description": "Date, YYYY-MM-DD"},
                            "price": {"type": "number", "description": "Price in USD"},
                            "units_sold": {"type": "integer", "description": "Units sold at that price"},
                        },
                    },
                },
            },
            "required": ["product_id"],
        },
    },
    {
        "name": "assess_risk",
        "description": "Evaluate risk factors: brand perception, competitor strength, market conditions",
        "parameters": {
            "type": "object",
            "properties": {
                "signal": _signal_parameter("The MarketSignal from Scout"),
                "sentiment_score": {"type": "number"},
            },
            "required": ["signal", "sentiment_score"],
        },
    },
]

STRATEGIST_FUNCTION_DECLARATIONS = [
    {
        "name": "calculate_optimal_price",
        "description": "Compute the optimal price given market assessment, costs, and constraints",
        "parameters": {
            "type": "object",
            "properties": {
                "current_price": {"type": "number"},
                "cost_basis": {"type": "number"},
                "margin_floor_pct": {"type": "number"},
                "assessment": _assessment_parameter("MarketAssessment from Analyst"),
                "signal": _signal_parameter("MarketSignal from Scout"),
            },
            "required": ["current_price", "assessment", "signal"],
        },
    },
    {
        "name": "write_price_to_chain",
        "description": "Execute pricing decision by writing to BNB Chain smart contract",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {"type": "string"},
                "new_price": {"type": "number"},
                "reasoning_hash": {"type": "string", "description": "IPFS/hash of reasoning trace"},
                # The scale _check_write holds it to: a confidence that is not a number from 0 to 1 is refused.
                "confidence": {"type": "number", "description": "Your confidence in this price, from 0 to 1"},
            },
            "required": ["product_id", "new_price", "confidence"],
        },
    },
]

SCOUT_FUNCTION_TOOLS = types.Tool(function_declarations=SCOUT_FUNCTION_DECLARATIONS)
ANALYST_FUNCTION_TOOLS = types.Tool(function_declarations=ANALYST_FUNCTION_DECLARATIONS)
STRATEGIST_FUNCTION_TOOLS = types.Tool(function_declarations=STRATEGIST_FUNCTION_DECLARATIONS)

# The functions each agent may have run: the ones declared to it, and no others. The
# Strategist's write_price_to_chain is not one: it is never run as a tool (_strategist_calls_to_run).
SCOUT_FUNCTION_NAMES = frozenset(declaration["name"] for declaration in SCOUT_FUNCTION_DECLARATIONS)
ANALYST_FUNCTION_NAMES = frozenset(declaration["name"] for declaration in ANALYST_FUNCTION_DECLARATIONS)
STRATEGIST_TOOL_NAMES = frozenset(
    declaration["name"] for declaration in STRATEGIST_FUNCTION_DECLARATIONS if declaration["name"] != WRITE_FUNCTION
)

# Tool rounds an agent gets to reach its answer: running the functions the model called and
# asking again is one round. After this many without an answer, the run stops.
MAX_TOOL_ROUNDS = 3

# How long one model request may take, per agent. google-genai's HttpOptions.timeout is in
# milliseconds (the SDK divides it by 1000 for its HTTP client).
SCOUT_TIMEOUT_MS = 120_000
ANALYST_TIMEOUT_MS = 120_000
STRATEGIST_TIMEOUT_MS = 180_000

# What one model request may write, in tokens, per agent (BUG-710): its answer (some hundred tokens, the
# Strategist's up to 2,000) and its thinking, which counts too and grows with the agent's level.
SCOUT_MAX_TOKENS = 8_192
ANALYST_MAX_TOKENS = 16_384
STRATEGIST_MAX_TOKENS = 32_768

# While an agent call is pending, the stream sends this SSE comment line every
# SSE_HEARTBEAT_SECONDS, so that a proxy does not close a quiet stream during a long model
# call. EventSource and the app's parser (frontend/lib/api/event-stream.ts) skip comment lines.
SSE_HEARTBEAT = ": keep-alive\n\n"
SSE_HEARTBEAT_SECONDS = 15.0

# How much of a product's name or category the Scout's prompt takes: they come from the merchant's
# store or import file (a name can have 255 characters).
PRODUCT_TEXT_MAX_LENGTH = 200


def _product_text(text: str | None) -> str:
    """A product's name or category for the prompt: one line, cut to PRODUCT_TEXT_MAX_LENGTH; "" when it has none."""
    return " ".join((text or "").split())[:PRODUCT_TEXT_MAX_LENGTH].rstrip()


_BACKEND = PurePath(__file__).parents[2]


def error_origin(exc: BaseException) -> str:
    """
    Where `exc` came from, for the log lines that name a failed run by the error's type
    (error_summary), without its text and its traceback: the last line of ours it passed,
    "ai_trend_analysis/autonomous_orchestrator.py:1365 in _run_strategist", and after it the
    library's line that raised it, when a library did. A fault of our own would leave nothing
    else to find it by, and pydantic or json often notice it first.
    """
    ours = raised = ""
    for frame, line in traceback.walk_tb(exc.__traceback__):
        path = PurePath(frame.f_code.co_filename)
        raised = f"{path.parent.name}/{path.name}:{line} in {frame.f_code.co_name}"
        if _BACKEND in path.parents and "site-packages" not in path.parts:
            ours = raised
    if ours and ours != raised:
        return f"{ours}, raised at {raised}"
    return raised or "an unknown place"


async def _heartbeats_while(task: asyncio.Task) -> AsyncGenerator[str]:
    """SSE_HEARTBEAT every SSE_HEARTBEAT_SECONDS until `task` is done."""
    while not task.done():
        done, _pending = await asyncio.wait({task}, timeout=SSE_HEARTBEAT_SECONDS)
        if not done:
            yield SSE_HEARTBEAT


# ---------------------------------------------------------------------------
# Tool Execution Handlers (called when Gemini invokes a function)
# ---------------------------------------------------------------------------


async def handle_tool_call(function_name: str, args: dict) -> dict:
    """
    Execute tool calls from Gemini agents.
    In production, these connect to real APIs. For the demo,
    we return realistic simulated data.

    fetch_competitor_price, analyze_sentiment, calculate_elasticity and assess_risk return
    fixed demo data, the same whatever is asked, and calculate_optimal_price a fixed formula
    (kept within the allowed range): each result says "simulated": True, so the model that is
    given it (the agents' tool loop) is told it was not measured, and the run marks its
    decision as resting on simulated data.
    write_price_to_chain is simulated too, and never run as a tool: the Strategist's call to it
    is checked by the orchestrator, which then calls its handler itself.
    """
    handlers = {
        "fetch_competitor_price": _handle_fetch_competitor_price,
        "detect_price_change": _handle_detect_price_change,
        "analyze_sentiment": _handle_analyze_sentiment,
        "calculate_elasticity": _handle_calculate_elasticity,
        "assess_risk": _handle_assess_risk,
        "calculate_optimal_price": _handle_calculate_optimal_price,
        "write_price_to_chain": _handle_write_price_to_chain,
    }
    handler = handlers.get(function_name)
    if handler:
        return await handler(args)
    return {"error": f"Unknown tool: {function_name}"}


async def _handle_fetch_competitor_price(args: dict) -> dict:
    """Fetch competitor price from monitoring system."""
    # In production: calls competitor_scraper.py or price APIs
    return {
        "competitor_name": "CompetitorX",
        "product": args.get("product_category", "electronics"),
        "current_price": 89.99,
        "previous_price": 105.99,
        "currency": "USD",
        "last_updated": datetime.now(UTC).isoformat(),
        "source": "simulated",  # it said "google_search_grounding": no search runs here
        "simulated": True,
    }


async def _handle_detect_price_change(args: dict) -> dict:
    """Compare prices to detect significant changes."""
    current = args.get("current_price", 0)
    last = args.get("last_known_price", 0)
    change_pct = ((current - last) / last * 100) if last else 0
    return {
        "change_detected": abs(change_pct) > 2.0,
        "change_pct": round(change_pct, 2),
        "signal_type": "price_drop" if change_pct < -2 else "price_increase" if change_pct > 2 else "stable",
        "significance": "high" if abs(change_pct) > 10 else "medium" if abs(change_pct) > 5 else "low",
    }


async def _handle_analyze_sentiment(args: dict) -> dict:
    """Run sentiment analysis via VADER + Gemini hybrid pipeline."""
    # In production: calls hybrid_sentiment_analyzer.py
    return {
        "sentiment_score": -0.42,
        "sentiment_label": "bearish",
        "mention_count": 847,
        "top_keywords": ["overpriced", "competitor", "alternative", "better deal"],
        "platforms": {"reddit": -0.55, "twitter": -0.38, "reviews": -0.33},
        "trend": "declining",
        "timeframe_hours": args.get("timeframe_hours", 24),
        "simulated": True,
    }


async def _handle_calculate_elasticity(args: dict) -> dict:
    """Calculate price elasticity of demand."""
    # In production: calls pricing/signal_processor.py
    return {
        "elasticity_coefficient": -1.8,
        "interpretation": "elastic_demand",
        "price_sensitivity": "high",
        "optimal_range": {"min": 79.99, "max": 94.99},
        "data_points_analyzed": 156,
        "simulated": True,
    }


async def _handle_assess_risk(args: dict) -> dict:
    """Multi-factor risk assessment."""
    return {
        "risk_level": "medium",
        "risk_factors": [
            "Competitor price 15% below current",
            "Bearish consumer sentiment trending",
            "High demand elasticity increases churn risk",
        ],
        "mitigation": "Match competitor within 5% to retain market share",
        "brand_impact": "low",
        "revenue_risk_if_no_action": "12-18% volume decline projected",
        "simulated": True,
    }


async def _handle_calculate_optimal_price(args: dict) -> dict:
    """
    Simulated, a fixed formula and not an optimization: the price 12% lower for a decrease or 5%
    higher for an increase (to the cent, away from the current price), moved into the range a
    write may use (_allowed_range: at most the assessment's max_safe_change_pct from
    current_price, in its recommended direction, and not below cost_basis * (1 + margin_floor_pct
    / 100)). No price when no change is allowed. No confidence: a write needs the Strategist's own
    (this answered a fixed 0.87, and ignored the range and the minimum price, so the Strategist was
    pointed at prices its write check then refused). The orchestrator runs it with the run's own
    numbers (_run_strategist): its range is the one the prompt states.
    """
    current = args.get("current_price")
    assessment = args.get("assessment") if isinstance(args.get("assessment"), dict) else {}
    direction = assessment.get("recommended_direction")
    max_change = assessment.get("max_safe_change_pct")
    floor = _minimum_price(args.get("cost_basis"), args.get("margin_floor_pct"))
    allowed = _allowed_range(current, direction, max_change, floor)
    result = {
        "optimal_price": None,
        "change_pct": 0.0,
        "allowed_range": None,
        "minimum_price": floor if _is_number(floor) else None,
        "method": "sentiment_weighted_competitive_positioning",
        "factors_weighted": {
            "competitor_price": 0.35,
            "sentiment_signal": 0.25,
            "elasticity": 0.25,
            "margin_floor": 0.15,
        },
        "simulated": True,  # a fixed formula (12% down, 5% up, within the allowed range): not an optimization
    }
    if allowed is None:
        return {**result, "note": "No price change is allowed."}
    lowest, highest = allowed
    if direction == "decrease":
        target = _to_cent(Decimal(str(current)) * Decimal("0.88"), ROUND_FLOOR)
    else:
        target = _to_cent(Decimal(str(current)) * Decimal("1.05"), ROUND_CEILING)
    if not _is_number(target):  # too large to round to the cent: the end of the range it moves toward
        target = lowest if direction == "decrease" else highest
    optimal = min(max(target, lowest), highest)
    return {
        **result,
        "optimal_price": optimal,
        "change_pct": round((optimal - current) / current * 100, 2),
        "allowed_range": {"min": lowest, "max": highest},
    }


async def _handle_write_price_to_chain(args: dict) -> dict:
    """
    Simulated: the made-up result of a write to a BNB Chain smart contract. Nothing is sent to a
    chain, the database or a store, and the transaction hash is the same made-up one each time, so
    no block-explorer link is given for it (one pointed at a transaction that does not exist).
    """
    # In production: calls payment/eth_service.py for BNB transaction
    tx_hash = f"0x{'a1b2c3d4e5f6' * 6}"[:66]
    return {
        "success": True,
        "tx_hash": tx_hash,
        "chain": "BNB Chain Testnet",
        "block_number": 45678901,
        "gas_used": 85432,
        "contract_address": getattr(settings, "BNB_CONTRACT_ADDRESS", "0xDEMO..."),
        "executed_at": datetime.now(UTC).isoformat(),
        "simulated": True,
    }


# ---------------------------------------------------------------------------
# Agent Implementations
# ---------------------------------------------------------------------------


class AutonomousOrchestrator:
    """
    Three-agent autonomous pricing pipeline.
    Detects market signals, reasons about impact, and decides on a price — without human
    intervention. A price change is a simulated on-chain write, made only when the Strategist
    calls write_price_to_chain itself and the call passes every check (_check_write).

    One orchestrator serves every request: what a run learns (_Run) goes through that run's calls.
    """

    def __init__(self, ai: "AIGeneratorService | None" = None):
        """
        `ai`: the service every model call goes through; by default the one of
        services/ai_generator.py (tests hand in a fake). The agents need the google-genai SDK's
        own request options (tools, response schemas, thinking), which have no OpenAI fallback:
        without a Gemini client on google-genai (no GEMINI_API_KEY) the orchestrator cannot
        run, and GeminiUnavailableError says so here, before any request (the route answers 503).
        """
        self.ai = ai if ai is not None else ai_generator
        if not self.ai.supports_gemini_config():
            raise GeminiUnavailableError("the autonomous pipeline needs Gemini on the google-genai SDK")
        self._reasoning_log: list[AgentStreamEvent] = []

    async def run_pipeline(
        self,
        product_id: str,
        current_price: float = 99.99,
        product_category: str = "electronics",
        cost_basis: float = 45.00,
        margin_floor_pct: float = 20.0,
        product_name: str | None = None,
    ) -> PricingDecision:
        """
        Execute the full autonomous pipeline.
        Returns the final PricingDecision (with the simulated transaction hash when a write was made).
        `product_name` tells the Scout what the product is; `product_category` may be empty.
        """
        logger.info(f"[AUTONOMOUS] Pipeline triggered for product {product_id}")
        run = _Run()

        # Phase 1: Scout — detect market signals
        signal = await self._run_scout(product_id, product_category, product_name=product_name, run=run)

        # Phase 2: Analyst — assess impact
        assessment = await self._run_analyst(signal, run=run)

        # Phase 3: Strategist — decide, and write (simulated) only on its own checked call
        decision = await self._run_strategist(
            signal, assessment, current_price, cost_basis, margin_floor_pct, product_id, run=run
        )

        logger.info(
            f"[AUTONOMOUS] Pipeline complete: {decision.action} "
            f"${decision.current_price} → ${decision.recommended_price} "
            f"(confidence: {decision.confidence_score})"
        )
        return decision

    async def run_pipeline_streaming(
        self,
        product_id: str,
        current_price: float = 99.99,
        product_category: str = "electronics",
        cost_basis: float = 45.00,
        margin_floor_pct: float = 20.0,
        product_name: str | None = None,
    ) -> AsyncGenerator[str]:
        """
        Execute pipeline with SSE streaming for real-time UI display (the inputs: run_pipeline).
        Yields Server-Sent Events showing each agent's reasoning, and an SSE comment line
        (SSE_HEARTBEAT) every SSE_HEARTBEAT_SECONDS while an agent call is pending.

        Each agent's "complete" event carries data {"simulated_inputs": bool}: whether the run
        rests on simulated demo data so far. The merchant's cards show every key of an event's
        content, so the content says "simulated_inputs": true too, but only when it is true. A
        write is reported as a simulated on-chain write, with no block-explorer link.
        """
        run = _Run()
        pending: asyncio.Task | None = None  # the agent call in progress; cancelled if the stream is closed
        logged = False  # whether the run's failure is in the log
        try:
            # --- SCOUT PHASE ---
            yield self._sse_event("scout", "starting", "🔍 Scout Agent activated — scanning market signals...")

            pending = asyncio.ensure_future(
                self._run_scout(product_id, product_category, product_name=product_name, run=run)
            )
            async for heartbeat in _heartbeats_while(pending):
                yield heartbeat
            signal = pending.result()

            yield self._agent_event(
                "scout",
                {
                    "competitor": signal.competitor_name,
                    "price_change": f"{signal.price_change_pct:+.1f}%",
                    "signal": signal.signal_type,
                    "confidence": signal.confidence,
                },
                simulated_inputs=run.simulated_inputs,
            )

            # --- ANALYST PHASE ---
            yield self._sse_event(
                "analyst", "starting", "📊 Analyst Agent activated — processing market intelligence..."
            )

            pending = asyncio.ensure_future(self._run_analyst(signal, run=run))
            async for heartbeat in _heartbeats_while(pending):
                yield heartbeat
            assessment = pending.result()

            yield self._agent_event(
                "analyst",
                {
                    "sentiment": f"{assessment.sentiment_score:+.2f} ({assessment.sentiment_label})",
                    "elasticity": assessment.demand_elasticity,
                    "risk": assessment.risk_level,
                    "direction": assessment.recommended_direction,
                    "max_safe_change": f"{assessment.max_safe_change_pct}%",
                },
                simulated_inputs=run.simulated_inputs,
            )

            # --- STRATEGIST PHASE ---
            yield self._sse_event(
                "strategist", "starting", "💰 Strategist Agent activated — computing optimal price..."
            )

            pending = asyncio.ensure_future(
                self._run_strategist(
                    signal, assessment, current_price, cost_basis, margin_floor_pct, product_id, run=run
                )
            )
            async for heartbeat in _heartbeats_while(pending):
                yield heartbeat
            decision = pending.result()

            yield self._agent_event(
                "strategist",
                {
                    "action": decision.action,
                    "price": f"${decision.current_price} → ${decision.recommended_price}",
                    "change": f"{decision.change_pct:+.1f}%",
                    "confidence": f"{decision.confidence_score:.0%}",
                    "reasoning": decision.reasoning[:200],  # the fixed notices come first, within 200
                },
                simulated_inputs=decision.simulated_inputs,
            )

            # --- SIMULATED WRITE --- (no chain, no explorer link: the transaction hash is made up)
            written = decision.action == "execute" and decision.tx_hash
            if written:
                yield self._sse_event(
                    "execution",
                    "complete",
                    json.dumps(
                        {
                            "write": SIMULATED_WRITE_MESSAGE,
                            "simulated_tx_hash": decision.tx_hash,
                            "simulated_at": decision.executed_at,
                        }
                    ),
                    is_complete=True,
                )

            # --- PIPELINE COMPLETE ---
            yield self._sse_event(
                "pipeline",
                "complete",
                PIPELINE_COMPLETE_WRITTEN if written else PIPELINE_COMPLETE_NOT_WRITTEN,
                is_complete=True,
            )

        except AgentResponseError as e:
            # Fail closed (BUG-326): the run ends here, with fixed text; the detail stays in the log.
            logger.warning("[AUTONOMOUS] Pipeline stopped: the %s agent's answer could not be used", e.agent)
            logged = True
            yield self._sse_event(
                "error",
                "failed",
                e.public_message,
                data={"failed_agent": e.agent, "reason": "unreadable_response"},
            )
        except Exception as exc:
            # Type, status code and place only, no traceback: a provider's error text can quote
            # the prompt.
            logger.error("[AUTONOMOUS] Pipeline error (%s) at %s", error_summary(exc), error_origin(exc))
            logged = True
            yield self._sse_event("error", "failed", PIPELINE_FAILED_MESSAGE)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()  # the client went away mid-call: stop the model call too
            elif pending is not None and not pending.cancelled():
                # Asked for here, because asyncio logs a failure nobody asked for ("Task exception
                # was never retrieved") with its text and its traceback.
                failure = pending.exception()
                if failure is not None and not logged:  # the client went away as the call failed
                    logger.error(
                        "[AUTONOMOUS] Pipeline error (%s) at %s, as the client left",
                        error_summary(failure),
                        error_origin(failure),
                    )

    # -----------------------------------------------------------------------
    # Model calls
    # -----------------------------------------------------------------------

    async def _generate(self, agent: str, contents, config):
        """Every model call of the pipeline goes through here, to services/ai_generator.py (BUG-358)."""
        return await self.ai.generate_content_with_config(
            contents=contents, config=config, purpose=f"autonomous.{agent}"
        )

    async def _answer_with_tools(
        self,
        agent: str,
        prompt: str,
        config,
        runnable: frozenset[str],
        run: _Run,
        calls_to_run: Callable[[object], list] = _function_calls_without_text,
        run_arguments: dict[str, dict] | None = None,
    ):
        """
        The model's answer to `prompt`, after running the functions it calls.

        `calls_to_run` picks the calls of an answer to run: for the Scout and the Analyst, the
        calls of an answer without text (an answer with text is their answer); for the Strategist,
        every call unless one is to write_price_to_chain (_strategist_calls_to_run). Each call
        to a function in `runnable` runs through handle_tool_call (simulated data, no side
        effects), with the model's arguments, except those `run_arguments` gives that function
        (the run's own numbers); a call to any other name is answered with an error, and nothing
        runs. The model's turn goes back unchanged (Gemini 3 needs its thought signatures, and the
        parts of the searches Google ran for it), then one user turn with the function responses,
        and the model is asked again. Stops at the first answer with no call to run; raises
        AgentResponseError after MAX_TOOL_ROUNDS rounds without one. Logs tool names and round
        counts only.
        """
        run_arguments = run_arguments or {}
        response = await self._generate(agent, prompt, config)
        conversation: list = []
        for round_number in range(1, MAX_TOOL_ROUNDS + 1):
            calls = calls_to_run(response)
            if not calls:
                return response
            logger.info(
                "[AUTONOMOUS] %s agent, tool round %d of %d: %s",
                agent.capitalize(),
                round_number,
                MAX_TOOL_ROUNDS,
                ", ".join(repr(call.name)[:80] for call in calls),
            )
            answers = [await self._run_tool(agent, call, runnable, run, run_arguments.get(call.name)) for call in calls]
            if not conversation:  # the prompt, as the first request sent it
                conversation = [types.Content(role="user", parts=[types.Part(text=prompt)])]
            # A new list each time: the turns sent with one request are not changed by the next.
            conversation = [*conversation, response.candidates[0].content, types.Content(role="user", parts=answers)]
            response = await self._generate(agent, conversation, config)
        if calls_to_run(response):
            raise _agent_error(agent, f"no answer after {MAX_TOOL_ROUNDS} tool rounds")
        return response

    @staticmethod
    async def _run_tool(agent: str, call, runnable: frozenset[str], run: _Run, given: dict | None = None):
        """
        The function response to one call: the handler's result, or {"error": ...}. The handler
        gets the call's arguments, with `given` in place of the model's for those it names. A
        result that says "simulated": True marks the run as resting on simulated data.
        """
        name = call.name
        if name not in runnable:
            logger.warning(
                "[AUTONOMOUS] %s agent called %s, which is not declared for it; nothing ran",
                agent.capitalize(),
                repr(name)[:80],
            )
            result = {"error": f"{name} is not a function this agent can call."}
        else:
            try:
                result = await handle_tool_call(name, {**dict(call.args or {}), **(given or {})})
            except Exception as error:
                logger.warning(
                    "[AUTONOMOUS] %s agent: tool %s failed (%s)", agent.capitalize(), name, type(error).__name__
                )
                result = {"error": f"{name} failed ({type(error).__name__})."}
            else:
                if isinstance(result, dict) and result.get("simulated") is True:
                    run.simulated_inputs = True
        return types.Part(function_response=types.FunctionResponse(id=call.id, name=name, response=result))

    # -----------------------------------------------------------------------
    # Individual Agent Runners
    # -----------------------------------------------------------------------

    async def _run_scout(
        self, product_id: str, product_category: str, product_name: str | None = None, run: _Run | None = None
    ) -> MarketSignal:
        """
        Scout Agent: Monitors markets, detects signals.
        Uses Google Search grounding + function calling.
        Thinking level: minimal (speed-optimized). gemini-3.6-flash documents minimal, low,
        medium and high; minimal is not supported on Gemini 4 models or gemini-3.8-flash.

        `product_category` may be empty: a store sync creates products without one. The prompt then
        says "not given" (it read "product category: ." until 2026-12-23), and `product_name`, a line
        of its own when there is one, is all that says what the product is: the id is only ours.
        `run`: the state of the run it is part of (a run of its own when not given).
        """
        run = run if run is not None else _Run()
        category = _product_text(product_category) or "not given"
        name = _product_text(product_name)
        name_line = f"Product name: {name}.\n" if name else ""
        system_prompt = """You are the Scout Agent in an autonomous pricing system.
Your job is to detect market signals — competitor price changes, new product launches,
sentiment shifts — using real-time data. You act WITHOUT human prompting.

When you detect a signal, use your tools to gather data, then return a structured
MarketSignal with your findings. Be precise with numbers. Speed matters."""

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=[SCOUT_FUNCTION_TOOLS, types.Tool(google_search=types.GoogleSearch())],
            # Without this flag the Gemini API answers 400 INVALID_ARGUMENT to a built-in tool (the
            # search) next to functions of ours (BUG-718). With it, an answer also carries the
            # searches Google ran, as toolCall and toolResponse parts, which go back with the model's
            # turn. No function calling mode is set: the API refuses AUTO here and defaults to
            # VALIDATED. The field needs google-genai 1.68.0 or newer.
            tool_config=types.ToolConfig(include_server_side_tool_invocations=True),
            max_output_tokens=SCOUT_MAX_TOKENS,
            thinking_config=types.ThinkingConfig(thinking_level="minimal"),
            response_mime_type="application/json",
            response_schema=_response_schema(MarketSignal, leave_out=frozenset({"raw_data"})),
            http_options=types.HttpOptions(timeout=SCOUT_TIMEOUT_MS),
        )

        response = await self._answer_with_tools(
            "scout",
            f"""Scan the market for product category: {category}.
{name_line}Product ID: {product_id}.
Detect any competitor price changes, new product launches, or sentiment shifts.
Return a structured MarketSignal.""",
            config,
            SCOUT_FUNCTION_NAMES,
            run,
        )

        # Parse structured response: an answer that cannot be used stops the run (BUG-062)
        return _parse_answer("scout", MarketSignal, response)

    async def _run_analyst(self, signal: MarketSignal, run: _Run | None = None) -> MarketAssessment:
        """
        Analyst Agent: Processes signals into actionable assessments.
        Uses sentiment analysis + elasticity modeling.
        Thinking level: medium (balanced reasoning).
        `run`: the state of the run it is part of (a run of its own when not given).
        """
        run = run if run is not None else _Run()
        system_prompt = """You are the Analyst Agent in an autonomous pricing system.
You receive MarketSignals from the Scout and produce a MarketAssessment.
Your job: analyze sentiment, calculate demand elasticity, assess risk,
and recommend a pricing direction. Be quantitative — numbers, not adjectives.
Every assessment must include risk factors and a maximum safe price change."""

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=[ANALYST_FUNCTION_TOOLS],
            max_output_tokens=ANALYST_MAX_TOKENS,
            thinking_config=types.ThinkingConfig(thinking_level="medium"),
            response_mime_type="application/json",
            response_schema=_response_schema(MarketAssessment),
            http_options=types.HttpOptions(timeout=ANALYST_TIMEOUT_MS),
        )

        response = await self._answer_with_tools(
            "analyst",
            f"""Analyze this market signal from the Scout Agent:

{signal.model_dump_json(indent=2)}

Produce a MarketAssessment with sentiment score, elasticity, risk level,
and recommended pricing direction. Use your tools to gather additional data.""",
            config,
            ANALYST_FUNCTION_NAMES,
            run,
        )

        # An answer that cannot be used stops the run: no assessment is made up in its place (BUG-326)
        return _parse_answer("analyst", MarketAssessment, response, check=_check_assessment)

    async def _run_strategist(
        self,
        signal: MarketSignal,
        assessment: MarketAssessment,
        current_price: float,
        cost_basis: float,
        margin_floor_pct: float,
        product_id: str,
        run: _Run | None = None,
    ) -> PricingDecision:
        """
        Strategist Agent: Decides, and writes the price (a simulated on-chain write) only when it
        calls write_price_to_chain itself and the call passes every check (_check_write).
        Thinking level: high (maximum reasoning depth).

        Its calculate_optimal_price runs in the same bounded tool loop as the Scout's and the
        Analyst's functions, with this run's own price, cost, margin and assessment (the numbers
        the prompt states and a write is checked against, whatever copies of them the model
        passes); a call to write_price_to_chain ends the loop and is never run as a tool. Without
        that call nothing is written (BUG-143): the decision is escalated for review (held when the
        Analyst recommends holding), at the current price. A refused call writes nothing and is
        escalated too. The reasoning starts with fixed notices: the decision rests on simulated
        data (when a function answered with simulated values), and what happened to the price; the
        model's own text follows.
        `run`: the state of the run it is part of (a run of its own when not given).
        """
        run = run if run is not None else _Run()
        system_prompt = """You are the Strategist Agent in an autonomous pricing system.
You receive a MarketSignal (from Scout) and a MarketAssessment (from Analyst).
Your job: calculate the optimal price, assess confidence, and EXECUTE the decision
by writing it to the blockchain. You do not ask for permission. You act.

Rules:
- Never set price below cost_basis + margin_floor
- Confidence must be > 0.7 to auto-execute; otherwise escalate
- Always explain your reasoning chain
- When you decide to execute, call write_price_to_chain"""

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=[STRATEGIST_FUNCTION_TOOLS],
            max_output_tokens=STRATEGIST_MAX_TOKENS,
            thinking_config=types.ThinkingConfig(thinking_level="high"),
            http_options=types.HttpOptions(timeout=STRATEGIST_TIMEOUT_MS),
        )

        # The minimum price and the allowed range: the ones the prompt states are the ones a write
        # is checked against.
        direction = assessment.recommended_direction
        floor = _minimum_price(cost_basis, margin_floor_pct)
        allowed = _allowed_range(current_price, direction, assessment.max_safe_change_pct, floor)

        prompt = f"""Make a pricing decision based on this intelligence:

SCOUT SIGNAL:
{signal.model_dump_json(indent=2)}

ANALYST ASSESSMENT:
{assessment.model_dump_json(indent=2)}

CONSTRAINTS:
- Current price: ${current_price}
- Cost basis: ${cost_basis}
- Margin floor: {margin_floor_pct}%
{_minimum_price_line(floor)}
{_allowed_range_line(allowed, direction)}

Calculate the optimal price. If confidence > 0.7, execute by calling
write_price_to_chain. Explain your full reasoning."""

        # calculate_optimal_price computes with these, not the model's copies: its price then lies
        # within the range above (it cut 12% whatever the range, and gave a fixed confidence).
        run_numbers = {
            "current_price": current_price,
            "cost_basis": cost_basis,
            "margin_floor_pct": margin_floor_pct,
            "assessment": {"recommended_direction": direction, "max_safe_change_pct": assessment.max_safe_change_pct},
        }
        response = await self._answer_with_tools(
            "strategist",
            prompt,
            config,
            STRATEGIST_TOOL_NAMES,
            run,
            calls_to_run=_strategist_calls_to_run,
            run_arguments={"calculate_optimal_price": run_numbers},
        )

        # Nothing to decide on, so the run stops: an answer that did not end normally (blocked,
        # cut off), or whose parts carry neither text nor a function call (no candidate, content
        # or parts; an empty or blank text, a thought signature alone).
        finish = _early_finish(response)
        if finish is not None:
            raise _agent_error("strategist", f"the answer ended early (finish reason {finish})")
        parts = _answer_parts(response)
        if not any(_has_text(part) or getattr(part, "function_call", None) for part in parts):
            raise _agent_error("strategist", "the answer has no text and no function call")
        reasoning_text = (response.text or "").strip()

        # Only the model's own write_price_to_chain call writes a price (BUG-143), and only when it
        # passes every check. The price is the one checked; the confidence the one written with it,
        # or, when nothing is written, the one the decision reports (_check_write).
        new_price = refusal = None
        confidence = signal.confidence
        write_calls = [
            part.function_call
            for part in parts
            if getattr(part, "function_call", None) and part.function_call.name == WRITE_FUNCTION
        ]
        if write_calls:
            new_price, confidence, refusal = _check_write(
                write_calls, current_price, assessment, floor, signal.confidence
            )
        else:
            logger.info("[AUTONOMOUS] Strategist did not call write_price_to_chain; nothing was written")

        tx_hash = executed_at = None
        if new_price is not None:
            result = await _handle_write_price_to_chain(
                {"product_id": product_id, "new_price": new_price, "confidence": confidence}
            )
            tx_hash = result.get("tx_hash")
            executed_at = result.get("executed_at")
            if tx_hash is None:  # nothing counts as written: the decision reports the Scout signal's confidence
                refusal = "the simulated on-chain write did not complete"
                confidence, executed_at = signal.confidence, None
        if refusal is not None:
            logger.warning(
                "[AUTONOMOUS] Strategist's write_price_to_chain call refused: %s; nothing was written", refusal
            )

        # The decision reports what was written. When nothing was, the price stays where it is: the
        # decision is escalated for review, unless the Analyst recommended holding and the model
        # asked for no write.
        executed = tx_hash is not None
        if executed:
            action, notice = "execute", _written_notice(new_price)
        elif refusal is not None:
            action, notice = "escalate", _refused_notice(refusal)
        elif direction != "hold":
            action, notice = "escalate", NOT_REQUESTED_NOTICE
        else:
            action, notice = "hold", HOLD_NOTICE
        decided_price = new_price if executed else current_price
        change_pct = round((decided_price - current_price) / current_price * 100, 2) if executed else 0.0
        # The impact figure is 0.8 times the price change, a fixed rule: it says so (it read
        # "Projected 9.6% volume increase...", as if forecast).
        if not executed:
            outcome, impact = f"The price stays at ${current_price}.", "No price change"
        elif change_pct < 0:
            outcome = f"Lowering the price {abs(change_pct):.1f}% to ${decided_price}"
            impact = f"{ILLUSTRATIVE_IMPACT}: volume may rise about {abs(change_pct) * 0.8:.1f}%, offsetting the lower margin"
        else:
            outcome = f"Raising the price {change_pct:.1f}% to ${decided_price}"
            impact = f"{ILLUSTRATIVE_IMPACT}: a higher margin per unit; volume may fall up to {change_pct * 0.8:.1f}%"
        if executed:
            outcome += (
                f", within the {assessment.max_safe_change_pct}% maximum safe change "
                f"and not below the ${floor:.2f} minimum price."
            )
        reasoning = reasoning_text[:500] or (
            f"Competitor {signal.competitor_name} changed price by {signal.price_change_pct:+.1f}%. "
            f"Sentiment is {assessment.sentiment_label} ({assessment.sentiment_score:+.2f}). "
            f"Elasticity coefficient {assessment.demand_elasticity}. {outcome}"
        )
        notices = [SIMULATED_DATA_NOTICE, notice] if run.simulated_inputs else [notice]

        return PricingDecision(
            recommended_price=decided_price,
            current_price=current_price,
            change_pct=change_pct,
            confidence_score=confidence,
            reasoning=" ".join([*notices, reasoning]),
            action=action,
            risk_acknowledgment="; ".join(assessment.risk_factors[:3]),
            expected_revenue_impact=impact,
            tx_hash=tx_hash,
            executed_at=executed_at,
            simulated_inputs=run.simulated_inputs,
        )

    # -----------------------------------------------------------------------
    # SSE Helpers
    # -----------------------------------------------------------------------

    @staticmethod
    def _sse_event(agent: str, phase: str, content: str, is_complete: bool = False, data: dict | None = None) -> str:
        """Format an SSE event for streaming to the frontend."""
        event = AgentStreamEvent(
            agent=agent,
            phase=phase,
            content=content,
            is_complete=is_complete,
            data=data,
        )
        return f"data: {event.model_dump_json()}\n\n"

    @classmethod
    def _agent_event(cls, agent: str, content: dict, *, simulated_inputs: bool) -> str:
        """An agent's "complete" event: its card's content, and whether the run rests on simulated data."""
        shown = {**content, "simulated_inputs": True} if simulated_inputs else content
        return cls._sse_event(
            agent, "complete", json.dumps(shown), is_complete=True, data={"simulated_inputs": simulated_inputs}
        )

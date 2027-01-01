"""
Golden requests of the autonomous pipeline's three agents.

For each agent (Scout, Analyst, Strategist) this records what the orchestrator asks the
model for on its first call: the contents (the prompt) and every argument of the
GenerateContentConfig it builds (system instruction, tools, thinking level, response
format and schema, request options). The SDK's config types are replaced by recorders,
so the values are compared exactly as the orchestrator built them, whichever copy of
google.genai (the real SDK or a test file's stand-in) the module was imported with. The
requests name the function tools only; the function declarations behind them (name,
description, parameters) are pinned by a golden of their own.

A prompt or a config may only change on purpose: each value that differs from the requests
of 2026-12-11 (before the work that made the pipeline fail closed) says why next to it.
The requests were recorded through the orchestrator's own Gemini client first, and through
services/ai_generator.py (BUG-358: the app's one AI entry point, injected here) since: the
same values both ways.
"""

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

import pytest

from services.ai_trend_analysis.autonomous_orchestrator import (
    AutonomousOrchestrator,
    MarketAssessment,
    MarketSignal,
)

# Changed on purpose (2026-12-31, BUG-719): it said "using real-time data". The Scout no longer searches
# with Google, and its functions are all it has.
SCOUT_SYSTEM = """You are the Scout Agent in an autonomous pricing system.
Your job is to detect market signals — competitor price changes, new product launches,
sentiment shifts — in the data your tools give you. You act WITHOUT human prompting.

Use your tools to gather data first, then return a structured MarketSignal with what
they gave you. Be precise with numbers. Speed matters."""

ANALYST_SYSTEM = """You are the Analyst Agent in an autonomous pricing system.
You receive MarketSignals from the Scout and produce a MarketAssessment.
Your job: analyze sentiment, calculate demand elasticity, assess risk,
and recommend a pricing direction. Be quantitative — numbers, not adjectives.
Every assessment must include risk factors and a maximum safe price change."""

STRATEGIST_SYSTEM = """You are the Strategist Agent in an autonomous pricing system.
You receive a MarketSignal (from Scout) and a MarketAssessment (from Analyst).
Your job: calculate the optimal price, assess confidence, and EXECUTE the decision
by writing it to the blockchain. You do not ask for permission. You act.

Rules:
- Never set price below cost_basis + margin_floor
- Confidence must be > 0.7 to auto-execute; otherwise escalate
- Always explain your reasoning chain
- When you decide to execute, call write_price_to_chain"""

SCOUT_CONTENTS = """Scan the market for product category: electronics.
Product ID: prod-1.
Detect any competitor price changes, new product launches, or sentiment shifts.
Return a structured MarketSignal."""

SIGNAL_JSON = """{
  "competitor_name": "X",
  "competitor_price": 80.0,
  "price_change_pct": -15.0,
  "signal_type": "price_drop",
  "product_category": "electronics",
  "source": "api",
  "confidence": 0.9,
  "raw_data": {},
  "timestamp": "2026-12-11T00:00:00+00:00"
}"""

ASSESSMENT_JSON = """{
  "sentiment_score": -0.42,
  "sentiment_label": "bearish",
  "demand_elasticity": -1.8,
  "risk_level": "medium",
  "risk_factors": [
    "Competitor undercut"
  ],
  "opportunity_score": 0.65,
  "market_context": "Bearish market",
  "recommended_direction": "decrease",
  "max_safe_change_pct": 15.0
}"""

ANALYST_CONTENTS = f"""Analyze this market signal from the Scout Agent:

{SIGNAL_JSON}

Produce a MarketAssessment with sentiment score, elasticity, risk level,
and recommended pricing direction. Use your tools to gather additional data."""

# Changed on purpose: the last two CONSTRAINTS lines. "Minimum price": the floor a write is checked
# against, rounded up to the cent. "Allowed new price": the range a write is checked against (the
# Analyst's maximum safe change in its direction, rounded to the cent toward the current price, and
# not below the minimum price); 99.99 lowered by 15% is 84.9915, so a write of 84.99 is refused.
STRATEGIST_CONTENTS = f"""Make a pricing decision based on this intelligence:

SCOUT SIGNAL:
{SIGNAL_JSON}

ANALYST ASSESSMENT:
{ASSESSMENT_JSON}

CONSTRAINTS:
- Current price: $99.99
- Cost basis: $45.0
- Margin floor: 20.0%
- Minimum price: $54.00
- Allowed new price: $85.00 to $99.99 (decrease only)

Calculate the optimal price. If confidence > 0.7, execute by calling
write_price_to_chain. Explain your full reasoning."""

SCOUT_SCHEMA = {
    "description": "Scout Agent output — structured market intelligence.",
    "properties": {
        "competitor_name": {
            "description": "Name of the competitor detected",
            "title": "Competitor Name",
            "type": "string",
        },
        "competitor_price": {
            "description": "Current competitor price in USD",
            "title": "Competitor Price",
            "type": "number",
        },
        "confidence": {
            "description": "Signal confidence score",
            "maximum": 1.0,
            "minimum": 0.0,
            "title": "Confidence",
            "type": "number",
        },
        "price_change_pct": {
            "description": "Percentage change from last known price",
            "title": "Price Change Pct",
            "type": "number",
        },
        "product_category": {
            "description": "Product category being monitored",
            "title": "Product Category",
            "type": "string",
        },
        # Changed on purpose: "raw_data" (a free-form dict, so additionalProperties: true) is left out.
        # google-genai refused the whole request before sending it to the Gemini Developer API.
        "signal_type": {
            "description": "Type: price_drop, price_increase, new_product, stockout",
            "title": "Signal Type",
            "type": "string",
        },
        # Changed on purpose (2026-12-31, BUG-719): it offered "google_search, api, scraper", none of them true.
        "source": {
            "description": "Where the data came from: the source that the function result names",
            "title": "Source",
            "type": "string",
        },
        "timestamp": {"title": "Timestamp", "type": "string"},
    },
    "required": [
        "competitor_name",
        "competitor_price",
        "price_change_pct",
        "signal_type",
        "product_category",
        "source",
        "confidence",
    ],
    "title": "MarketSignal",
    "type": "object",
}

ANALYST_SCHEMA = {
    "description": "Analyst Agent output — risk and opportunity assessment.",
    "properties": {
        "demand_elasticity": {
            "description": "Price sensitivity coefficient",
            "title": "Demand Elasticity",
            "type": "number",
        },
        "market_context": {
            "description": "Brief market narrative for the Strategist",
            "title": "Market Context",
            "type": "string",
        },
        "max_safe_change_pct": {
            "description": "Maximum safe price change percentage",
            "title": "Max Safe Change Pct",
            "type": "number",
        },
        "opportunity_score": {
            "description": "Opportunity to capture margin",
            "maximum": 1.0,
            "minimum": 0.0,
            "title": "Opportunity Score",
            "type": "number",
        },
        "recommended_direction": {
            "description": "increase, decrease, hold",
            "title": "Recommended Direction",
            "type": "string",
        },
        "risk_factors": {
            "description": "Identified risk factors",
            "items": {"type": "string"},
            "title": "Risk Factors",
            "type": "array",
        },
        "risk_level": {"description": "low, medium, high, critical", "title": "Risk Level", "type": "string"},
        "sentiment_label": {
            "description": "human-readable: bearish, neutral, bullish",
            "title": "Sentiment Label",
            "type": "string",
        },
        "sentiment_score": {
            "description": "Aggregated sentiment (-1 bearish to 1 bullish)",
            "maximum": 1.0,
            "minimum": -1.0,
            "title": "Sentiment Score",
            "type": "number",
        },
    },
    "required": [
        "sentiment_score",
        "sentiment_label",
        "demand_elasticity",
        "risk_level",
        "opportunity_score",
        "market_context",
        "recommended_direction",
        "max_safe_change_pct",
    ],
    "title": "MarketAssessment",
    "type": "object",
}

GOLDEN = {
    "scout": {
        "contents": SCOUT_CONTENTS,
        "config": {
            "GenerateContentConfig": {
                "system_instruction": SCOUT_SYSTEM,
                # Changed on purpose (2026-12-31, BUG-719): Google's search is gone, and the flag it needed.
                "tools": ["SCOUT_FUNCTION_TOOLS"],
                # Added on purpose, for each agent: what an answer may write, its thinking included (BUG-710).
                "max_output_tokens": 8_192,
                # Changed on purpose: back to "minimal", the Scout's original level (fast data gathering).
                # gemini-3.6-flash documents minimal, low, medium and high.
                "thinking_config": {"ThinkingConfig": {"thinking_level": "minimal"}},
                "response_mime_type": "application/json",
                "response_schema": SCOUT_SCHEMA,
                # Added on purpose: a per-request timeout (milliseconds), so a stuck call cannot hold the run.
                "http_options": {"HttpOptions": {"timeout": 120_000}},
            }
        },
    },
    "analyst": {
        "contents": ANALYST_CONTENTS,
        "config": {
            "GenerateContentConfig": {
                "system_instruction": ANALYST_SYSTEM,
                "tools": ["ANALYST_FUNCTION_TOOLS"],
                "max_output_tokens": 16_384,
                "thinking_config": {"ThinkingConfig": {"thinking_level": "medium"}},
                "response_mime_type": "application/json",
                "response_schema": ANALYST_SCHEMA,
                # Added on purpose: a per-request timeout (milliseconds), so a stuck call cannot hold the run.
                "http_options": {"HttpOptions": {"timeout": 120_000}},
            }
        },
    },
    "strategist": {
        "contents": STRATEGIST_CONTENTS,
        "config": {
            "GenerateContentConfig": {
                "system_instruction": STRATEGIST_SYSTEM,
                "tools": ["STRATEGIST_FUNCTION_TOOLS"],
                "max_output_tokens": 32_768,
                "thinking_config": {"ThinkingConfig": {"thinking_level": "high"}},
                # Added on purpose: a per-request timeout (milliseconds), so a stuck call cannot hold the run.
                "http_options": {"HttpOptions": {"timeout": 180_000}},
            }
        },
    },
}

# The function declarations behind SCOUT_FUNCTION_TOOLS, ANALYST_FUNCTION_TOOLS and
# STRATEGIST_FUNCTION_TOOLS, which the golden requests above name only. Names and descriptions are
# unchanged since 2026-12-11 (before the work that made the pipeline fail closed). Changed on
# purpose: every OBJECT parameter now has its properties (the Gemini API answers 400
# INVALID_ARGUMENT to an OBJECT schema without them): assess_risk's and calculate_optimal_price's
# signal (MarketSignal's fields, without raw_data and timestamp), calculate_optimal_price's
# assessment (MarketAssessment's fields; recommended_direction, which the handler reads, required),
# and the items of calculate_elasticity's price_history. Since 2026-12-15 write_price_to_chain's
# confidence has a description, the one description added: it says the scale, from 0 to 1.
_SIGNAL_PROPERTIES = {
    "competitor_name": {"type": "string", "description": "Name of the competitor"},
    "competitor_price": {"type": "number", "description": "Competitor price in USD"},
    "price_change_pct": {"type": "number", "description": "Percentage change from the last known price"},
    "signal_type": {"type": "string", "description": "price_drop, price_increase, new_product or stockout"},
    "product_category": {"type": "string", "description": "Product category"},
    "source": {"type": "string", "description": "Data source"},
    "confidence": {"type": "number", "description": "Signal confidence, 0 to 1"},
}
_ASSESSMENT_PROPERTIES = {
    "sentiment_score": {"type": "number", "description": "Sentiment, -1 (bearish) to 1 (bullish)"},
    "sentiment_label": {"type": "string", "description": "bearish, neutral or bullish"},
    "demand_elasticity": {"type": "number", "description": "Price sensitivity coefficient"},
    "risk_level": {"type": "string", "description": "low, medium, high or critical"},
    "risk_factors": {"type": "array", "items": {"type": "string"}, "description": "Identified risk factors"},
    "opportunity_score": {"type": "number", "description": "Opportunity to capture margin, 0 to 1"},
    "market_context": {"type": "string", "description": "Brief market narrative"},
    "recommended_direction": {"type": "string", "description": "increase, decrease or hold"},
    "max_safe_change_pct": {"type": "number", "description": "Maximum safe price change, in percent"},
}
SCOUT_DECLARATIONS = [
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
ANALYST_DECLARATIONS = [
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
                "signal": {
                    "type": "object",
                    "description": "The MarketSignal from Scout",
                    "properties": _SIGNAL_PROPERTIES,
                },
                "sentiment_score": {"type": "number"},
            },
            "required": ["signal", "sentiment_score"],
        },
    },
]
STRATEGIST_DECLARATIONS = [
    {
        "name": "calculate_optimal_price",
        "description": "Compute the optimal price given market assessment, costs, and constraints",
        "parameters": {
            "type": "object",
            "properties": {
                "current_price": {"type": "number"},
                "cost_basis": {"type": "number"},
                "margin_floor_pct": {"type": "number"},
                "assessment": {
                    "type": "object",
                    "description": "MarketAssessment from Analyst",
                    "properties": _ASSESSMENT_PROPERTIES,
                    "required": ["recommended_direction"],
                },
                "signal": {
                    "type": "object",
                    "description": "MarketSignal from Scout",
                    "properties": _SIGNAL_PROPERTIES,
                },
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
                # Changed on purpose (2026-12-15): the parameter says its scale. The write check
                # refuses a confidence that is not a number from 0 to 1, and nothing told the model
                # the scale (87 for 87% was refused).
                "confidence": {"type": "number", "description": "Your confidence in this price, from 0 to 1"},
            },
            "required": ["product_id", "new_price", "confidence"],
        },
    },
]

SIGNAL = {
    "competitor_name": "X",
    "competitor_price": 80.0,
    "price_change_pct": -15.0,
    "signal_type": "price_drop",
    "product_category": "electronics",
    "source": "api",
    "confidence": 0.9,
    "timestamp": "2026-12-11T00:00:00+00:00",
}
ASSESSMENT = json.loads(ASSESSMENT_JSON)
TOOL_CONSTANTS = ("SCOUT_FUNCTION_TOOLS", "ANALYST_FUNCTION_TOOLS", "STRATEGIST_FUNCTION_TOOLS")


@dataclass
class _Built:
    """An SDK type the orchestrator built: its name and the keyword arguments it was given."""

    kind: str
    kwargs: dict = field(default_factory=dict)


def _recorder(kind: str):
    def build(*args, **kwargs):
        assert not args, f"{kind} built with positional arguments"
        return _Built(kind, kwargs)

    return build


RECORDING_TYPES = SimpleNamespace(
    **{
        name: _recorder(name)
        for name in (
            "Content",
            "FunctionResponse",
            "GenerateContentConfig",
            "HttpOptions",
            "Part",
            "ThinkingConfig",
        )
    }
)


def _plain(value):
    """A recorded value as plain data: {kind: kwargs} for what the SDK types built."""
    if isinstance(value, _Built):
        return {value.kind: _plain(value.kwargs)}
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def _text_reply(text: str) -> SimpleNamespace:
    """A model answer made of one text part, shaped like google-genai's GenerateContentResponse."""
    part = SimpleNamespace(text=text, function_call=None, thought=None)
    content = SimpleNamespace(role="model", parts=[part])
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(content=content)], function_calls=None)


def _orchestrator_answering(replies: list) -> tuple[AutonomousOrchestrator, AsyncMock]:
    """An orchestrator whose model calls are answered by `replies`, in order; returns it and the call recorder."""
    from services.ai_generator import AIGeneratorService

    ai = create_autospec(AIGeneratorService, instance=True, name="ai_generator")  # its signatures
    ai.supports_gemini_config.return_value = True
    ai.generate_content_with_config.side_effect = replies
    return AutonomousOrchestrator(ai=ai), ai.generate_content_with_config


@pytest.fixture
def recorded_requests():
    """Run Scout, Analyst and Strategist once each; return what each one's first model call was given."""

    async def run() -> dict:
        orchestrator, generate = _orchestrator_answering(
            [
                _text_reply(json.dumps(SIGNAL)),
                _text_reply(json.dumps(ASSESSMENT)),
                _text_reply("Match the competitor."),
            ]
        )
        module_globals = AutonomousOrchestrator._run_scout.__globals__
        replaced = {"types": RECORDING_TYPES, **{name: name for name in TOOL_CONSTANTS}}
        with patch.dict(module_globals, replaced):
            signal = await orchestrator._run_scout("prod-1", "electronics")
            assessment = await orchestrator._run_analyst(signal)
            await orchestrator._run_strategist(
                signal, assessment, current_price=99.99, cost_basis=45.0, margin_floor_pct=20.0, product_id="prod-1"
            )
        calls = generate.await_args_list
        assert len(calls) == 3, "one model call per agent"
        return {
            agent: {"contents": call.kwargs["contents"], "config": _plain(call.kwargs["config"])}
            for agent, call in zip(("scout", "analyst", "strategist"), calls, strict=True)
        }

    return run


@pytest.mark.parametrize("agent", ["scout", "analyst", "strategist"])
async def test_first_request_matches_the_golden_request(recorded_requests, agent):
    requests = await recorded_requests()

    assert requests[agent]["contents"] == GOLDEN[agent]["contents"]
    assert requests[agent]["config"] == GOLDEN[agent]["config"]


@pytest.mark.parametrize(
    ("category", "name", "product_lines"),
    [
        # What a store sync creates: a product without a category. The first line read "product
        # category: .", and no line named the product (until 2026-12-23).
        pytest.param("", "The Complete Snowboard", ["not given", "The Complete Snowboard"], id="synced-from-a-store"),
        pytest.param("Snowboards", "The Complete Snowboard", ["Snowboards", "The Complete Snowboard"], id="both"),
        pytest.param("", None, ["not given"], id="neither"),
        pytest.param(" \t", " \n ", ["not given"], id="blank"),
        pytest.param(
            "Home\n goods", "Mug\r\n\u2028Blue,\t2 pcs", ["Home goods", "Mug Blue, 2 pcs"], id="one-line-each"
        ),
        pytest.param("c" * 201, "n" * 199 + " and more", ["c" * 200, "n" * 199], id="cut-to-200-characters"),
    ],
)
async def test_the_scouts_prompt_says_what_the_product_is(category, name, product_lines):
    orchestrator, generate = _orchestrator_answering([_text_reply(json.dumps(SIGNAL))])

    with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"types": RECORDING_TYPES}):
        await orchestrator._run_scout("prod-1", category, product_name=name)

    stated = [f"Scan the market for product category: {product_lines[0]}."]
    stated += [f"Product name: {line}." for line in product_lines[1:]]
    (call,) = generate.await_args_list
    assert call.kwargs["contents"].split("\n") == stated + SCOUT_CONTENTS.split("\n")[1:]


@pytest.mark.parametrize(
    ("constant", "golden"),
    [
        ("SCOUT_FUNCTION_DECLARATIONS", SCOUT_DECLARATIONS),
        ("ANALYST_FUNCTION_DECLARATIONS", ANALYST_DECLARATIONS),
        ("STRATEGIST_FUNCTION_DECLARATIONS", STRATEGIST_DECLARATIONS),
    ],
)
def test_function_declarations_match_the_golden_declarations(constant, golden):
    """A function's name, description or parameters may only change on purpose, as a prompt may."""
    assert AutonomousOrchestrator._run_scout.__globals__[constant] == golden


def _objects_without_properties(schema, path: str) -> list[str]:
    """The paths of object schemas without properties in `schema`, at any depth."""
    if not isinstance(schema, dict):
        return []
    found = [path] if schema.get("type") == "object" and not schema.get("properties") else []
    for name, sub_schema in (schema.get("properties") or {}).items():
        found += _objects_without_properties(sub_schema, f"{path}.{name}")
    return found + _objects_without_properties(schema.get("items"), f"{path}[]")


@pytest.mark.parametrize(
    "constant", ["SCOUT_FUNCTION_DECLARATIONS", "ANALYST_FUNCTION_DECLARATIONS", "STRATEGIST_FUNCTION_DECLARATIONS"]
)
def test_no_parameter_is_an_object_without_properties(constant):
    """The Gemini API answers 400 INVALID_ARGUMENT to an OBJECT schema with empty properties."""
    declarations = AutonomousOrchestrator._run_scout.__globals__[constant]

    assert [
        f"{declaration['name']}: {path}"
        for declaration in declarations
        for path in _objects_without_properties(declaration["parameters"], "parameters")
    ] == []


def test_golden_inputs_are_what_the_agents_exchange():
    """The JSON blocks in the golden prompts are the Scout's and Analyst's answers as the next agent sees them."""
    assert MarketSignal(**SIGNAL).model_dump_json(indent=2) == SIGNAL_JSON
    assert MarketAssessment(**ASSESSMENT).model_dump_json(indent=2) == ASSESSMENT_JSON

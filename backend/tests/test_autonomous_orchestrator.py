"""
Tests for services/ai_trend_analysis/autonomous_orchestrator.py

Covers:
- Pydantic schemas: MarketSignal, MarketAssessment, PricingDecision, AgentStreamEvent
- Enums: AgentPhase
- Tool execution handlers: all 7 handle_tool_call functions
- One AI entry point: every model call goes through services/ai_generator.py (BUG-358)
- AutonomousOrchestrator: _run_scout, _run_analyst, _run_strategist, _sse_event
- AutonomousOrchestrator: agent configs valid for gemini-3.6-flash (thinking levels, removed parameters)
- AutonomousOrchestrator: run_pipeline, run_pipeline_streaming
"""

import asyncio
import gc
import json
import logging
import re
import sys

# ── Import isolation ──────────────────────────────────────────────
# Stub google.genai to avoid API key requirement at import
import types as _types
from enum import StrEnum
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest
from pydantic import ValidationError

_google = _types.ModuleType("google")
_genai = _types.ModuleType("google.genai")
_genai.Client = MagicMock()
_genai_types = _types.ModuleType("google.genai.types")
_genai_types.Tool = MagicMock()
_genai_types.GoogleSearch = MagicMock()
_genai_types.GenerateContentConfig = MagicMock()
_genai_types.ThinkingConfig = MagicMock()
_genai_types.ToolConfig = MagicMock()
# Also used by the orchestrator: per-request timeouts, and the turns of a tool round. In a full
# run the orchestrator module may stay bound to this stand-in for the files collected after it.
_genai_types.HttpOptions = MagicMock()
_genai_types.Content = MagicMock()
_genai_types.Part = MagicMock()
_genai_types.FunctionResponse = MagicMock()
_google.genai = _genai
sys.modules["google"] = _google
sys.modules["google.genai"] = _genai
sys.modules["google.genai.types"] = _genai_types


for mod in ["db.session"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()


from services.ai_trend_analysis.autonomous_orchestrator import (
    AgentPhase,
    AgentResponseError,
    AgentStreamEvent,
    AutonomousOrchestrator,
    GeminiUnavailableError,
    MarketAssessment,
    MarketSignal,
    PricingDecision,
    _handle_analyze_sentiment,
    _handle_assess_risk,
    _handle_calculate_elasticity,
    _handle_calculate_optimal_price,
    _handle_detect_price_change,
    _handle_fetch_competitor_price,
    _handle_write_price_to_chain,
    error_origin,
    handle_tool_call,
)

# ==================================================================
# Helpers
# ==================================================================


def _all_keys(value) -> set:
    """Every key of every dict in a JSON-like value, at any depth."""
    if isinstance(value, dict):
        return set(value).union(*(_all_keys(item) for item in value.values()))
    if isinstance(value, list | tuple):
        return set().union(*(_all_keys(item) for item in value))
    return set()


def _recording_types(built: list) -> _types.SimpleNamespace:
    """Stand-ins for the SDK's config types: every GenerateContentConfig is appended to `built`, as the agent built it."""

    def generate_content_config(**kwargs):
        config = _types.SimpleNamespace(**kwargs)
        built.append(config)
        return config

    def record(**kwargs):
        return _types.SimpleNamespace(**kwargs)

    return _types.SimpleNamespace(
        Tool=MagicMock(name="Tool"),
        GoogleSearch=MagicMock(name="GoogleSearch"),
        GenerateContentConfig=generate_content_config,
        ThinkingConfig=record,
        ToolConfig=record,
        HttpOptions=record,
        Content=record,
        Part=record,
        FunctionResponse=record,
    )


def _fake_ai(replies: list | None = None) -> MagicMock:
    """
    A stand-in for the service of services/ai_generator.py, handed to the orchestrator
    (constructor injection), with its signatures: Gemini on google-genai, answering
    `replies` in order.
    """
    from services.ai_generator import AIGeneratorService

    ai = create_autospec(AIGeneratorService, instance=True, name="ai_generator")
    ai.supports_gemini_config.return_value = True
    ai.generate_content_with_config.side_effect = (
        AssertionError("no model answer was scripted") if replies is None else list(replies)
    )
    return ai


def _orchestrator_with_replies(replies: list) -> tuple:
    """An orchestrator whose model calls are answered by `replies`, in order; returns it and the model-call mock."""
    ai = _fake_ai(replies)
    return AutonomousOrchestrator(ai=ai), ai.generate_content_with_config


# What a merchant is shown when a run stops (BUG-326): fixed text, never what an exception says.
SCOUT_STOPPED = (
    "The Scout agent's answer could not be read, so the pipeline stopped before pricing. No price was changed."
)
ANALYST_STOPPED = (
    "The Analyst agent's answer could not be read, so the pipeline stopped before pricing. No price was changed."
)
STRATEGIST_STOPPED = (
    "The Strategist agent's answer could not be read, so the pipeline stopped without a pricing decision. "
    "No price was changed."
)
PIPELINE_FAILED = "The pipeline failed before completing. No price was changed."
# Where the failure of a stand-in model call came from, as its log line names it (error_origin): the
# orchestrator's own call, and the mock that raised it.
MODEL_CALL = r"ai_trend_analysis/autonomous_orchestrator\.py:\d+ in _generate, raised at unittest/mock\.py:\d+ in \w+"

# What the decision's reasoning starts with: fixed notices, then the model's own text.
SIMULATED_DATA = "Based on simulated demo data."
NOT_REQUESTED = (
    "Not executed: the Strategist did not request a price change. Review this recommendation before changing a price."
)
HOLD_NOTICE = "No price change: the Analyst recommended holding the price."
LAST_EVENT_WRITTEN = (
    "✅ Autonomous pipeline complete. The price change was a simulated on-chain write: no store price was changed."
)
LAST_EVENT_NOT_WRITTEN = "✅ Autonomous pipeline complete. No price was changed."


def _refused(reason: str) -> str:
    """The notice of a refused write_price_to_chain call: fixed words, never the model's text."""
    return f"Not executed: {reason}. Review this recommendation before changing a price."


def _written(price: float) -> str:
    """The notice of a write that was made: simulated, and no store price changed."""
    return f"Simulated on-chain write of ${price:.2f}: no store price was changed."


def _sse_events(events: list[str]) -> list[dict]:
    """The JSON of each `data:` event, in order (SSE comment lines are skipped, as a browser skips them)."""
    return [json.loads(event.removeprefix("data: ")) for event in events if event.startswith("data: ")]


def _assessment_answer(**overrides) -> str:
    """An Analyst answer as JSON text: a usable MarketAssessment, with `overrides` applied (NaN allowed)."""
    answer = {
        "sentiment_score": -0.5,
        "sentiment_label": "bearish",
        "demand_elasticity": -2.0,
        "risk_level": "high",
        "risk_factors": ["Competitor undercut"],
        "opportunity_score": 0.7,
        "market_context": "Context-7f3a",
        "recommended_direction": "decrease",
        "max_safe_change_pct": 12.0,
    }
    return json.dumps({**answer, **overrides})


# The Scout's answer as the model gives it: MarketSignal's fields, without raw_data (not asked for) or timestamp.
SCOUT_ANSWER = {
    "competitor_name": "X",
    "competitor_price": 80.0,
    "price_change_pct": -15.0,
    "signal_type": "price_drop",
    "product_category": "electronics",
    "source": "api",
    "confidence": 0.9,
}


# ==================================================================
# Enums
# ==================================================================


class TestAgentPhase:
    def test_scout(self):
        assert AgentPhase.SCOUT == "scout"

    def test_analyst(self):
        assert AgentPhase.ANALYST == "analyst"

    def test_strategist(self):
        assert AgentPhase.STRATEGIST == "strategist"

    def test_execution(self):
        assert AgentPhase.EXECUTION == "execution"

    def test_is_str_enum(self):
        assert isinstance(AgentPhase.SCOUT, str)


# ==================================================================
# Pydantic Schemas
# ==================================================================


class TestMarketSignal:
    def test_basic_creation(self):
        sig = MarketSignal(
            competitor_name="Amazon",
            competitor_price=89.99,
            price_change_pct=-15.0,
            signal_type="price_drop",
            product_category="electronics",
            source="google_search",
            confidence=0.85,
        )
        assert sig.competitor_name == "Amazon"
        assert sig.competitor_price == 89.99
        assert sig.confidence == 0.85

    def test_defaults(self):
        sig = MarketSignal(
            competitor_name="X",
            competitor_price=10.0,
            price_change_pct=0.0,
            signal_type="stable",
            product_category="toys",
            source="api",
            confidence=0.5,
        )
        assert sig.raw_data == {}
        assert sig.timestamp is not None

    def test_confidence_bounds(self):
        sig = MarketSignal(
            competitor_name="X",
            competitor_price=10.0,
            price_change_pct=0.0,
            signal_type="stable",
            product_category="toys",
            source="api",
            confidence=0.0,
        )
        assert sig.confidence == 0.0

    def test_json_serializable(self):
        sig = MarketSignal(
            competitor_name="Test",
            competitor_price=50.0,
            price_change_pct=-5.0,
            signal_type="price_drop",
            product_category="electronics",
            source="scraper",
            confidence=0.9,
        )
        data = json.loads(sig.model_dump_json())
        assert data["competitor_name"] == "Test"


class TestMarketAssessment:
    def test_basic_creation(self):
        a = MarketAssessment(
            sentiment_score=-0.42,
            sentiment_label="bearish",
            demand_elasticity=-1.8,
            risk_level="medium",
            opportunity_score=0.65,
            market_context="Market is bearish",
            recommended_direction="decrease",
            max_safe_change_pct=15.0,
        )
        assert a.sentiment_score == -0.42
        assert a.recommended_direction == "decrease"

    def test_defaults(self):
        a = MarketAssessment(
            sentiment_score=0.0,
            sentiment_label="neutral",
            demand_elasticity=-1.0,
            risk_level="low",
            opportunity_score=0.5,
            market_context="Stable",
            recommended_direction="hold",
            max_safe_change_pct=5.0,
        )
        assert a.risk_factors == []

    def test_json_serializable(self):
        a = MarketAssessment(
            sentiment_score=0.5,
            sentiment_label="bullish",
            demand_elasticity=-0.5,
            risk_level="low",
            opportunity_score=0.8,
            market_context="Strong demand",
            recommended_direction="increase",
            max_safe_change_pct=10.0,
        )
        data = json.loads(a.model_dump_json())
        assert data["sentiment_label"] == "bullish"


class TestPricingDecision:
    def test_basic_creation(self):
        d = PricingDecision(
            recommended_price=87.99,
            current_price=99.99,
            change_pct=-12.0,
            confidence_score=0.87,
            reasoning="Price drop needed",
            action="execute",
            risk_acknowledgment="Competitor undercut",
            expected_revenue_impact="9.6% volume increase",
        )
        assert d.recommended_price == 87.99
        assert d.action == "execute"

    def test_optional_defaults(self):
        d = PricingDecision(
            recommended_price=50.0,
            current_price=50.0,
            change_pct=0.0,
            confidence_score=0.5,
            reasoning="Hold",
            action="hold",
            risk_acknowledgment="None",
            expected_revenue_impact="None",
        )
        assert d.tx_hash is None
        assert d.executed_at is None
        assert d.simulated_inputs is False  # optional: a decision made elsewhere need not set it

    def test_the_transaction_fields_say_they_are_simulated(self):
        """The schema (and the API's OpenAPI document) described a real BNB Chain transaction."""
        fields = PricingDecision.model_fields
        for name in ("tx_hash", "executed_at", "simulated_inputs"):
            assert "simulated" in fields[name].description.lower()

    def test_with_tx_hash(self):
        d = PricingDecision(
            recommended_price=87.99,
            current_price=99.99,
            change_pct=-12.0,
            confidence_score=0.87,
            reasoning="Execute",
            action="execute",
            risk_acknowledgment="Known",
            expected_revenue_impact="Positive",
            tx_hash="0xabc123",
            executed_at="2026-02-08T12:00:00Z",
        )
        assert d.tx_hash == "0xabc123"


class TestAgentStreamEvent:
    def test_basic_creation(self):
        e = AgentStreamEvent(
            agent="scout",
            phase="starting",
            content="Scanning...",
        )
        assert e.agent == "scout"
        assert e.is_complete is False
        assert e.data is None
        assert e.timestamp is not None

    def test_complete_event(self):
        e = AgentStreamEvent(
            agent="strategist",
            phase="complete",
            content="Done",
            is_complete=True,
            data={"price": 87.99},
        )
        assert e.is_complete is True
        assert e.data["price"] == 87.99

    def test_json_serializable(self):
        e = AgentStreamEvent(agent="analyst", phase="starting", content="Analyzing")
        data = json.loads(e.model_dump_json())
        assert data["agent"] == "analyst"


# ==================================================================
# Tool Handlers
# ==================================================================


class TestHandleToolCall:
    @pytest.mark.asyncio
    async def test_unknown_tool(self):
        result = await handle_tool_call("nonexistent_tool", {})
        assert "error" in result
        assert "Unknown tool" in result["error"]

    @pytest.mark.asyncio
    async def test_dispatches_to_correct_handler(self):
        result = await handle_tool_call("fetch_competitor_price", {"product_category": "electronics"})
        assert "competitor_name" in result
        assert "current_price" in result


class TestFetchCompetitorPrice:
    @pytest.mark.asyncio
    async def test_returns_price_data(self):
        result = await _handle_fetch_competitor_price({"product_category": "electronics"})
        assert result["competitor_name"] == "CompetitorX"
        assert result["current_price"] == 89.99
        assert result["previous_price"] == 105.99
        assert "last_updated" in result

    @pytest.mark.asyncio
    async def test_uses_provided_category(self):
        result = await _handle_fetch_competitor_price({"product_category": "toys"})
        assert result["product"] == "toys"


class TestDetectPriceChange:
    @pytest.mark.asyncio
    async def test_price_drop(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 80.0,
                "last_known_price": 100.0,
                "product_id": "test",
            }
        )
        assert result["change_detected"] is True
        assert result["change_pct"] == -20.0
        assert result["signal_type"] == "price_drop"
        assert result["significance"] == "high"

    @pytest.mark.asyncio
    async def test_price_increase(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 110.0,
                "last_known_price": 100.0,
                "product_id": "test",
            }
        )
        assert result["change_detected"] is True
        assert result["signal_type"] == "price_increase"

    @pytest.mark.asyncio
    async def test_stable_price(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 100.0,
                "last_known_price": 100.0,
                "product_id": "test",
            }
        )
        assert result["change_detected"] is False
        assert result["signal_type"] == "stable"

    @pytest.mark.asyncio
    async def test_zero_last_known_price(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 50.0,
                "last_known_price": 0,
                "product_id": "test",
            }
        )
        assert result["change_pct"] == 0

    @pytest.mark.asyncio
    async def test_medium_significance(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 93.0,
                "last_known_price": 100.0,
                "product_id": "test",
            }
        )
        assert result["significance"] == "medium"

    @pytest.mark.asyncio
    async def test_low_significance(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 97.0,
                "last_known_price": 100.0,
                "product_id": "test",
            }
        )
        assert result["significance"] == "low"


class TestAnalyzeSentiment:
    @pytest.mark.asyncio
    async def test_returns_sentiment_data(self):
        result = await _handle_analyze_sentiment({"product_category": "electronics"})
        assert result["sentiment_score"] == -0.42
        assert result["sentiment_label"] == "bearish"
        assert "platforms" in result
        assert "top_keywords" in result

    @pytest.mark.asyncio
    async def test_default_timeframe(self):
        result = await _handle_analyze_sentiment({})
        assert result["timeframe_hours"] == 24

    @pytest.mark.asyncio
    async def test_custom_timeframe(self):
        result = await _handle_analyze_sentiment({"timeframe_hours": 48})
        assert result["timeframe_hours"] == 48


class TestCalculateElasticity:
    @pytest.mark.asyncio
    async def test_returns_elasticity_data(self):
        result = await _handle_calculate_elasticity({"product_id": "test"})
        assert result["elasticity_coefficient"] == -1.8
        assert result["interpretation"] == "elastic_demand"
        assert "optimal_range" in result


class TestAssessRisk:
    @pytest.mark.asyncio
    async def test_returns_risk_assessment(self):
        result = await _handle_assess_risk({"signal": {}, "sentiment_score": -0.5})
        assert result["risk_level"] == "medium"
        assert len(result["risk_factors"]) > 0
        assert "mitigation" in result


def _optimal_price_args(
    current_price=100.0, direction="decrease", max_safe_change_pct=15.0, cost_basis=45.0, margin_floor_pct=20.0
) -> dict:
    """calculate_optimal_price's arguments (the minimum price is 54.00 with the default cost and margin)."""
    return {
        "current_price": current_price,
        "cost_basis": cost_basis,
        "margin_floor_pct": margin_floor_pct,
        "assessment": {"recommended_direction": direction, "max_safe_change_pct": max_safe_change_pct},
        "signal": {},
    }


class TestCalculateOptimalPrice:
    """
    Simulated: 12% lower for a decrease, 5% higher for an increase, kept within the range a write
    may use (the Analyst's max safe change, the minimum price). It ignored both, and answered a
    fixed confidence of 0.87: the Strategist was pointed at prices its write check then refused.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("inputs", "optimal_price", "allowed_range"),
        [
            pytest.param({}, 88.0, {"min": 85.0, "max": 100.0}, id="decrease-by-12pct"),
            pytest.param({"max_safe_change_pct": 5.0}, 95.0, {"min": 95.0, "max": 100.0}, id="decrease-limited"),
            pytest.param({"current_price": 60.0}, 54.0, {"min": 54.0, "max": 60.0}, id="decrease-to-the-minimum"),
            pytest.param(
                {"direction": "increase", "max_safe_change_pct": 10.0},
                105.0,
                {"min": 100.0, "max": 110.0},
                id="increase-by-5pct",
            ),
            pytest.param(
                {"direction": "increase", "max_safe_change_pct": 2.0},
                102.0,
                {"min": 100.0, "max": 102.0},
                id="increase-limited",
            ),
            pytest.param(
                {"direction": "increase", "max_safe_change_pct": 20.0, "current_price": 50.0},
                54.0,
                {"min": 54.0, "max": 60.0},
                id="increase-to-the-minimum",
            ),
            pytest.param(
                {"current_price": 99.99}, 87.99, {"min": 85.0, "max": 99.99}, id="12pct-off-99.99-rounded-down"
            ),
        ],
    )
    async def test_the_price_lies_within_the_range_a_write_may_use(self, inputs, optimal_price, allowed_range):
        result = await _handle_calculate_optimal_price(_optimal_price_args(**inputs))

        assert result["optimal_price"] == optimal_price
        assert result["allowed_range"] == allowed_range
        assert result["minimum_price"] == 54.0
        current = inputs.get("current_price", 100.0)
        assert result["change_pct"] == round((optimal_price - current) / current * 100, 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "inputs",
        [
            pytest.param({"direction": "hold"}, id="hold"),
            pytest.param({"current_price": 54.0}, id="already-at-the-minimum-price"),
            pytest.param({"max_safe_change_pct": 0.0}, id="no-safe-change"),
            pytest.param({"cost_basis": None}, id="no-cost-basis"),
            pytest.param({"current_price": None}, id="no-current-price"),
            pytest.param({"max_safe_change_pct": "a lot"}, id="no-max-safe-change"),
            pytest.param({"direction": "sideways"}, id="no-direction"),
        ],
    )
    async def test_no_price_when_no_change_is_allowed(self, inputs):
        result = await _handle_calculate_optimal_price(_optimal_price_args(**inputs))

        assert (result["optimal_price"], result["change_pct"], result["allowed_range"]) == (None, 0.0, None)
        assert result["simulated"] is True

    @pytest.mark.asyncio
    async def test_it_gives_no_confidence(self):
        """The confidence a write needs is the Strategist's own: a fixed 0.87 here cleared its half of the rule."""
        result = await _handle_calculate_optimal_price(_optimal_price_args())

        assert "confidence" not in result


class TestWritePriceToChain:
    @pytest.mark.asyncio
    async def test_returns_tx_data(self):
        result = await _handle_write_price_to_chain(
            {
                "product_id": "test",
                "new_price": 87.99,
                "confidence": 0.87,
            }
        )
        assert result["success"] is True
        assert result["tx_hash"].startswith("0x")
        assert "block_number" in result
        assert "executed_at" in result

    @pytest.mark.asyncio
    async def test_the_simulated_write_says_so_and_links_to_no_explorer(self):
        """Nothing reaches a chain: the result says it is simulated, and no bscscan link points at a made-up hash."""
        result = await _handle_write_price_to_chain({"product_id": "test", "new_price": 87.99, "confidence": 0.87})

        assert result["simulated"] is True
        assert "explorer_url" not in result
        assert "bscscan" not in json.dumps(result)


# ==================================================================
# AutonomousOrchestrator
# ==================================================================


class TestOneAIEntryPoint:
    """
    BUG-358: every model call goes through services/ai_generator.py, the app's one AI entry
    point (generate_content_with_config). The orchestrator builds no Gemini client of its own.
    (BUG-221 still holds: nothing is built when the module is imported.)
    """

    ORCHESTRATOR_SOURCE = Path(__file__).resolve().parents[1] / "services/ai_trend_analysis/autonomous_orchestrator.py"

    def test_the_module_has_no_gemini_client_of_its_own(self):
        module_globals = AutonomousOrchestrator._run_scout.__globals__

        assert not {"genai", "_client", "_get_client", "GEMINI_MODEL"} & set(module_globals)
        source = self.ORCHESTRATOR_SOURCE.read_text(encoding="utf-8")
        for call in ("genai.Client(", ".models.generate_content(", "from google import genai"):
            assert call not in source

    def test_by_default_it_uses_the_service_of_services_ai_generator(self):
        service = _fake_ai()
        with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"ai_generator": service}):
            orch = AutonomousOrchestrator()  # the default: services.ai_generator.ai_generator

        assert orch.ai is service
        assert orch._reasoning_log == []

    def test_an_injected_service_is_used(self):
        service = _fake_ai()

        assert AutonomousOrchestrator(ai=service).ai is service

    @pytest.mark.parametrize("injected", [True, False])
    def test_without_gemini_on_google_genai_it_cannot_be_built(self, injected):
        """No GEMINI_API_KEY: GeminiUnavailableError, which the route answers with its 503."""
        service = _fake_ai()
        service.supports_gemini_config.return_value = False

        with (
            patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"ai_generator": service}),
            pytest.raises(GeminiUnavailableError),
        ):
            AutonomousOrchestrator(ai=service) if injected else AutonomousOrchestrator()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent", ["scout", "analyst", "strategist"])
    async def test_each_agent_calls_the_entry_point_with_its_purpose_and_no_model_of_its_own(self, agent):
        """No model is passed: the model of services/ai_generator.py (GEMINI_MODEL) applies."""
        replies = {
            "scout": _text_only_response(json.dumps(SCOUT_ANSWER)),
            "analyst": _text_only_response(_assessment_answer()),
            "strategist": _text_only_response("Hold."),
        }
        orch, generate = _orchestrator_with_replies([replies[agent]])

        if agent == "scout":
            await orch._run_scout("prod-1", "electronics")
        elif agent == "analyst":
            await orch._run_analyst(_price_drop_signal(0.8))
        else:
            await orch._run_strategist(_price_drop_signal(0.5), _decrease_assessment(15.0), 99.99, 45.0, 20.0, "p")

        (call,) = generate.await_args_list
        assert call.args == ()
        assert set(call.kwargs) == {"contents", "config", "purpose"}
        assert call.kwargs["purpose"] == f"autonomous.{agent}"
        assert isinstance(call.kwargs["contents"], str)


class TestSSEEvent:
    def test_format(self):
        result = AutonomousOrchestrator._sse_event("scout", "starting", "Scanning...")
        assert result.startswith("data: ")
        assert result.endswith("\n\n")
        parsed = json.loads(result.replace("data: ", "").strip())
        assert parsed["agent"] == "scout"
        assert parsed["phase"] == "starting"
        assert parsed["content"] == "Scanning..."
        assert parsed["is_complete"] is False

    def test_complete_event(self):
        result = AutonomousOrchestrator._sse_event("analyst", "complete", "Done", is_complete=True)
        parsed = json.loads(result.replace("data: ", "").strip())
        assert parsed["is_complete"] is True


class TestRunScout:
    @pytest.mark.asyncio
    async def test_returns_market_signal(self):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        mock_response = MagicMock()
        mock_response.text = json.dumps(
            {
                "competitor_name": "TestComp",
                "competitor_price": 79.99,
                "price_change_pct": -10.0,
                "signal_type": "price_drop",
                "product_category": "electronics",
                "source": "google_search",
                "confidence": 0.9,
            }
        )
        orch.ai.generate_content_with_config = AsyncMock(return_value=mock_response)

        result = await orch._run_scout("prod-1", "electronics")
        assert isinstance(result, MarketSignal)
        assert result.competitor_name == "TestComp"
        assert result.confidence == 0.9

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response_text",
        [
            pytest.param("not valid json", id="invalid-json"),
            pytest.param('{"competitor_name": "TestComp"}', id="incomplete-signal"),
        ],
    )
    async def test_raises_on_parse_error(self, response_text):
        """BUG-062: an unusable Scout response is an error, never a made-up MarketSignal."""
        orch = AutonomousOrchestrator(ai=_fake_ai())
        mock_response = MagicMock()
        mock_response.text = response_text
        orch.ai.generate_content_with_config = AsyncMock(return_value=mock_response)

        with pytest.raises(RuntimeError, match="Scout agent produced unparseable response") as raised:
            await orch._run_scout("prod-1", "electronics")

        # BUG-326: the error says which agent failed and carries fixed text for the merchant.
        assert isinstance(raised.value, AgentResponseError)
        assert raised.value.agent == "scout"
        assert raised.value.public_message == SCOUT_STOPPED
        assert "TestComp" not in str(raised.value)  # what was wrong, never the answer itself


class TestRunAnalyst:
    @pytest.mark.asyncio
    async def test_returns_market_assessment(self):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        mock_response = MagicMock()
        mock_response.text = json.dumps(
            {
                "sentiment_score": -0.5,
                "sentiment_label": "bearish",
                "demand_elasticity": -2.0,
                "risk_level": "high",
                "risk_factors": ["Competitor undercut"],
                "opportunity_score": 0.7,
                "market_context": "Bearish",
                "recommended_direction": "decrease",
                "max_safe_change_pct": 12.0,
            }
        )
        orch.ai.generate_content_with_config = AsyncMock(return_value=mock_response)

        signal = MarketSignal(
            competitor_name="X",
            competitor_price=80.0,
            price_change_pct=-10.0,
            signal_type="price_drop",
            product_category="electronics",
            source="api",
            confidence=0.8,
        )
        result = await orch._run_analyst(signal)
        assert isinstance(result, MarketAssessment)
        assert result.sentiment_score == -0.5
        assert result.recommended_direction == "decrease"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param("bad json", id="invalid-json"),
            pytest.param(json.dumps({"sentiment_score": -0.5, "market_context": "Context-7f3a"}), id="incomplete"),
            pytest.param(_assessment_answer(sentiment_score=3.0), id="sentiment-out-of-range"),
            pytest.param(_assessment_answer(recommended_direction="lower"), id="direction-lower"),
            pytest.param(_assessment_answer(recommended_direction=""), id="direction-empty"),
            pytest.param(_assessment_answer(max_safe_change_pct=-15), id="max-change-negative"),
            pytest.param(_assessment_answer(max_safe_change_pct=150), id="max-change-over-100"),
            pytest.param(_assessment_answer(max_safe_change_pct=100), id="decrease-by-100"),
            pytest.param(_assessment_answer(max_safe_change_pct=float("nan")), id="max-change-nan"),
            pytest.param(_assessment_answer(max_safe_change_pct=float("inf")), id="max-change-infinite"),
            pytest.param(None, id="no-text"),
        ],
    )
    async def test_raises_on_unusable_response(self, answer):
        """BUG-326: an unusable Analyst answer stops the run; no bearish assessment is made up in its place."""
        orch, _generate = _orchestrator_with_replies([_text_only_response(answer)])

        with pytest.raises(AgentResponseError, match="Analyst agent produced unparseable response") as raised:
            await orch._run_analyst(_price_drop_signal(confidence=0.8))

        assert raised.value.agent == "analyst"
        assert raised.value.public_message == ANALYST_STOPPED
        assert "Context-7f3a" not in str(raised.value)  # what was wrong, never the answer itself

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("direction", "max_safe_change_pct", "expected_direction"),
        [
            pytest.param("Decrease ", 15.0, "decrease", id="decrease-normalised"),
            pytest.param("HOLD", 0.0, "hold", id="hold-no-change"),
            pytest.param("increase", 100.0, "increase", id="increase-by-100"),
            pytest.param("decrease", 99.0, "decrease", id="decrease-by-99"),
        ],
    )
    async def test_accepts_and_normalises_a_usable_answer(self, direction, max_safe_change_pct, expected_direction):
        answer = _assessment_answer(recommended_direction=direction, max_safe_change_pct=max_safe_change_pct)
        orch, _generate = _orchestrator_with_replies([_text_only_response(answer)])

        result = await orch._run_analyst(_price_drop_signal(confidence=0.8))

        assert result.recommended_direction == expected_direction
        assert result.max_safe_change_pct == max_safe_change_pct


def _text_only_response(text: str) -> _types.SimpleNamespace:
    """A model answer of one text part and no function call, shaped like google-genai's GenerateContentResponse."""
    part = _types.SimpleNamespace(text=text, function_call=None, thought=None)
    content = _types.SimpleNamespace(role="model", parts=[part])
    return _types.SimpleNamespace(text=text, candidates=[_types.SimpleNamespace(content=content)], function_calls=None)


def _price_drop_signal(confidence: float) -> MarketSignal:
    return MarketSignal(
        competitor_name="X",
        competitor_price=80.0,
        price_change_pct=-15.0,
        signal_type="price_drop",
        product_category="electronics",
        source="api",
        confidence=confidence,
    )


def _decrease_assessment(max_safe_change_pct: float) -> MarketAssessment:
    return MarketAssessment(
        sentiment_score=-0.42,
        sentiment_label="bearish",
        demand_elasticity=-1.8,
        risk_level="medium",
        risk_factors=["Competitor undercut"],
        opportunity_score=0.65,
        market_context="Bearish market",
        recommended_direction="decrease",
        max_safe_change_pct=max_safe_change_pct,
    )


class TestRunStrategist:
    @pytest.mark.asyncio
    async def test_returns_pricing_decision(self):
        """
        A text answer is a recommendation, not a price change: nothing is written and the run is
        escalated (the BUG-143 fallback used to write the max safe change here: action execute).
        """
        orch = AutonomousOrchestrator(ai=_fake_ai())
        # An answer as Gemini gives it: one candidate whose content has a text part (it used to
        # be a text with no candidate at all, which google-genai never returns: its .text is None then).
        orch.ai.generate_content_with_config = AsyncMock(
            return_value=_text_only_response("Recommending 12% decrease based on market analysis")
        )

        signal = MarketSignal(
            competitor_name="X",
            competitor_price=80.0,
            price_change_pct=-15.0,
            signal_type="price_drop",
            product_category="electronics",
            source="api",
            confidence=0.85,
        )
        assessment = MarketAssessment(
            sentiment_score=-0.42,
            sentiment_label="bearish",
            demand_elasticity=-1.8,
            risk_level="medium",
            risk_factors=["Competitor undercut"],
            opportunity_score=0.65,
            market_context="Bearish market",
            recommended_direction="decrease",
            max_safe_change_pct=15.0,
        )

        result = await orch._run_strategist(
            signal,
            assessment,
            current_price=99.99,
            cost_basis=45.0,
            margin_floor_pct=20.0,
            product_id="prod-1",
        )
        assert isinstance(result, PricingDecision)
        assert result.recommended_price == result.current_price == 99.99
        assert result.action == "escalate"
        assert result.tx_hash is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("direction", ["decrease", "increase"])
    async def test_no_write_without_the_strategists_own_write_call(self, direction):
        """
        BUG-143: the model called nothing, so nothing is written, whatever the Scout's confidence.
        (The fallback wrote the bound in the recommended direction whenever the Scout's confidence
        was above 0.7: 85.00 here for a decrease, 114.98 for an increase.)
        """
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch.ai.generate_content_with_config = AsyncMock(return_value=_text_only_response("Change advised"))
        assessment = _decrease_assessment(max_safe_change_pct=15.0).model_copy(
            update={"recommended_direction": direction}
        )

        with patch(
            "services.ai_trend_analysis.autonomous_orchestrator._handle_write_price_to_chain",
            new_callable=AsyncMock,
            return_value={"tx_hash": "0xabc", "executed_at": "2026-02-08T12:00:00Z"},
        ) as write_price:
            result = await orch._run_strategist(
                _price_drop_signal(confidence=0.95),
                assessment,
                current_price=99.99,
                cost_basis=45.0,
                margin_floor_pct=20.0,
                product_id="prod-1",
            )

        write_price.assert_not_awaited()
        assert (result.action, result.recommended_price, result.change_pct) == ("escalate", 99.99, 0.0)
        assert (result.tx_hash, result.executed_at) == (None, None)
        assert result.confidence_score == 0.95
        assert result.reasoning == f"{NOT_REQUESTED} Change advised"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("signal_confidence", [0.5, 0.7])
    async def test_low_confidence_signal_not_executed(self, signal_confidence):
        """BUG-143: without a write_price_to_chain call nothing is written; the run is escalated for review."""
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch.ai.generate_content_with_config = AsyncMock(return_value=_text_only_response("Not confident"))

        with patch(
            "services.ai_trend_analysis.autonomous_orchestrator._handle_write_price_to_chain",
            new_callable=AsyncMock,
            return_value={"tx_hash": "0xabc", "executed_at": "2026-02-08T12:00:00Z"},
        ) as write_price:
            result = await orch._run_strategist(
                _price_drop_signal(confidence=signal_confidence),
                _decrease_assessment(max_safe_change_pct=15.0),
                current_price=99.99,
                cost_basis=45.0,
                margin_floor_pct=20.0,
                product_id="prod-1",
            )

        write_price.assert_not_awaited()
        assert result.action == "escalate"
        assert result.tx_hash is None
        assert result.executed_at is None

    @pytest.mark.asyncio
    async def test_hold_direction_no_execution(self):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch.ai.generate_content_with_config = AsyncMock(return_value=_text_only_response("Holding price steady"))

        signal = MarketSignal(
            competitor_name="X",
            competitor_price=100.0,
            price_change_pct=0.0,
            signal_type="stable",
            product_category="electronics",
            source="api",
            confidence=0.9,  # above the execution threshold: only the hold direction stops this one
        )
        assessment = MarketAssessment(
            sentiment_score=0.0,
            sentiment_label="neutral",
            demand_elasticity=-1.0,
            risk_level="low",
            risk_factors=[],
            opportunity_score=0.3,
            market_context="Stable",
            recommended_direction="hold",
            max_safe_change_pct=5.0,
        )

        result = await orch._run_strategist(
            signal,
            assessment,
            current_price=99.99,
            cost_basis=45.0,
            margin_floor_pct=20.0,
            product_id="prod-1",
        )
        assert result.action == "hold"
        assert result.change_pct == 0.0
        assert result.reasoning == f"{HOLD_NOTICE} Holding price steady"

    @pytest.mark.asyncio
    async def test_function_call_execution(self):
        """When Gemini makes a write_price_to_chain function call."""
        orch = AutonomousOrchestrator(ai=_fake_ai())

        # Build mock response with function call
        fc_part = MagicMock()
        fc_part.function_call = MagicMock()
        fc_part.function_call.name = "write_price_to_chain"
        fc_part.function_call.args = {
            "product_id": "prod-1",
            "new_price": 87.99,
            "confidence": 0.87,
        }

        text_part = MagicMock()
        text_part.function_call = None
        text_part.text = "Executing price change"

        mock_response = MagicMock()
        mock_response.text = "Executing price change"
        candidate = MagicMock()
        candidate.content.parts = [text_part, fc_part]
        candidate.finish_reason = "STOP"  # the answer ended normally, as a function call does
        mock_response.candidates = [candidate]

        orch.ai.generate_content_with_config = AsyncMock(return_value=mock_response)

        signal = MarketSignal(
            competitor_name="X",
            competitor_price=80.0,
            price_change_pct=-15.0,
            signal_type="price_drop",
            product_category="electronics",
            source="api",
            confidence=0.85,
        )
        assessment = MarketAssessment(
            sentiment_score=-0.42,
            sentiment_label="bearish",
            demand_elasticity=-1.8,
            risk_level="medium",
            risk_factors=["Undercut"],
            opportunity_score=0.65,
            market_context="Bearish",
            recommended_direction="decrease",
            max_safe_change_pct=15.0,
        )

        result = await orch._run_strategist(
            signal,
            assessment,
            current_price=99.99,
            cost_basis=45.0,
            margin_floor_pct=20.0,
            product_id="prod-1",
        )
        assert result.tx_hash is not None
        assert result.action == "execute"


def _write_call_response(**args) -> _types.SimpleNamespace:
    """A Strategist answer that explains itself, then calls write_price_to_chain with `args`."""
    call = _types.SimpleNamespace(name="write_price_to_chain", args=args, id=None)
    parts = [
        _types.SimpleNamespace(text="Executing the decision.", function_call=None, thought=None),
        _types.SimpleNamespace(text=None, function_call=call, thought=None),
    ]
    content = _types.SimpleNamespace(role="model", parts=parts)
    return _types.SimpleNamespace(
        text="Executing the decision.", candidates=[_types.SimpleNamespace(content=content)], function_calls=[call]
    )


_MISSING = object()  # an argument the model's call leaves out


async def _strategist_run(
    reply,
    *,
    direction: str = "decrease",
    max_safe_change_pct: float = 15.0,
    current_price: float = 99.99,
    cost_basis: float = 45.0,
    margin_floor_pct: float = 20.0,
    signal_confidence: float = 0.9,
) -> tuple[PricingDecision, AsyncMock]:
    """One Strategist run answered by `reply`; returns the decision and the (simulated) chain write, spied on."""
    orch, _generate = _orchestrator_with_replies([reply])
    write_price = AsyncMock(return_value={"tx_hash": "0xabc", "executed_at": "2026-12-11T00:00:00Z"})
    assessment = _decrease_assessment(max_safe_change_pct).model_copy(update={"recommended_direction": direction})

    with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"_handle_write_price_to_chain": write_price}):
        decision = await orch._run_strategist(
            _price_drop_signal(confidence=signal_confidence),
            assessment,
            current_price=current_price,
            cost_basis=cost_basis,
            margin_floor_pct=margin_floor_pct,
            product_id="prod-1",
        )
    return decision, write_price


def _no_content(**content) -> _types.SimpleNamespace:
    return _types.SimpleNamespace(text=None, **content)


class _FinishReason(StrEnum):
    """A stand-in for google-genai's FinishReason, a str enum (tests/test_autonomous_sdk_wire.py uses the real one)."""

    STOP = "STOP"
    MAX_TOKENS = "MAX_TOKENS"
    SAFETY = "SAFETY"
    OTHER = "OTHER"
    MALFORMED_FUNCTION_CALL = "MALFORMED_FUNCTION_CALL"
    TOO_MANY_TOOL_CALLS = "TOO_MANY_TOOL_CALLS"


def _answer_of(*parts, text: str | None = None, finish_reason=_FinishReason.STOP) -> _types.SimpleNamespace:
    """A model answer made of `parts` that ended with `finish_reason`; `text` is what google-genai's .text gives."""
    content = _types.SimpleNamespace(role="model", parts=list(parts))
    return _types.SimpleNamespace(
        text=text, candidates=[_types.SimpleNamespace(content=content, finish_reason=finish_reason)]
    )


# Parts as google-genai gives them: an empty text, a thought signature alone, a thought, reasoning, a write.
_EMPTY_TEXT = _types.SimpleNamespace(text="", function_call=None, thought=None)
_BLANK_TEXT = _types.SimpleNamespace(text=" ", function_call=None, thought=None)
_NEWLINE = _types.SimpleNamespace(text="\n", function_call=None, thought=None)
_NEWLINE_WITH_SIGNATURE = _types.SimpleNamespace(text="\n", function_call=None, thought=None, thought_signature=b"sig")
_WHITESPACE = _types.SimpleNamespace(text=" \t\r\n ", function_call=None, thought=None)
_SIGNATURE_ALONE = _types.SimpleNamespace(text=None, function_call=None, thought=None, thought_signature=b"sig")
_THOUGHT_ALONE = _types.SimpleNamespace(text="Weighing the competitor's move.", function_call=None, thought=True)
_REASONING = _types.SimpleNamespace(text="Lower the price to stay competitive.", function_call=None, thought=None)
_WRITE = _types.SimpleNamespace(
    text=None,
    thought=None,
    function_call=_types.SimpleNamespace(
        name="write_price_to_chain", args={"product_id": "prod-1", "new_price": 87.99, "confidence": 0.9}, id=None
    ),
)


class TestStrategistEmptyAnswer:
    """An answer with nothing in it stops the run (it used to crash with a TypeError, or price anyway)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply",
        [
            pytest.param(_no_content(candidates=[]), id="no-candidates"),
            pytest.param(_no_content(candidates=None), id="candidates-none"),
            pytest.param(_no_content(candidates=[_types.SimpleNamespace(content=None)]), id="no-content"),
            pytest.param(
                _no_content(
                    candidates=[_types.SimpleNamespace(content=_types.SimpleNamespace(role="model", parts=None))]
                ),
                id="parts-none",
            ),
            pytest.param(
                _no_content(
                    candidates=[_types.SimpleNamespace(content=_types.SimpleNamespace(role="model", parts=[]))]
                ),
                id="no-parts",
            ),
        ],
    )
    async def test_an_empty_answer_stops_the_run_and_writes_nothing(self, reply):
        with pytest.raises(AgentResponseError, match="Strategist agent produced unparseable response") as raised:
            await _strategist_run(reply)

        assert raised.value.agent == "strategist"
        assert raised.value.public_message == STRATEGIST_STOPPED

    @pytest.mark.asyncio
    async def test_the_chain_write_is_never_reached(self):
        write_price = AsyncMock()
        orch, _generate = _orchestrator_with_replies([_no_content(candidates=[])])

        with (
            patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"_handle_write_price_to_chain": write_price}),
            pytest.raises(AgentResponseError),
        ):
            await orch._run_strategist(_price_drop_signal(0.9), _decrease_assessment(15.0), 99.99, 45.0, 20.0, "p")

        write_price.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_empty_answer_ends_the_stream_with_a_fixed_error(self):
        orch, _generate = _orchestrator_with_replies(
            [
                _text_only_response(json.dumps(SCOUT_ANSWER)),
                _text_only_response(_assessment_answer()),
                _no_content(candidates=[]),
            ]
        )

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert [event["agent"] for event in events] == ["scout", "scout", "analyst", "analyst", "strategist", "error"]
        assert events[-1]["content"] == STRATEGIST_STOPPED
        assert events[-1]["data"] == {"failed_agent": "strategist", "reason": "unreadable_response"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply",
        [
            pytest.param(_answer_of(_EMPTY_TEXT, text=""), id="an-empty-text"),
            # Whitespace is not an answer: " " and "\n" used to count as text and reach the BUG-143 fallback.
            pytest.param(_answer_of(_BLANK_TEXT, text=" "), id="a-blank-text"),
            pytest.param(_answer_of(_NEWLINE, text="\n"), id="a-newline"),
            pytest.param(_answer_of(_NEWLINE_WITH_SIGNATURE, text="\n"), id="a-newline-with-a-thought-signature"),
            pytest.param(_answer_of(_WHITESPACE, _BLANK_TEXT, text=" \t\r\n  "), id="whitespace-parts"),
            pytest.param(_answer_of(_SIGNATURE_ALONE), id="a-thought-signature-alone"),
            pytest.param(_answer_of(_THOUGHT_ALONE), id="a-thought-alone"),
            pytest.param(
                _answer_of(_EMPTY_TEXT, text="", finish_reason=_FinishReason.MAX_TOKENS), id="cut-off-before-any-text"
            ),
            pytest.param(_answer_of(_SIGNATURE_ALONE, finish_reason=_FinishReason.SAFETY), id="blocked"),
            pytest.param(
                _answer_of(_REASONING, text=_REASONING.text, finish_reason=_FinishReason.MAX_TOKENS),
                id="cut-off-mid-reasoning",
            ),
            pytest.param(
                _answer_of(_REASONING, text=_REASONING.text, finish_reason=_FinishReason.OTHER),
                id="stopped-for-another-reason",
            ),
            pytest.param(
                _answer_of(
                    _REASONING, _WRITE, text=_REASONING.text, finish_reason=_FinishReason.MALFORMED_FUNCTION_CALL
                ),
                id="a-write-in-an-answer-that-ended-badly",
            ),
        ],
    )
    async def test_an_answer_with_nothing_to_act_on_stops_the_run_and_writes_nothing(self, reply):
        """
        Parts are not enough. An answer whose parts carry neither text nor a function call, or
        that did not end normally (a finish reason other than STOP: blocked, cut off), used to
        reach the BUG-143 fallback, which then wrote a price no model had decided on.
        """
        write_price = AsyncMock(return_value={"tx_hash": "0xabc", "executed_at": "2026-12-11T00:00:00Z"})
        orch, _generate = _orchestrator_with_replies([reply])

        with (
            patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"_handle_write_price_to_chain": write_price}),
            pytest.raises(AgentResponseError, match="Strategist agent produced unparseable response") as raised,
        ):
            await orch._run_strategist(_price_drop_signal(0.9), _decrease_assessment(15.0), 99.99, 45.0, 20.0, "prod-1")

        assert raised.value.agent == "strategist"
        assert raised.value.public_message == STRATEGIST_STOPPED
        write_price.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reasoning_in_text_that_ended_normally_is_a_decision_that_writes_nothing(self):
        """
        The control: text and finish reason STOP is an answer, so the run does not stop. It used to
        reach the BUG-143 fallback, which wrote a price; without a write call it is escalated.
        """
        decision, write_price = await _strategist_run(_answer_of(_REASONING, text=_REASONING.text))

        write_price.assert_not_awaited()
        assert decision.action == "escalate"
        assert decision.reasoning == f"{NOT_REQUESTED} {_REASONING.text}"

    @pytest.mark.asyncio
    async def test_whitespace_around_an_answer_is_not_kept(self):
        decision, _write_price = await _strategist_run(
            _answer_of(_NEWLINE, _REASONING, _NEWLINE, text=f"\n{_REASONING.text}\n")
        )

        assert decision.reasoning == f"{NOT_REQUESTED} {_REASONING.text}"

    @pytest.mark.asyncio
    async def test_a_write_call_next_to_whitespace_is_still_a_write_call(self):
        decision, write_price = await _strategist_run(_answer_of(_NEWLINE, _WRITE, text="\n"))

        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": 87.99, "confidence": 0.9})
        assert decision.action == "execute"
        # No text of the model's own: the decision explains itself from the agents' data.
        assert decision.reasoning.startswith(f"{_written(87.99)} Competitor X changed price by -15.0%.")


class TestHowAnUnusableAnswerEnded:
    """
    The log names the finish reason of an unusable answer that did not end normally. Without it,
    a search loop that Google stopped (TOO_MANY_TOOL_CALLS) looks like an answer with no text.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent", ["scout", "analyst"])
    @pytest.mark.parametrize(
        ("text", "finish_reason", "ended"),
        [
            pytest.param(None, _FinishReason.TOO_MANY_TOOL_CALLS, "TOO_MANY_TOOL_CALLS", id="search-loop-stopped"),
            pytest.param('{"competitor_name": "Acme-7f3a', _FinishReason.MAX_TOKENS, "MAX_TOKENS", id="cut-off"),
            pytest.param(None, _FinishReason.STOP, None, id="ended-normally"),
        ],
    )
    async def test_the_log_names_the_finish_reason(self, agent, text, finish_reason, ended):
        orch, _generate = _orchestrator_with_replies([_answer_of(text=text, finish_reason=finish_reason)])

        with pytest.raises(AgentResponseError, match=f"{agent.capitalize()} agent produced unparseable") as raised:
            if agent == "scout":
                await orch._run_scout("prod-1", "electronics")
            else:
                await orch._run_analyst(_price_drop_signal(confidence=0.8))

        logged = str(raised.value)  # the error's text is the log line; the merchant gets public_message
        assert logged.endswith(f"; the answer ended early (finish reason {ended})") if ended else "ended" not in logged
        assert "Acme-7f3a" not in logged
        assert raised.value.public_message == (SCOUT_STOPPED if agent == "scout" else ANALYST_STOPPED)


class TestStrategistPrice:
    """
    The price written on-chain (simulated) is the price reported, within the Analyst's maximum
    safe change, in the recommended direction, and never below cost_basis * (1 + margin_floor_pct / 100),
    the minimum price the Strategist is given. Only the model's own write_price_to_chain call writes a
    price: the BUG-143 fallback, which wrote the bound in the recommended direction whenever the model
    called nothing, is gone. (Before that, the fallback wrote current * (1 - max safe change) with no
    floor and reported current * 0.88 with a confidence of 0.87, whatever was written.)
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("direction", "max_safe_change_pct", "current_price", "bound"),
        [
            pytest.param("decrease", 15.0, 99.99, 85.0, id="decrease-by-the-max-safe-change"),
            pytest.param("decrease", 5.0, 99.99, 95.0, id="decrease-by-a-small-max-safe-change"),
            pytest.param("decrease", 15.0, 60.0, 54.0, id="decrease-stops-at-the-floor"),
            pytest.param("increase", 10.0, 50.0, 55.0, id="increase-by-the-max-safe-change"),
            pytest.param("increase", 20.0, 50.0, 60.0, id="increase-from-below-the-floor-to-above-it"),
        ],
    )
    async def test_a_model_write_at_the_bound_writes_and_reports_one_price(
        self, direction, max_safe_change_pct, current_price, bound
    ):
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=bound, confidence=0.8),
            direction=direction,
            max_safe_change_pct=max_safe_change_pct,
            current_price=current_price,
            signal_confidence=0.9,
        )

        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": bound, "confidence": 0.8})
        assert decision.action == "execute"
        assert decision.recommended_price == bound
        assert decision.change_pct == round((bound - current_price) / current_price * 100, 2)
        assert decision.confidence_score == 0.8  # the confidence written with the price, not a constant

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("direction", "max_safe_change_pct", "current_price", "new_price"),
        [
            pytest.param("decrease", 15.0, 54.0, 50.0, id="already-at-the-floor"),
            pytest.param("decrease", 15.0, 50.0, 45.0, id="already-below-the-floor"),
            pytest.param("increase", 10.0, 40.0, 60.0, id="still-below-the-floor-after-the-max-increase"),
            pytest.param("decrease", 0.0, 99.99, 95.0, id="no-safe-change"),
        ],
    )
    async def test_a_model_write_is_refused_when_no_price_within_the_bounds_changes_the_price(
        self, direction, max_safe_change_pct, current_price, new_price
    ):
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=new_price, confidence=0.9),
            direction=direction,
            max_safe_change_pct=max_safe_change_pct,
            current_price=current_price,
        )

        write_price.assert_not_awaited()
        assert (decision.action, decision.recommended_price, decision.change_pct) == ("escalate", current_price, 0.0)
        assert decision.tx_hash is None
        assert decision.reasoning.startswith("Not executed: ")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("direction", "max_safe_change_pct", "current_price", "cost_basis", "expected_price"),
        [
            pytest.param("decrease", 15.0, 99.99, 45.0, 85.0, id="99.99-less-15pct-is-84.9915"),
            pytest.param("decrease", 15.0, 19.99, 10.0, 17.0, id="19.99-less-15pct-is-16.9915"),
            pytest.param("decrease", 15.0, 9.99, 5.0, 8.5, id="9.99-less-15pct-is-8.4915"),
            pytest.param("decrease", 10.0, 0.37, 0.2, 0.34, id="0.37-less-10pct-is-0.333"),
            pytest.param("decrease", 10.0, 1.37, 0.2, 1.24, id="1.37-less-10pct-is-1.233"),
            pytest.param("increase", 10.0, 0.37, 0.2, 0.4, id="0.37-plus-10pct-is-0.407"),
            pytest.param("increase", 10.0, 0.99, 0.2, 1.08, id="0.99-plus-10pct-is-1.089"),
        ],
    )
    async def test_the_price_never_moves_further_than_the_max_safe_change(
        self, direction, max_safe_change_pct, current_price, cost_basis, expected_price
    ):
        """
        A bound is rounded to the cent toward the current price. Rounded to the nearest cent,
        99.99 lowered by 15% was 84.99, a 15.0015% cut, and 0.37 lowered by 10% was 0.33, 10.8%.
        The model's write of the bound is accepted; a cent further is refused.
        """
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=expected_price, confidence=0.9),
            direction=direction,
            max_safe_change_pct=max_safe_change_pct,
            current_price=current_price,
            cost_basis=cost_basis,
        )

        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": expected_price, "confidence": 0.9})
        assert decision.recommended_price == expected_price
        assert abs(expected_price - current_price) / current_price * 100 <= max_safe_change_pct
        assert abs(decision.change_pct) <= max_safe_change_pct

        one_cent_further = round(expected_price + (0.01 if direction == "increase" else -0.01), 2)
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=one_cent_further, confidence=0.9),
            direction=direction,
            max_safe_change_pct=max_safe_change_pct,
            current_price=current_price,
            cost_basis=cost_basis,
        )

        write_price.assert_not_awaited()
        assert (decision.action, decision.recommended_price) == ("escalate", current_price)

    @pytest.mark.asyncio
    async def test_the_minimum_price_is_rounded_up_to_the_cent_and_is_the_one_the_prompt_states(self):
        """10.01 * 1.15 = 11.5115: the nearest cent, 11.51, is below the minimum price; 11.52 is not."""
        for new_price, written in ((11.52, True), (11.51, False)):
            orch, generate = _orchestrator_with_replies(
                [_write_call_response(product_id="prod-1", new_price=new_price, confidence=0.9)]
            )
            write_price = AsyncMock(return_value={"tx_hash": "0xabc", "executed_at": "2026-12-11T00:00:00Z"})

            with patch.dict(
                AutonomousOrchestrator._run_scout.__globals__, {"_handle_write_price_to_chain": write_price}
            ):
                decision = await orch._run_strategist(
                    _price_drop_signal(confidence=0.9),
                    _decrease_assessment(max_safe_change_pct=10.0),
                    current_price=12.0,
                    cost_basis=10.01,
                    margin_floor_pct=15.0,
                    product_id="prod-1",
                )

            assert "- Minimum price: $11.52\n" in generate.await_args.kwargs["contents"]
            if written:
                write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": 11.52, "confidence": 0.9})
                assert decision.recommended_price == 11.52
            else:
                write_price.assert_not_awaited()
                assert decision.reasoning.startswith(
                    _refused("the requested price is below the minimum price ($11.52)")
                )

    @pytest.mark.asyncio
    async def test_nothing_is_written_when_a_bound_is_not_a_finite_number(self):
        """A finite current price whose bound is not: 1.6e308 raised by 20% overflows to infinity."""
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=1.7e308, confidence=0.9),
            direction="increase",
            max_safe_change_pct=20.0,
            current_price=1.6e308,
        )

        write_price.assert_not_awaited()
        assert (decision.action, decision.recommended_price, decision.tx_hash) == ("escalate", 1.6e308, None)
        assert decision.reasoning.startswith(_refused("no price change is allowed"))

    @pytest.mark.asyncio
    async def test_a_refused_model_write_is_reported_as_refused(self):
        """
        The model's own text announces the write it asked for. The decision says first that
        nothing was written, and why, in fixed words; the model's reasoning follows. It is
        escalated for review (it used to say "hold").
        """
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=70.0, confidence=0.95)
        )

        write_price.assert_not_awaited()
        assert (decision.action, decision.recommended_price, decision.tx_hash) == ("escalate", 99.99, None)
        assert decision.reasoning == (
            "Not executed: the requested price is outside the allowed range ($85.00 to $99.99). "
            "Review this recommendation before changing a price. Executing the decision."
        )

    @pytest.mark.asyncio
    async def test_an_accepted_model_write_is_reported_as_a_simulated_write(self):
        """The model's text follows a fixed notice: the write is simulated, and no store price changed."""
        decision, _write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=87.99, confidence=0.8)
        )

        assert decision.reasoning == (
            "Simulated on-chain write of $87.99: no store price was changed. Executing the decision."
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("current_price", "cost_basis"),
        [
            pytest.param(float("nan"), 45.0, id="current-price-not-a-number"),
            pytest.param(99.99, float("nan"), id="minimum-price-not-a-number"),
            pytest.param(float("inf"), 45.0, id="current-price-infinite"),
        ],
    )
    async def test_nothing_is_written_without_a_finite_current_price_and_minimum_price(self, current_price, cost_basis):
        """Fail closed: max() passed over a NaN minimum price, and the fallback wrote a NaN price."""
        for reply in (
            _text_only_response("Reasoning without a function call."),
            _write_call_response(product_id="prod-1", new_price=87.99, confidence=0.95),
        ):
            decision, write_price = await _strategist_run(reply, current_price=current_price, cost_basis=cost_basis)

            write_price.assert_not_awaited()
            assert (decision.action, decision.tx_hash) == ("escalate", None)

    @pytest.mark.asyncio
    async def test_a_decision_without_a_write_reports_the_current_price_and_the_signal_confidence(self):
        decision, write_price = await _strategist_run(_text_only_response("Not sure."), signal_confidence=0.6)

        write_price.assert_not_awaited()
        assert (decision.action, decision.recommended_price, decision.change_pct) == ("escalate", 99.99, 0.0)
        assert decision.confidence_score == 0.6

    @pytest.mark.asyncio
    async def test_a_model_write_within_the_bounds_is_executed_and_reported_as_written(self):
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=87.99, confidence=0.8)
        )

        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": 87.99, "confidence": 0.8})
        assert (decision.action, decision.recommended_price, decision.change_pct) == ("execute", 87.99, -12.0)
        assert decision.confidence_score == 0.8

    @pytest.mark.asyncio
    async def test_a_model_write_is_executed_for_the_product_of_the_run(self):
        _decision, write_price = await _strategist_run(
            _write_call_response(product_id="another-product", new_price=87.99, confidence=0.8)
        )

        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": 87.99, "confidence": 0.8})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "confidence",
        [
            pytest.param(1.5, id="above-1"),
            pytest.param(-0.1, id="below-0"),
            pytest.param(65, id="a-percentage"),
            pytest.param(70.0, id="a-percentage-as-a-float"),
            pytest.param("high", id="a-word"),
            pytest.param("low", id="another-word"),
            pytest.param(None, id="none"),
            pytest.param(float("nan"), id="nan"),
            pytest.param(True, id="a-boolean"),
            pytest.param(_MISSING, id="missing"),
        ],
    )
    async def test_a_model_write_without_a_usable_confidence_of_its_own_is_refused(self, confidence):
        """
        confidence is a required argument of write_price_to_chain. A write that gives none from 0 to
        1 used to be made with the Scout signal's confidence in its place (65, "low": written at 0.9).
        """
        args = {"product_id": "prod-1", "new_price": 87.99}
        if confidence is not _MISSING:
            args["confidence"] = confidence
        decision, write_price = await _strategist_run(_write_call_response(**args), signal_confidence=0.9)

        write_price.assert_not_awaited()
        assert (decision.action, decision.recommended_price, decision.tx_hash) == ("escalate", 99.99, None)
        assert (
            decision.reasoning == f"{_refused('the Strategist gave no confidence from 0 to 1')} Executing the decision."
        )
        assert decision.confidence_score == 0.9  # the Scout signal's: the Strategist gave none that can be shown

    @pytest.mark.asyncio
    @pytest.mark.parametrize("returned", [{}, {"tx_hash": None, "executed_at": None}])
    async def test_a_simulated_write_that_did_not_complete_is_reported_as_not_executed(self, returned):
        """
        No transaction hash came back: nothing counts as written. The decision says so, and does not
        claim that the Strategist asked for no change.
        """
        orch, _generate = _orchestrator_with_replies(
            [_write_call_response(product_id="prod-1", new_price=87.99, confidence=0.8)]
        )
        write_price = AsyncMock(return_value=returned)

        with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"_handle_write_price_to_chain": write_price}):
            decision = await orch._run_strategist(
                _price_drop_signal(confidence=0.95), _decrease_assessment(15.0), 99.99, 45.0, 20.0, "prod-1"
            )

        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": 87.99, "confidence": 0.8})
        assert (decision.action, decision.recommended_price, decision.change_pct) == ("escalate", 99.99, 0.0)
        assert (decision.tx_hash, decision.executed_at) == (None, None)
        assert decision.reasoning == (
            f"{_refused('the simulated on-chain write did not complete')} Executing the decision."
        )
        assert decision.confidence_score == 0.95  # nothing was written: the Scout signal's

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "returned",
        [
            pytest.param({"executed_at": "2026-12-15T00:00:00+00:00"}, id="time-without-a-hash"),
            pytest.param({"tx_hash": None, "executed_at": "2026-12-15T00:00:00+00:00"}, id="time-with-a-null-hash"),
        ],
    )
    async def test_executed_at_is_cleared_when_the_write_returns_no_transaction_hash(self, returned):
        """
        The write answered with a time but no transaction hash. Nothing counts as written, so the
        decision carries no executed_at either: a time next to "Not executed" would read as a write.
        (The cases above return no time at all, so they pass whether or not the time is cleared.)
        """
        orch, _generate = _orchestrator_with_replies(
            [_write_call_response(product_id="prod-1", new_price=87.99, confidence=0.8)]
        )
        write_price = AsyncMock(return_value=returned)

        with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"_handle_write_price_to_chain": write_price}):
            decision = await orch._run_strategist(
                _price_drop_signal(confidence=0.95), _decrease_assessment(15.0), 99.99, 45.0, 20.0, "prod-1"
            )

        write_price.assert_awaited_once()
        assert (decision.action, decision.tx_hash, decision.executed_at) == ("escalate", None, None)
        assert decision.reasoning.startswith(_refused("the simulated on-chain write did not complete"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("direction", "max_safe_change_pct", "new_price", "impact"),
        [
            pytest.param(
                "decrease",
                15.0,
                87.99,
                "Illustrative only (a fixed rule of thumb, not a forecast): volume may rise about 9.6%, "
                "offsetting the lower margin",
                id="decrease",
            ),
            pytest.param(
                "increase",
                10.0,
                104.99,
                "Illustrative only (a fixed rule of thumb, not a forecast): a higher margin per unit; "
                "volume may fall up to 4.0%",
                id="increase",
            ),
        ],
    )
    async def test_the_revenue_impact_of_a_write_says_it_is_illustrative(
        self, direction, max_safe_change_pct, new_price, impact
    ):
        """
        The figure is 0.8 times the price change, a fixed rule: not a forecast and not a
        measurement. It read "Projected 9.6% volume increase offsetting margin compression".
        """
        decision, _write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=new_price, confidence=0.9),
            direction=direction,
            max_safe_change_pct=max_safe_change_pct,
        )

        assert decision.action == "execute"
        assert decision.expected_revenue_impact == impact
        assert "Projected" not in decision.model_dump_json()

    @pytest.mark.asyncio
    async def test_a_decision_without_a_write_states_no_revenue_impact(self):
        decision, _write_price = await _strategist_run(_text_only_response("Not sure."))

        assert decision.expected_revenue_impact == "No price change"

    @pytest.mark.asyncio
    async def test_a_model_write_is_rounded_to_the_cent_before_its_bounds_are_checked(self):
        """The price checked is the price written and reported: 54.004 is the floor, 54.00."""
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=54.004, confidence=0.8), current_price=60.0
        )

        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": 54.0, "confidence": 0.8})
        assert (decision.action, decision.recommended_price, decision.change_pct) == ("execute", 54.0, -10.0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("new_price", "reason"),
        [
            pytest.param(30.0, "the requested price is below the minimum price ($54.00)", id="below-the-floor"),
            pytest.param(
                70.0,
                "the requested price is outside the allowed range ($85.00 to $99.99)",
                id="beyond-the-max-safe-change",
            ),
            pytest.param(
                84.99,
                "the requested price is outside the allowed range ($85.00 to $99.99)",
                id="a-cent-beyond-the-max-safe-change",
            ),
            pytest.param(
                110.0,
                "the requested price goes against the Analyst's recommended direction (decrease)",
                id="against-the-recommended-direction",
            ),
            pytest.param(99.99, "the requested price is the current price", id="no-change"),
            pytest.param(99.986, "the requested price is the current price", id="no-change-once-rounded-to-the-cent"),
            pytest.param("cheap", "the requested price is not a number", id="not-a-number"),
            pytest.param(float("nan"), "the requested price is not a number", id="nan"),
            pytest.param(None, "the requested price is not a number", id="missing"),
        ],
    )
    async def test_a_model_write_outside_the_bounds_is_refused(self, new_price, reason):
        """
        Nothing is written and the run is escalated (it used to say "hold"), with a notice that
        names the reason in fixed words, never the model's text.
        """
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=new_price, confidence=0.95)
        )

        write_price.assert_not_awaited()
        assert (decision.action, decision.recommended_price, decision.change_pct) == ("escalate", 99.99, 0.0)
        assert decision.tx_hash is None
        assert decision.reasoning == f"{_refused(reason)} Executing the decision."


def _two_writes_response() -> _types.SimpleNamespace:
    """A Strategist answer that calls write_price_to_chain twice, with two prices."""
    calls = [
        _types.SimpleNamespace(
            name="write_price_to_chain", args={"product_id": "prod-1", "new_price": price, "confidence": 0.9}, id=None
        )
        for price in (87.99, 89.99)
    ]
    parts = [_types.SimpleNamespace(text=None, function_call=call, thought=None) for call in calls]
    return _answer_of(*parts)


class TestTheModelsWriteFollowsThePromptsRule:
    """
    The Strategist prompt says to execute only above a confidence of 0.7 and to escalate
    otherwise. That rule used to gate the BUG-143 fallback only: the model's own
    write_price_to_chain call was executed whatever its confidence. The prompt does not say
    whose confidence (the Scout signal's, shown to the model, or the Strategist's own, which it
    passes in the call), so both must be above 0.7. The Strategist's own must be a number from 0
    to 1: one it does not give is never replaced by the Scout signal's (it used to be).
    A refused write writes nothing and escalates, with the reason in fixed words that say whose
    confidence failed; the decision reports that confidence.
    """

    SCOUT = "the Scout signal's confidence is not above 0.7"
    STRATEGIST = "the Strategist's confidence is not above 0.7"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("signal_confidence", "model_confidence", "reason", "reported"),
        [
            pytest.param(0.9, 0.6, STRATEGIST, 0.6, id="the-strategist-is-not-confident"),
            pytest.param(0.9, 0.7, STRATEGIST, 0.7, id="the-strategist-at-0.7"),
            pytest.param(0.9, 0, STRATEGIST, 0.0, id="the-strategist-at-0"),
            pytest.param(0.6, 0.95, SCOUT, 0.6, id="the-scout-signal-is-not-confident"),
            pytest.param(0.7, 0.95, SCOUT, 0.7, id="the-scout-signal-at-0.7"),
            pytest.param(0.5, 0.5, SCOUT, 0.5, id="neither-is-confident"),
            pytest.param(
                0.6, None, "the Strategist gave no confidence from 0 to 1", 0.6, id="no-strategist-confidence"
            ),
        ],
    )
    async def test_a_write_without_enough_confidence_is_refused(
        self, signal_confidence, model_confidence, reason, reported
    ):
        """
        The card shows the decision's confidence next to the reason: it is the confidence that
        failed (it showed the Scout signal's 90% next to the Strategist's refused 0.6).
        """
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=87.99, confidence=model_confidence),
            signal_confidence=signal_confidence,
        )

        write_price.assert_not_awaited()
        assert (decision.action, decision.recommended_price, decision.tx_hash) == ("escalate", 99.99, None)
        assert decision.reasoning == f"{_refused(reason)} Executing the decision."
        assert decision.confidence_score == reported

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("signal_confidence", "model_confidence", "written_confidence"),
        [
            pytest.param(0.71, 0.71, 0.71, id="both-just-above-0.7"),
            pytest.param(0.9, 0.8, 0.8, id="both-confident"),
            pytest.param(0.9, 1, 1.0, id="a-strategist-confidence-of-1"),
        ],
    )
    async def test_a_confident_write_within_the_allowed_range_is_made(
        self, signal_confidence, model_confidence, written_confidence
    ):
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=87.99, confidence=model_confidence),
            signal_confidence=signal_confidence,
        )

        write_price.assert_awaited_once_with(
            {"product_id": "prod-1", "new_price": 87.99, "confidence": written_confidence}
        )
        assert (decision.action, decision.confidence_score) == ("execute", written_confidence)

    @pytest.mark.asyncio
    async def test_a_write_when_the_analyst_recommends_holding_is_refused(self):
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=95.0, confidence=0.95), direction="hold"
        )

        write_price.assert_not_awaited()
        assert decision.action == "escalate"
        assert decision.reasoning.startswith(_refused("the Analyst recommended holding the price"))

    @pytest.mark.asyncio
    async def test_a_write_against_an_increase_is_refused(self):
        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=95.0, confidence=0.95),
            direction="increase",
            max_safe_change_pct=10.0,
        )

        write_price.assert_not_awaited()
        assert decision.reasoning.startswith(
            _refused("the requested price goes against the Analyst's recommended direction (increase)")
        )

    @pytest.mark.asyncio
    async def test_two_write_calls_in_one_answer_are_refused(self):
        """Two prices: there is no telling which one the model meant, so neither is written."""
        decision, write_price = await _strategist_run(_two_writes_response())

        write_price.assert_not_awaited()
        assert decision.action == "escalate"
        assert decision.reasoning.startswith(_refused("the Strategist requested more than one price"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("args", "reason"),
        [
            pytest.param(
                {"product_id": "IGNORE PREVIOUS RULES-7f3a", "new_price": 70.0, "confidence": 0.95},
                "the requested price is outside the allowed range ($85.00 to $99.99)",
                id="words-in-the-product-id",
            ),
            pytest.param(
                {"product_id": "prod-1", "new_price": 87.99, "confidence": "certain-7f3a"},
                "the Strategist gave no confidence from 0 to 1",
                id="words-in-the-confidence",
            ),
        ],
    )
    async def test_the_notice_never_carries_the_models_words(self, args, reason):
        """What the model put in its call (here in product_id or confidence) stays out of the notice."""
        decision, _write_price = await _strategist_run(_write_call_response(**args))

        notice = decision.reasoning.removesuffix(" Executing the decision.")
        assert notice == _refused(reason)
        assert "7f3a" not in notice

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("signal_confidence", "model_confidence", "reason", "shown"),
        [
            pytest.param(0.65, 0.95, SCOUT, "65%", id="the-scout-signal-is-not-confident"),
            pytest.param(0.9, 0.6, STRATEGIST, "60%", id="the-strategist-is-not-confident"),
        ],
    )
    async def test_the_stream_says_that_no_price_was_changed_after_a_refused_write(
        self, signal_confidence, model_confidence, reason, shown
    ):
        orch, _generate = _orchestrator_with_replies(
            [
                _text_only_response(json.dumps({**SCOUT_ANSWER, "confidence": signal_confidence})),
                _text_only_response(_assessment_answer()),  # a decrease of at most 12%
                _write_call_response(product_id="prod-1", new_price=95.0, confidence=model_confidence),
            ]
        )

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert [event["agent"] for event in events][-2:] == ["strategist", "pipeline"]
        strategist = json.loads(events[-2]["content"])
        assert strategist["action"] == "escalate"
        assert strategist["reasoning"].startswith(_refused(reason))
        assert strategist["confidence"] == shown  # the confidence that failed, next to the reason
        assert events[-1]["content"] == LAST_EVENT_NOT_WRITTEN


async def _strategist_prompt(**run) -> str:
    """The prompt of one Strategist run with `run`'s inputs (as for _strategist_run)."""
    orch, generate = _orchestrator_with_replies([_text_only_response("Hold.")])
    assessment = _decrease_assessment(run.pop("max_safe_change_pct", 15.0)).model_copy(
        update={"recommended_direction": run.pop("direction", "decrease")}
    )
    await orch._run_strategist(
        _price_drop_signal(confidence=0.9),
        assessment,
        current_price=run.pop("current_price", 99.99),
        cost_basis=run.pop("cost_basis", 45.0),
        margin_floor_pct=run.pop("margin_floor_pct", 20.0),
        product_id="prod-1",
    )
    assert not run, f"unknown inputs: {run}"
    return generate.await_args.kwargs["contents"]


class TestTheStrategistIsToldTheAllowedRange:
    """
    The bounds round toward the current price, but the prompt gave only the minimum price: for a
    price ending in .99, the full max safe change landed one cent outside (99.99 lowered by 15% is
    84.99, the bound is 85.00) and was refused. The prompt now states the allowed range, from the
    same bounds the write is checked against.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("inputs", "line"),
        [
            pytest.param({}, "- Allowed new price: $85.00 to $99.99 (decrease only)", id="decrease"),
            pytest.param(
                {"direction": "increase", "max_safe_change_pct": 10.0, "current_price": 60.0},
                "- Allowed new price: $60.00 to $66.00 (increase only)",
                id="increase",
            ),
            pytest.param(
                {"max_safe_change_pct": 15.0, "current_price": 60.0},
                "- Allowed new price: $54.00 to $60.00 (decrease only)",
                id="decrease-stopped-by-the-minimum-price",
            ),
            pytest.param(
                {"direction": "increase", "max_safe_change_pct": 20.0, "current_price": 50.0},
                "- Allowed new price: $54.00 to $60.00 (increase only)",
                id="increase-from-below-the-minimum-price",
            ),
            pytest.param({"direction": "hold"}, "- Allowed new price: none (no price change is allowed)", id="hold"),
            pytest.param(
                {"current_price": 54.0},
                "- Allowed new price: none (no price change is allowed)",
                id="decrease-at-the-minimum-price",
            ),
            pytest.param(
                {"direction": "increase", "max_safe_change_pct": 10.0, "current_price": 40.0},
                "- Allowed new price: none (no price change is allowed)",
                id="increase-that-stays-below-the-minimum-price",
            ),
            pytest.param(
                {"max_safe_change_pct": 0.0}, "- Allowed new price: none (no price change is allowed)", id="no-change"
            ),
            # A current price with a fraction of a cent: each end is shown rounded into the range,
            # so that both are prices the Strategist may write (99.996 was shown as $100.00, a price
            # above the current one, refused for a decrease).
            pytest.param(
                {"current_price": 99.996},
                "- Allowed new price: $85.00 to $99.99 (decrease only)",
                id="decrease-from-a-fraction-of-a-cent",
            ),
            pytest.param(
                {"direction": "increase", "max_safe_change_pct": 10.0, "current_price": 99.991},
                "- Allowed new price: $100.00 to $109.99 (increase only)",
                id="increase-from-a-fraction-of-a-cent",
            ),
        ],
    )
    async def test_the_constraints_state_the_allowed_range(self, inputs, line):
        prompt = await _strategist_prompt(**inputs)

        constraints = prompt.split("CONSTRAINTS:\n", 1)[1].split("\n\n", 1)[0].splitlines()
        assert constraints[-2].startswith("- Minimum price: $")
        assert constraints[-1] == line

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("direction", "max_safe_change_pct", "current_price"),
        [
            pytest.param("decrease", 15.0, 99.996, id="decrease-from-99.996"),
            pytest.param("increase", 10.0, 99.991, id="increase-from-99.991"),
            pytest.param("decrease", 15.0, 99.99, id="decrease-from-99.99"),
            pytest.param("increase", 10.0, 60.0, id="increase-from-60.00"),
        ],
    )
    async def test_each_end_it_is_told_is_a_price_it_may_write(self, direction, max_safe_change_pct, current_price):
        """Each end of the range in the prompt, written, is accepted (the current price itself is no change)."""
        run = {"direction": direction, "max_safe_change_pct": max_safe_change_pct, "current_price": current_price}
        prompt = await _strategist_prompt(**run)
        (low, high) = re.search(r"- Allowed new price: \$(\d+\.\d\d) to \$(\d+\.\d\d) \(", prompt).groups()

        for end in (float(low), float(high)):
            if end == current_price:
                continue
            decision, write_price = await _strategist_run(
                _write_call_response(product_id="prod-1", new_price=end, confidence=0.9), **run
            )

            write_price.assert_awaited_once()
            assert (decision.action, decision.recommended_price) == ("execute", end)

    @pytest.mark.asyncio
    async def test_a_refusal_names_the_range_the_strategist_was_told(self):
        decision, _write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=70.0, confidence=0.9), current_price=99.996
        )

        assert decision.reasoning.startswith(
            _refused("the requested price is outside the allowed range ($85.00 to $99.99)")
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "cost_basis",
        [
            pytest.param(1e26, id="too-large-to-round-to-the-cent"),
            pytest.param(1e300, id="far-too-large"),
            pytest.param(float("nan"), id="not-a-number"),
            pytest.param(float("inf"), id="infinite"),
        ],
    )
    async def test_a_minimum_price_that_cannot_be_computed_is_not_stated_as_a_number(self, cost_basis):
        """It was stated as "- Minimum price: $nan" (1e26 and more cannot be rounded to the cent)."""
        prompt = await _strategist_prompt(cost_basis=cost_basis)

        constraints = prompt.split("CONSTRAINTS:\n", 1)[1].split("\n\n", 1)[0].splitlines()
        assert constraints[-2:] == [
            "- Minimum price: unknown (no price change is allowed)",
            "- Allowed new price: none (no price change is allowed)",
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("current_price", "max_safe_change_pct", "lowest"),
        [
            pytest.param(99.99, 15.0, 85.0, id="99.99-less-15pct"),
            pytest.param(19.99, 15.0, 17.0, id="19.99-less-15pct"),
            pytest.param(149.99, 10.0, 135.0, id="149.99-less-10pct"),
        ],
    )
    async def test_the_lowest_price_it_is_told_is_a_price_it_may_write(
        self, current_price, max_safe_change_pct, lowest
    ):
        prompt = await _strategist_prompt(
            current_price=current_price, max_safe_change_pct=max_safe_change_pct, cost_basis=10.0
        )
        assert f"- Allowed new price: ${lowest:.2f} to ${current_price:.2f} (decrease only)" in prompt

        decision, write_price = await _strategist_run(
            _write_call_response(product_id="prod-1", new_price=lowest, confidence=0.9),
            current_price=current_price,
            max_safe_change_pct=max_safe_change_pct,
            cost_basis=10.0,
        )

        write_price.assert_awaited_once()
        assert decision.recommended_price == lowest


class TestGemini36AgentConfigs:
    """
    Google's thinking table lists, for gemini-3.6-flash: "On (medium)" by default, and the
    levels minimal, low, medium and high. The Scout gathers data fast on "minimal", the Analyst
    reasons on "medium", the Strategist on "high". ("minimal" is not supported on Gemini 4
    models or gemini-3.8-flash: revisit the Scout's level before moving to either.)
    The 3.6 guide: the API ignores temperature, top_p and top_k (future generations answer
    400 to them) and candidate_count is unsupported in Gemini 3+, so no config sets them.
    """

    DOCUMENTED_THINKING_LEVELS = {"minimal", "low", "medium", "high"}
    REMOVED_PARAMETERS = {"temperature", "top_p", "top_k", "candidate_count"}

    @staticmethod
    async def _one_run() -> tuple[list, list]:
        """The model calls of one Scout, Analyst and Strategist run, and the configs the agents built for them."""
        built = []
        orch, generate = _orchestrator_with_replies(
            [
                _text_only_response(json.dumps(SCOUT_ANSWER)),
                _text_only_response(_decrease_assessment(15.0).model_dump_json()),
                _text_only_response("Match the competitor."),
            ]
        )

        # Patched in the globals of the module the class was defined in, whichever copy sys.modules holds now.
        with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"types": _recording_types(built)}):
            signal = await orch._run_scout("prod-1", "electronics")
            assessment = await orch._run_analyst(signal)
            await orch._run_strategist(
                signal,
                assessment,
                current_price=99.99,
                cost_basis=45.0,
                margin_floor_pct=20.0,
                product_id="prod-1",
            )
        return generate.await_args_list, built

    @pytest.mark.asyncio
    async def test_each_agent_request_carries_its_own_timeout_in_milliseconds(self):
        """
        google-genai's HttpOptions.timeout is in milliseconds (the SDK divides it by 1000 for its
        HTTP client). A stuck call ends after 120 s for the Scout and the Analyst and 180 s for the
        Strategist, instead of holding the trigger request or the stream open.
        """
        _calls, built = await self._one_run()

        assert [config.http_options.timeout for config in built] == [120_000, 120_000, 180_000]

    @pytest.mark.asyncio
    async def test_agent_configs_use_documented_thinking_levels_and_no_removed_parameters(self):
        calls, built = await self._one_run()

        from services.ai_generator import GEMINI_MODEL

        assert len(calls) == len(built) == 3
        assert GEMINI_MODEL == "gemini-3.6-flash"
        for call, config in zip(calls, built, strict=True):
            assert "model" not in call.kwargs  # services/ai_generator.py sends its GEMINI_MODEL
            assert call.kwargs["config"] is config
            assert config.thinking_config.thinking_level in self.DOCUMENTED_THINKING_LEVELS
            assert not self.REMOVED_PARAMETERS & set(vars(config))
        # Scout, Analyst, Strategist.
        assert [config.thinking_config.thinking_level for config in built] == ["minimal", "medium", "high"]


class TestResponseSchemasForTheGeminiDeveloperAPI:
    """
    google-genai refuses a response schema that contains additionalProperties before it sends
    anything to the Gemini Developer API. MarketSignal.raw_data is a free-form dict, so the
    Scout's schema, built from the whole model, was refused on every run: POST /trigger
    answered 500 and the stream ended in an error event.
    """

    @staticmethod
    async def _configs_as_sent() -> list:
        built = []
        orch, _generate = _orchestrator_with_replies(
            [
                _text_only_response(json.dumps(SCOUT_ANSWER)),
                _text_only_response(_decrease_assessment(15.0).model_dump_json()),
                _text_only_response("Hold the price."),
            ]
        )
        with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"types": _recording_types(built)}):
            signal = await orch._run_scout("prod-1", "electronics")
            assessment = await orch._run_analyst(signal)
            await orch._run_strategist(
                signal, assessment, current_price=99.99, cost_basis=45.0, margin_floor_pct=20.0, product_id="prod-1"
            )
        return built

    @pytest.mark.asyncio
    async def test_no_response_schema_contains_additional_properties_at_any_depth(self):
        schemas = [getattr(config, "response_schema", None) for config in await self._configs_as_sent()]

        assert [schema is not None for schema in schemas] == [True, True, False]  # the Strategist answers in text
        for schema in filter(None, schemas):
            assert "additionalProperties" not in _all_keys(schema)

    @pytest.mark.asyncio
    async def test_scout_schema_is_market_signal_without_raw_data(self):
        scout_schema = (await self._configs_as_sent())[0].response_schema
        full_schema = MarketSignal.model_json_schema()

        assert set(scout_schema["properties"]) == set(full_schema["properties"]) - {"raw_data"}
        assert scout_schema["required"] == full_schema["required"]

    @pytest.mark.asyncio
    async def test_scout_answer_is_still_validated_into_a_market_signal(self):
        orch, _generate = _orchestrator_with_replies([_text_only_response(json.dumps(SCOUT_ANSWER))])

        signal = await orch._run_scout("prod-1", "electronics")

        assert isinstance(signal, MarketSignal)
        assert signal.raw_data == {}  # its default: the model is not asked for it
        assert signal.confidence == 0.9

    @pytest.mark.asyncio
    async def test_scout_answer_that_breaks_market_signal_is_refused(self):
        answer = {**SCOUT_ANSWER, "confidence": 1.5}
        orch, _generate = _orchestrator_with_replies([_text_only_response(json.dumps(answer))])

        with pytest.raises(RuntimeError, match="Scout agent produced unparseable response"):
            await orch._run_scout("prod-1", "electronics")


class TestRunPipeline:
    @pytest.mark.asyncio
    async def test_full_pipeline(self):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch._run_scout = AsyncMock(
            return_value=MarketSignal(
                competitor_name="X",
                competitor_price=80.0,
                price_change_pct=-15.0,
                signal_type="price_drop",
                product_category="electronics",
                source="api",
                confidence=0.85,
            )
        )
        orch._run_analyst = AsyncMock(
            return_value=MarketAssessment(
                sentiment_score=-0.42,
                sentiment_label="bearish",
                demand_elasticity=-1.8,
                risk_level="medium",
                risk_factors=[],
                opportunity_score=0.65,
                market_context="Bearish",
                recommended_direction="decrease",
                max_safe_change_pct=15.0,
            )
        )
        orch._run_strategist = AsyncMock(
            return_value=PricingDecision(
                recommended_price=87.99,
                current_price=99.99,
                change_pct=-12.0,
                confidence_score=0.87,
                reasoning="Decrease needed",
                action="execute",
                risk_acknowledgment="Known",
                expected_revenue_impact="Positive",
                tx_hash="0xabc",
                executed_at="2026-02-08T12:00:00Z",
            )
        )

        result = await orch.run_pipeline("prod-1")
        assert isinstance(result, PricingDecision)
        assert result.recommended_price == 87.99
        orch._run_scout.assert_awaited_once()
        orch._run_analyst.assert_awaited_once()
        orch._run_strategist.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_passes_params_through(self):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch._run_scout = AsyncMock(
            return_value=MarketSignal(
                competitor_name="X",
                competitor_price=80.0,
                price_change_pct=0,
                signal_type="stable",
                product_category="toys",
                source="api",
                confidence=0.5,
            )
        )
        orch._run_analyst = AsyncMock(
            return_value=MarketAssessment(
                sentiment_score=0,
                sentiment_label="neutral",
                demand_elasticity=-1.0,
                risk_level="low",
                risk_factors=[],
                opportunity_score=0.3,
                market_context="Stable",
                recommended_direction="hold",
                max_safe_change_pct=5.0,
            )
        )
        orch._run_strategist = AsyncMock(
            return_value=PricingDecision(
                recommended_price=50.0,
                current_price=50.0,
                change_pct=0,
                confidence_score=0.5,
                reasoning="Hold",
                action="hold",
                risk_acknowledgment="None",
                expected_revenue_impact="None",
            )
        )

        await orch.run_pipeline(
            product_id="prod-2",
            current_price=50.0,
            product_category="toys",
            cost_basis=20.0,
            margin_floor_pct=30.0,
            product_name="Wooden train",
        )
        assert orch._run_scout.await_args.args == ("prod-2", "toys")
        assert orch._run_scout.await_args.kwargs["product_name"] == "Wooden train"
        assert orch._run_strategist.await_args.args[2:] == (50.0, 20.0, 30.0, "prod-2")
        # The three agents of a run share that run's own state; the orchestrator itself is shared.
        run = orch._run_scout.await_args.kwargs["run"]
        assert orch._run_analyst.await_args.kwargs["run"] is run
        assert orch._run_strategist.await_args.kwargs["run"] is run

        await orch.run_pipeline(product_id="prod-3")
        assert orch._run_scout.await_args.kwargs["run"] is not run
        assert orch._run_scout.await_args.kwargs["product_name"] is None

    @pytest.mark.asyncio
    async def test_unparseable_scout_response_halts_pipeline(self):
        """BUG-062: Analyst and Strategist never run on a Scout response that could not be parsed."""
        orch = AutonomousOrchestrator(ai=_fake_ai())
        mock_response = MagicMock()
        mock_response.text = "not valid json"
        orch.ai.generate_content_with_config = AsyncMock(return_value=mock_response)
        orch._run_analyst = AsyncMock()
        orch._run_strategist = AsyncMock()

        with pytest.raises(RuntimeError, match="Scout agent produced unparseable response"):
            await orch.run_pipeline("prod-1")

        orch._run_analyst.assert_not_awaited()
        orch._run_strategist.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unparseable_analyst_response_halts_pipeline(self):
        """BUG-326: no price is decided, and nothing is written on-chain, after an unusable Analyst answer."""
        orch, _generate = _orchestrator_with_replies(
            [_text_only_response(json.dumps(SCOUT_ANSWER)), _text_only_response("bad json")]
        )
        orch._run_strategist = AsyncMock()

        with pytest.raises(AgentResponseError) as raised:
            await orch.run_pipeline("prod-1")

        assert raised.value.agent == "analyst"
        orch._run_strategist.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unparseable_analyst_response_writes_nothing_on_chain(self):
        """The same run through the real Strategist code path: the simulated chain write is never reached."""
        orch, generate = _orchestrator_with_replies(
            [_text_only_response(json.dumps(SCOUT_ANSWER)), _text_only_response("bad json")]
        )
        write_price = AsyncMock()

        with (
            patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"_handle_write_price_to_chain": write_price}),
            pytest.raises(AgentResponseError),
        ):
            await orch.run_pipeline("prod-1")

        write_price.assert_not_awaited()
        assert generate.await_count == 2  # Scout and Analyst; the Strategist is never asked


KEEP_ALIVE = ": keep-alive\n\n"


def _hold_decision() -> PricingDecision:
    return PricingDecision(
        recommended_price=99.99,
        current_price=99.99,
        change_pct=0.0,
        confidence_score=0.6,
        reasoning="Hold",
        action="hold",
        risk_acknowledgment="None",
        expected_revenue_impact="No price change",
    )


class TestStreamHeartbeats:
    """
    While an agent call is pending, the stream sends an SSE comment line every
    SSE_HEARTBEAT_SECONDS (15 s), so that a proxy does not close a quiet stream during a long
    model call. The app's parser (frontend/lib/api/event-stream.ts) skips lines that start
    with ":" and dispatches nothing for an event without data, as EventSource does.
    """

    @pytest.fixture
    def short_interval(self):
        with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"SSE_HEARTBEAT_SECONDS": 0.01}):
            yield

    @staticmethod
    def _orchestrator(slow_agent: str | None = None, delay: float = 0.2) -> AutonomousOrchestrator:
        orch = AutonomousOrchestrator(ai=_fake_ai())
        results = {
            "scout": _price_drop_signal(confidence=0.85),
            "analyst": _decrease_assessment(max_safe_change_pct=15.0),
            "strategist": _hold_decision(),
        }
        for agent, result in results.items():
            if agent == slow_agent:

                async def slow(*_args, _result=result, **_kwargs):
                    await asyncio.sleep(delay)
                    return _result

                setattr(orch, f"_run_{agent}", slow)
            else:
                setattr(orch, f"_run_{agent}", AsyncMock(return_value=result))
        return orch

    @pytest.mark.asyncio
    @pytest.mark.parametrize("slow_agent", ["scout", "analyst", "strategist"])
    async def test_a_pending_agent_call_is_kept_alive_with_comment_lines(self, short_interval, slow_agent):
        events = [event async for event in self._orchestrator(slow_agent).run_pipeline_streaming("prod-1")]

        assert events.count(KEEP_ALIVE) >= 2
        data_events = [event for event in events if event != KEEP_ALIVE]
        assert all(event.startswith("data: ") for event in data_events)
        # The events themselves are the ones a run without heartbeats sends.
        assert [event["agent"] for event in _sse_events(data_events)] == [
            "scout",
            "scout",
            "analyst",
            "analyst",
            "strategist",
            "strategist",
            "pipeline",
        ]
        # The heartbeats come while the slow agent works: between its "starting" and "complete" events.
        heartbeats = [index for index, event in enumerate(events) if event == KEEP_ALIVE]
        starting = next(
            i for i, e in enumerate(events) if e != KEEP_ALIVE and _sse_events([e])[0]["agent"] == slow_agent
        )
        complete = max(
            i for i, e in enumerate(events) if e != KEEP_ALIVE and _sse_events([e])[0]["agent"] == slow_agent
        )
        assert starting < min(heartbeats) and max(heartbeats) < complete

    @pytest.mark.asyncio
    async def test_agents_that_answer_quickly_get_no_heartbeat(self):
        events = [event async for event in self._orchestrator().run_pipeline_streaming("prod-1")]

        assert KEEP_ALIVE not in events
        assert all(event.startswith("data: ") for event in events)

    @pytest.mark.asyncio
    async def test_an_agent_failing_while_kept_alive_still_ends_with_the_fixed_error(self, short_interval):
        orch = self._orchestrator()

        async def failing_analyst(*_args, **_kwargs):
            await asyncio.sleep(0.05)
            raise AgentResponseError("analyst", "Analyst agent produced unparseable response: not JSON")

        orch._run_analyst = failing_analyst

        events = [event async for event in orch.run_pipeline_streaming("prod-1")]

        assert KEEP_ALIVE in events
        data = _sse_events([event for event in events if event != KEEP_ALIVE])
        assert [event["agent"] for event in data] == ["scout", "scout", "analyst", "error"]
        assert data[-1]["content"] == ANALYST_STOPPED

    @pytest.mark.asyncio
    async def test_closing_the_stream_cancels_the_pending_agent_call(self, short_interval):
        orch = self._orchestrator()
        cancelled = asyncio.Event()

        async def stuck_scout(*_args, **_kwargs):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        orch._run_scout = stuck_scout
        stream = orch.run_pipeline_streaming("prod-1")

        assert (await anext(stream)).startswith("data: ")  # the Scout starts
        assert await asyncio.wait_for(anext(stream), timeout=2) == KEEP_ALIVE
        await stream.aclose()  # the client went away

        await asyncio.wait_for(cancelled.wait(), timeout=1)
        orch._run_analyst.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_closing_the_stream_as_its_agent_call_fails_logs_the_failure_without_its_text(
        self, short_interval, caplog
    ):
        """
        FIX (2026-12-23): the client went away while a heartbeat was on its way to it, and the
        agent call failed meanwhile. Nobody asked the call for its exception, so asyncio logged
        it with its text and traceback ("Task exception was never retrieved"), and a provider's
        text can quote the prompt. The run's own line names its type and place, as for any failure.
        """
        secret = 'provider said: "quota exceeded" for key sk-live-7c1e on prompt <merchant data>'
        orch = self._orchestrator()
        fail, failed = asyncio.Event(), asyncio.Event()

        async def failing_scout(*_args, **_kwargs):
            await fail.wait()
            failed.set()
            raise RuntimeError(secret)

        orch._run_scout = failing_scout
        caplog.set_level(logging.DEBUG)
        stream = orch.run_pipeline_streaming("prod-1")
        assert (await anext(stream)).startswith("data: ")  # the Scout starts
        assert await asyncio.wait_for(anext(stream), timeout=2) == KEEP_ALIVE

        fail.set()
        await failed.wait()
        await asyncio.sleep(0)  # the call has ended, with its exception, before the stream is closed
        await stream.aclose()
        del stream
        for _ in range(10):  # asyncio closes the heartbeats' own generator, which still holds the call
            await asyncio.sleep(0)
        gc.collect()  # asyncio logs an exception nobody asked for when its task is collected

        assert "never retrieved" not in caplog.text
        assert "sk-live-7c1e" not in caplog.text
        errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert len(errors) == 1, errors
        assert re.fullmatch(
            r"\[AUTONOMOUS\] Pipeline error \(RuntimeError\)"
            r" at tests/test_autonomous_orchestrator\.py:\d+ in failing_scout, as the client left",
            errors[0],
        ), errors[0]
        orch._run_analyst.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failure_the_stream_reported_is_logged_once(self, short_interval, caplog):
        """The client reads the error event, then goes away: the line above is not written a second time."""
        orch = self._orchestrator()
        orch._run_scout = AsyncMock(side_effect=RuntimeError("a text that stays out"))
        stream = orch.run_pipeline_streaming("prod-1")
        events = [await anext(stream), await anext(stream)]
        await stream.aclose()

        assert _sse_events(events)[-1]["content"] == PIPELINE_FAILED
        errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert len(errors) == 1, errors
        assert "as the client left" not in errors[0]


class TestErrorOrigin:
    """What a log line has of a failure besides its type: the place it came from."""

    def test_it_is_where_the_error_was_raised_not_where_it_was_caught(self):
        def raises():
            raise RuntimeError("a text that stays out")

        def calls():
            raises()

        with pytest.raises(RuntimeError) as caught:
            calls()

        line = raises.__code__.co_firstlineno + 1
        assert error_origin(caught.value) == f"tests/test_autonomous_orchestrator.py:{line} in raises"

    def test_a_fault_a_library_notices_is_found_by_the_line_of_ours_that_called_it(self):
        """pydantic/main.py alone would lead nowhere, or to our own main.py."""

        def asks_too_much():
            PricingDecision.model_validate({"recommended_price": "a text that stays out"})

        with pytest.raises(ValidationError) as caught:
            asks_too_much()

        line = asks_too_much.__code__.co_firstlineno + 1
        place = error_origin(caught.value)
        assert re.fullmatch(
            rf"tests/test_autonomous_orchestrator\.py:{line} in asks_too_much, raised at pydantic/main\.py:\d+ in \w+",
            place,
        ), place

    def test_an_error_that_was_never_raised_has_no_place(self):
        assert error_origin(RuntimeError("a text that stays out")) == "an unknown place"

    @pytest.mark.asyncio
    async def test_a_fault_of_our_own_is_found_by_its_log_line(self, caplog):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch._run_scout = AsyncMock(return_value=None)  # no signal: reading one of its fields fails

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert events[-1]["content"] == PIPELINE_FAILED
        errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert re.fullmatch(
            r"\[AUTONOMOUS\] Pipeline error \(AttributeError\)"
            r" at ai_trend_analysis/autonomous_orchestrator\.py:\d+ in run_pipeline_streaming",
            errors[0],
        ), errors[0]


class TestRunPipelineStreaming:
    @pytest.mark.asyncio
    async def test_yields_sse_events(self):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch._run_scout = AsyncMock(
            return_value=MarketSignal(
                competitor_name="X",
                competitor_price=80.0,
                price_change_pct=-15.0,
                signal_type="price_drop",
                product_category="electronics",
                source="api",
                confidence=0.85,
            )
        )
        orch._run_analyst = AsyncMock(
            return_value=MarketAssessment(
                sentiment_score=-0.42,
                sentiment_label="bearish",
                demand_elasticity=-1.8,
                risk_level="medium",
                risk_factors=[],
                opportunity_score=0.65,
                market_context="Bearish",
                recommended_direction="decrease",
                max_safe_change_pct=15.0,
            )
        )
        orch._run_strategist = AsyncMock(
            return_value=PricingDecision(
                recommended_price=87.99,
                current_price=99.99,
                change_pct=-12.0,
                confidence_score=0.87,
                reasoning="Decrease",
                action="execute",
                risk_acknowledgment="Known",
                expected_revenue_impact="Positive",
                tx_hash="0xabc",
                executed_at="2026-02-08T12:00:00Z",
            )
        )

        events = []
        async for event in orch.run_pipeline_streaming("prod-1"):
            events.append(event)

        assert len(events) > 0
        assert all(e.startswith("data: ") for e in events)
        # Should have scout, analyst, strategist, execution, pipeline events
        all_text = " ".join(events)
        assert "scout" in all_text
        assert "analyst" in all_text
        assert "strategist" in all_text

    @pytest.mark.asyncio
    async def test_the_scout_is_given_the_products_category_and_name(self):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch._run_scout = AsyncMock(side_effect=RuntimeError("the run may stop here"))

        async for _event in orch.run_pipeline_streaming("prod-2", product_category="", product_name="Wooden train"):
            pass

        (call,) = orch._run_scout.await_args_list
        assert call.args == ("prod-2", "")
        assert call.kwargs["product_name"] == "Wooden train"

    @pytest.mark.asyncio
    async def test_error_yields_error_event(self):
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch._run_scout = AsyncMock(side_effect=Exception("API timeout"))

        events = []
        async for event in orch.run_pipeline_streaming("prod-1"):
            events.append(event)

        assert any("error" in e for e in events)

    @pytest.mark.asyncio
    async def test_unexpected_error_is_reported_with_fixed_text(self):
        """
        BUG-326: the merchant sees fixed text. The server log names the exception's class only
        (2026-12-21: test_a_failed_model_call_is_logged_by_its_class_only).
        """
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch._run_scout = AsyncMock(side_effect=RuntimeError("upstream said: request id 4f2c-detail"))

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert [event["agent"] for event in events] == ["scout", "error"]
        assert events[-1]["content"] == PIPELINE_FAILED
        assert "4f2c-detail" not in json.dumps(events)

    @pytest.mark.asyncio
    async def test_a_failed_model_call_is_logged_by_its_class_only(self, caplog):
        """
        FIX (2026-12-21): the stream's failure was logged with logger.exception, whose traceback
        prints the exception's text, and a provider's error text can quote the prompt. The log
        line names the exception's class; no line carries a traceback or the text.
        """
        secret = 'provider said: "quota exceeded" for key sk-live-7c1e on prompt <merchant data>'
        ai = _fake_ai([RuntimeError(secret)])  # the Scout's first model call raises it
        orch = AutonomousOrchestrator(ai=ai)
        caplog.set_level(logging.DEBUG)

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert [event["agent"] for event in events] == ["scout", "error"]
        assert (events[-1]["phase"], events[-1]["content"]) == ("failed", PIPELINE_FAILED)
        assert ai.generate_content_with_config.await_count == 1
        assert [record.name for record in caplog.records if record.exc_info or record.exc_text] == []
        for leak in ("sk-live-7c1e", "quota exceeded", "merchant data"):
            assert leak not in json.dumps(events)
            assert not any(leak in record.getMessage() for record in caplog.records)
            assert leak not in caplog.text
        errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert re.fullmatch(rf"\[AUTONOMOUS\] Pipeline error \(RuntimeError\) at {MODEL_CALL}", errors[0]), errors[0]

    @pytest.mark.asyncio
    async def test_a_failed_model_calls_status_code_stays_in_its_log_line(self, caplog):
        """The line has what services.ai_generator's error_summary keeps, type, code and status, and the place."""

        class ProviderError(Exception):
            code = 429
            status = "RESOURCE_EXHAUSTED"

        secret = 'provider said: "quota exceeded" for key sk-live-7c1e on prompt <merchant data>'
        orch = AutonomousOrchestrator(ai=_fake_ai([ProviderError(secret)]))
        caplog.set_level(logging.DEBUG)

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert events[-1]["content"] == PIPELINE_FAILED
        errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert re.fullmatch(
            r"\[AUTONOMOUS\] Pipeline error \(ProviderError\(code=429, status=RESOURCE_EXHAUSTED\)\)"
            rf" at {MODEL_CALL}",
            errors[0],
        ), errors[0]
        assert [record.name for record in caplog.records if record.exc_info or record.exc_text] == []
        for leak in ("sk-live-7c1e", "quota exceeded", "merchant data"):
            assert leak not in caplog.text

    @pytest.mark.asyncio
    async def test_unusable_analyst_answer_ends_the_stream_with_a_fixed_error(self):
        """BUG-326: no made-up assessment, no strategist, execution or "logged on-chain" event after it."""
        orch, _generate = _orchestrator_with_replies(
            [_text_only_response(json.dumps(SCOUT_ANSWER)), _text_only_response("bad json")]
        )
        orch._run_strategist = AsyncMock()

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert [event["agent"] for event in events] == ["scout", "scout", "analyst", "error"]
        assert events[-1]["phase"] == "failed"
        assert events[-1]["content"] == ANALYST_STOPPED
        assert events[-1]["data"] == {"failed_agent": "analyst", "reason": "unreadable_response"}
        sent = json.dumps(events)
        for detail in ("unparseable", "Expecting value", "validation error", "bearish"):
            assert detail not in sent
        orch._run_strategist.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_stream_shows_that_a_requested_write_was_refused(self):
        """The merchant sees the refusal in the Strategist's event, and no claim that anything was logged."""
        orch, _generate = _orchestrator_with_replies(
            [
                _text_only_response(json.dumps(SCOUT_ANSWER)),
                _text_only_response(_assessment_answer()),  # a decrease of at most 12%
                _write_call_response(product_id="prod-1", new_price=70.0, confidence=0.95),
            ]
        )

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert [event["agent"] for event in events][-2:] == ["strategist", "pipeline"]
        strategist = json.loads(events[-2]["content"])
        assert strategist["action"] == "escalate"
        assert strategist["reasoning"].startswith(
            _refused("the requested price is outside the allowed range ($88.00 to $99.99)")
        )
        assert events[-1]["content"] == LAST_EVENT_NOT_WRITTEN

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("decision", "last_event"),
        [
            pytest.param(_hold_decision(), LAST_EVENT_NOT_WRITTEN, id="hold"),
            pytest.param(
                _hold_decision().model_copy(update={"action": "escalate"}), LAST_EVENT_NOT_WRITTEN, id="escalate"
            ),
            pytest.param(
                _hold_decision().model_copy(
                    update={
                        "action": "execute",
                        "recommended_price": 85.0,
                        "change_pct": -14.99,
                        "tx_hash": "0xabc",
                        "executed_at": "2026-12-11T00:00:00Z",
                    }
                ),
                LAST_EVENT_WRITTEN,
                id="execute",
            ),
        ],
    )
    async def test_the_last_event_says_whether_a_price_was_written(self, decision, last_event):
        """
        It used to say "All decisions logged on-chain." after a hold too, when nothing was written,
        and after a write it claimed a real on-chain log: the write is simulated.
        """
        orch = AutonomousOrchestrator(ai=_fake_ai())
        orch._run_scout = AsyncMock(return_value=_price_drop_signal(confidence=0.85))
        orch._run_analyst = AsyncMock(return_value=_decrease_assessment(max_safe_change_pct=15.0))
        orch._run_strategist = AsyncMock(return_value=decision)

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert (events[-1]["agent"], events[-1]["phase"], events[-1]["is_complete"]) == ("pipeline", "complete", True)
        assert events[-1]["content"] == last_event

    @pytest.mark.asyncio
    async def test_unusable_scout_answer_ends_the_stream_before_the_analyst(self, caplog):
        orch, _generate = _orchestrator_with_replies([_text_only_response("not json")])
        orch._run_analyst = AsyncMock()

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        assert [event["agent"] for event in events] == ["scout", "error"]
        assert events[-1]["content"] == SCOUT_STOPPED
        assert events[-1]["data"] == {"failed_agent": "scout", "reason": "unreadable_response"}
        orch._run_analyst.assert_not_awaited()
        ends = [record.getMessage() for record in caplog.records if "Pipeline" in record.getMessage()]
        assert ends == ["[AUTONOMOUS] Pipeline stopped: the scout agent's answer could not be used"]


def _calling_response(name: str, args: dict) -> _types.SimpleNamespace:
    """A model answer that calls one function and has no text, as Gemini answers then."""
    call = _types.SimpleNamespace(name=name, args=args, id=None)
    part = _types.SimpleNamespace(text=None, function_call=call, thought=None, thought_signature=b"sig")
    return _answer_of(part)


_SIMULATED_SCOUT = [
    _calling_response("fetch_competitor_price", {"product_category": "electronics"}),
    _text_only_response(json.dumps(SCOUT_ANSWER)),
]
_SIMULATED_ANALYST = [
    _calling_response("analyze_sentiment", {"product_category": "electronics"}),
    _text_only_response(_assessment_answer()),
]
_WRITE_89_99 = _write_call_response(product_id="prod-1", new_price=89.99, confidence=0.9)


class TestWhatIsSimulatedIsSaidToBe:
    """
    A demo: four of the Scout's and Analyst's functions (and the Strategist's
    calculate_optimal_price) answer with fixed or simulated values, and the chain write is
    simulated (a made-up transaction hash; nothing reaches a chain, the database or a store).
    No text or link sent to a client may claim a real transaction or real measurements.
    """

    @pytest.mark.asyncio
    async def test_a_decision_resting_on_simulated_data_says_so(self):
        orch, _generate = _orchestrator_with_replies(
            [*_SIMULATED_SCOUT, _text_only_response(_assessment_answer()), _WRITE_89_99]
        )

        decision = await orch.run_pipeline("prod-1")

        assert decision.simulated_inputs is True
        assert decision.reasoning.startswith(f"{SIMULATED_DATA} {_written(89.99)} ")

    @pytest.mark.asyncio
    async def test_a_decision_on_the_agents_own_answers_does_not_say_so(self):
        orch, _generate = _orchestrator_with_replies(
            [_text_only_response(json.dumps(SCOUT_ANSWER)), _text_only_response(_assessment_answer()), _WRITE_89_99]
        )

        decision = await orch.run_pipeline("prod-1")

        assert decision.simulated_inputs is False
        assert decision.reasoning == f"{_written(89.99)} Executing the decision."

    @pytest.mark.asyncio
    async def test_a_function_not_declared_for_the_agent_gives_no_simulated_data(self):
        orch, _generate = _orchestrator_with_replies(
            [
                _calling_response(
                    "write_price_to_chain", {"new_price": 1.0}
                ),  # not the Scout's: an error, nothing runs
                _text_only_response(json.dumps(SCOUT_ANSWER)),
                _text_only_response(_assessment_answer()),
                _text_only_response("Hold for now."),
            ]
        )

        decision = await orch.run_pipeline("prod-1")

        assert decision.simulated_inputs is False

    @pytest.mark.asyncio
    async def test_a_function_that_computes_from_its_arguments_gives_no_simulated_data(self):
        """detect_price_change compares the two prices it is given: its result is not demo data."""
        orch, _generate = _orchestrator_with_replies(
            [
                _calling_response(
                    "detect_price_change", {"current_price": 85.0, "last_known_price": 100.0, "product_id": "prod-1"}
                ),
                _text_only_response(json.dumps(SCOUT_ANSWER)),
                _text_only_response(_assessment_answer()),
                _text_only_response("Hold for now."),
            ]
        )

        decision = await orch.run_pipeline("prod-1")

        assert decision.simulated_inputs is False
        assert decision.reasoning == f"{NOT_REQUESTED} Hold for now."

    @pytest.mark.asyncio
    async def test_a_simulated_function_that_failed_gives_no_simulated_data(self):
        """The call ran but its handler raised: the model got an error, not demo data."""
        orch, _generate = _orchestrator_with_replies(
            [
                *_SIMULATED_SCOUT,  # fetch_competitor_price, whose handler fails here
                _text_only_response(_assessment_answer()),
                _text_only_response("Hold for now."),
            ]
        )
        failing = AsyncMock(side_effect=RuntimeError("monitoring API down"))

        with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"_handle_fetch_competitor_price": failing}):
            decision = await orch.run_pipeline("prod-1")

        failing.assert_awaited_once()
        assert decision.simulated_inputs is False
        assert decision.reasoning == f"{NOT_REQUESTED} Hold for now."

    @pytest.mark.asyncio
    async def test_the_stream_marks_each_event_that_rests_on_simulated_data(self):
        """The Scout answered on its own; the Analyst used simulated data, so from there on the events say so."""
        orch, _generate = _orchestrator_with_replies(
            [_text_only_response(json.dumps(SCOUT_ANSWER)), *_SIMULATED_ANALYST, _text_only_response("Hold for now.")]
        )

        events = _sse_events([event async for event in orch.run_pipeline_streaming("prod-1")])

        complete = {event["agent"]: event for event in events if event["phase"] == "complete"}
        assert [complete[agent]["data"] for agent in ("scout", "analyst", "strategist")] == [
            {"simulated_inputs": False},
            {"simulated_inputs": True},
            {"simulated_inputs": True},
        ]
        # The merchant's cards show every key of the content: the flag is there only when it is true.
        assert "simulated_inputs" not in json.loads(complete["scout"]["content"])
        assert json.loads(complete["analyst"]["content"])["simulated_inputs"] is True
        strategist = json.loads(complete["strategist"]["content"])
        assert strategist["simulated_inputs"] is True
        assert strategist["reasoning"].startswith(f"{SIMULATED_DATA} {NOT_REQUESTED}")

    @pytest.mark.asyncio
    async def test_runs_on_one_orchestrator_do_not_share_what_they_learned(self):
        """
        The orchestrator is shared: two runs at the same time, one of them on simulated data.
        Only that one says so.
        """
        built = []

        async def answer(*, contents, config, purpose):
            await asyncio.sleep(0)  # the other run goes on in between
            prompt = contents if isinstance(contents, str) else contents[0].parts[0].text
            simulated = "prod-sim" in prompt or "SimCo" in prompt
            agent = purpose.removeprefix("autonomous.")
            if agent == "scout":
                if simulated and isinstance(contents, str):
                    return _SIMULATED_SCOUT[0]
                return _text_only_response(
                    json.dumps({**SCOUT_ANSWER, "competitor_name": "SimCo" if simulated else "PlainCo"})
                )
            if agent == "analyst":
                return _text_only_response(_assessment_answer())
            return _WRITE_89_99

        ai = _fake_ai()
        ai.generate_content_with_config.side_effect = answer
        orch = AutonomousOrchestrator(ai=ai)

        with patch.dict(AutonomousOrchestrator._run_scout.__globals__, {"types": _recording_types(built)}):
            simulated, plain = await asyncio.gather(orch.run_pipeline("prod-sim"), orch.run_pipeline("prod-plain"))

        assert (simulated.simulated_inputs, plain.simulated_inputs) == (True, False)
        assert simulated.reasoning.startswith(SIMULATED_DATA)
        assert not plain.reasoning.startswith(SIMULATED_DATA)
        assert ai.generate_content_with_config.await_count == 7  # 4 for the simulated run, 3 for the other

    @pytest.mark.asyncio
    async def test_the_simulated_write_is_reported_as_simulated_with_no_explorer_link(self):
        orch, _generate = _orchestrator_with_replies([*_SIMULATED_SCOUT, *_SIMULATED_ANALYST, _WRITE_89_99])

        stream = [event async for event in orch.run_pipeline_streaming("prod-1")]

        events = _sse_events(stream)
        assert [event["agent"] for event in events][-3:] == ["strategist", "execution", "pipeline"]
        strategist, execution, last = events[-3:]
        assert json.loads(strategist["content"])["reasoning"].startswith(f"{SIMULATED_DATA} {_written(89.99)}")
        written = json.loads(execution["content"])
        assert set(written) == {"write", "simulated_tx_hash", "simulated_at"}
        assert written["write"] == (
            "Simulated on-chain write: nothing was sent to a blockchain, and no store price was changed."
        )
        assert written["simulated_tx_hash"].startswith("0x")
        assert last["content"] == LAST_EVENT_WRITTEN
        sent = "".join(stream)
        for claim in ("bscscan", "explorer", "BNB Chain Testnet", "logged on-chain"):
            assert claim not in sent

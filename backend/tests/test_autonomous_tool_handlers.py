"""
Test Suite: Autonomous Pipeline Tool Handlers
===============================================
Tests for every tool function that Gemini agents can invoke.

These handlers bridge AI reasoning and real-world execution:
- fetch_competitor_price → price monitoring APIs
- detect_price_change → signal detection logic
- analyze_sentiment → VADER + Gemini hybrid
- calculate_elasticity → demand modeling
- assess_risk → multi-factor risk scoring
- calculate_optimal_price → pricing optimization (a fixed formula: simulated)
- write_price_to_chain → BNB Chain smart contract (simulated: nothing is sent to a chain)

Run: pytest backend/tests/test_autonomous_tool_handlers.py -v
"""

import sys
import types as _types
from unittest.mock import MagicMock

import pytest

_google = _types.ModuleType("google")
_genai = _types.ModuleType("google.genai")
_genai.Client = MagicMock()
_genai_types = _types.ModuleType("google.genai.types")
_genai_types.Tool = MagicMock()
_genai_types.GoogleSearch = MagicMock()
_genai_types.GenerateContentConfig = MagicMock()
_genai_types.ThinkingConfig = MagicMock()
_genai_types.ToolConfig = MagicMock()
# Also used by the orchestrator: per-request timeouts, and the turns of a tool round. In a run
# where this file imports the orchestrator first, the module stays bound to this stand-in.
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
    _handle_analyze_sentiment,
    _handle_assess_risk,
    _handle_calculate_elasticity,
    _handle_calculate_optimal_price,
    _handle_detect_price_change,
    _handle_fetch_competitor_price,
    _handle_write_price_to_chain,
    handle_tool_call,
)

# ---------------------------------------------------------------------------
# handle_tool_call dispatcher
# ---------------------------------------------------------------------------


class TestToolCallDispatcher:
    """The central dispatcher routes function names to handlers."""

    @pytest.mark.asyncio
    async def test_routes_known_tool_names(self):
        result = await handle_tool_call("fetch_competitor_price", {"product_category": "electronics"})
        assert "competitor_name" in result
        assert "current_price" in result

    @pytest.mark.asyncio
    async def test_returns_error_for_unknown_tool(self):
        result = await handle_tool_call("nonexistent_tool", {})
        assert "error" in result
        assert "Unknown tool" in result["error"]

    @pytest.mark.asyncio
    async def test_all_registered_tools_are_callable(self):
        tools = [
            ("fetch_competitor_price", {"product_category": "test"}),
            ("detect_price_change", {"current_price": 80, "last_known_price": 100, "product_id": "p1"}),
            ("analyze_sentiment", {"product_category": "test"}),
            ("calculate_elasticity", {"product_id": "p1"}),
            ("assess_risk", {"signal": {}, "sentiment_score": -0.5}),
            ("calculate_optimal_price", {"current_price": 100, "assessment": {}, "signal": {}}),
            ("write_price_to_chain", {"product_id": "p1", "new_price": 88, "confidence": 0.9}),
        ]
        for name, args in tools:
            result = await handle_tool_call(name, args)
            assert "error" not in result, f"Tool '{name}' returned error: {result}"


class TestFixedDemoDataIsMarkedSimulated:
    """
    Four of the functions the Scout and the Analyst can call return fixed demo data, the values
    the removed BUG-326 fallback used to make up (sentiment -0.42, elasticity -1.8, medium risk,
    CompetitorX at 89.99). The tool loop gives their results to the model, so each one says it
    is simulated, and none names a source it did not use.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("name", "args"),
        [
            ("fetch_competitor_price", {"product_category": "electronics"}),
            ("analyze_sentiment", {"product_category": "electronics"}),
            ("calculate_elasticity", {"product_id": "p1"}),
            ("assess_risk", {"signal": {}, "sentiment_score": -0.5}),
        ],
    )
    async def test_the_result_says_it_is_simulated(self, name, args):
        result = await handle_tool_call(name, args)

        assert result["simulated"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("name", "args"),
        [
            # A fixed formula (12% down, 5% up, kept within the allowed range): not an optimization.
            ("calculate_optimal_price", {"current_price": 100.0, "assessment": {"recommended_direction": "decrease"}}),
            # A made-up transaction hash: nothing reaches a chain, the database or a store.
            ("write_price_to_chain", {"product_id": "p1", "new_price": 87.99, "confidence": 0.9}),
        ],
    )
    async def test_the_strategists_results_say_they_are_simulated(self, name, args):
        result = await handle_tool_call(name, args)

        assert result["simulated"] is True

    @pytest.mark.asyncio
    async def test_detect_price_change_computes_from_its_arguments_and_is_not_marked(self):
        result = await handle_tool_call(
            "detect_price_change", {"current_price": 85.0, "last_known_price": 100.0, "product_id": "p1"}
        )

        assert "simulated" not in result

    @pytest.mark.asyncio
    async def test_the_competitor_price_names_no_source_it_did_not_use(self):
        """It said "google_search_grounding": no search runs behind it."""
        result = await handle_tool_call("fetch_competitor_price", {"product_category": "electronics"})

        assert result["source"] == "simulated"


# ---------------------------------------------------------------------------
# fetch_competitor_price
# ---------------------------------------------------------------------------


class TestFetchCompetitorPrice:
    @pytest.mark.asyncio
    async def test_returns_required_fields(self):
        result = await _handle_fetch_competitor_price({"product_category": "electronics"})
        assert "competitor_name" in result
        assert "current_price" in result
        assert "previous_price" in result
        assert "currency" in result
        assert "source" in result

    @pytest.mark.asyncio
    async def test_returns_numeric_prices(self):
        result = await _handle_fetch_competitor_price({"product_category": "electronics"})
        assert isinstance(result["current_price"], (int, float))
        assert isinstance(result["previous_price"], (int, float))

    @pytest.mark.asyncio
    async def test_passes_category_through(self):
        result = await _handle_fetch_competitor_price({"product_category": "fashion"})
        assert result["product"] == "fashion"

    @pytest.mark.asyncio
    async def test_includes_timestamp(self):
        result = await _handle_fetch_competitor_price({"product_category": "test"})
        assert "last_updated" in result


# ---------------------------------------------------------------------------
# detect_price_change
# ---------------------------------------------------------------------------


class TestDetectPriceChange:
    @pytest.mark.asyncio
    async def test_detects_significant_drop(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 85.0,
                "last_known_price": 100.0,
                "product_id": "test-001",
            }
        )
        assert result["change_detected"] is True
        assert result["change_pct"] == -15.0
        assert result["signal_type"] == "price_drop"

    @pytest.mark.asyncio
    async def test_detects_significant_increase(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 110.0,
                "last_known_price": 100.0,
                "product_id": "test-001",
            }
        )
        assert result["change_detected"] is True
        assert result["change_pct"] == 10.0
        assert result["signal_type"] == "price_increase"

    @pytest.mark.asyncio
    async def test_stable_when_change_below_threshold(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 99.0,
                "last_known_price": 100.0,
                "product_id": "test-001",
            }
        )
        assert result["change_detected"] is False
        assert result["signal_type"] == "stable"

    @pytest.mark.asyncio
    async def test_high_significance_for_large_changes(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 80.0,
                "last_known_price": 100.0,
                "product_id": "test-001",
            }
        )
        assert result["significance"] == "high"

    @pytest.mark.asyncio
    async def test_medium_significance_for_moderate_changes(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 93.0,
                "last_known_price": 100.0,
                "product_id": "test-001",
            }
        )
        assert result["significance"] == "medium"

    @pytest.mark.asyncio
    async def test_handles_zero_last_price_gracefully(self):
        result = await _handle_detect_price_change(
            {
                "current_price": 50.0,
                "last_known_price": 0,
                "product_id": "test-001",
            }
        )
        assert result["change_pct"] == 0
        assert result["change_detected"] is False


# ---------------------------------------------------------------------------
# analyze_sentiment
# ---------------------------------------------------------------------------


class TestAnalyzeSentiment:
    @pytest.mark.asyncio
    async def test_returns_sentiment_structure(self):
        result = await _handle_analyze_sentiment({"product_category": "electronics"})
        assert "sentiment_score" in result
        assert "sentiment_label" in result
        assert "mention_count" in result
        assert "platforms" in result

    @pytest.mark.asyncio
    async def test_sentiment_score_in_valid_range(self):
        result = await _handle_analyze_sentiment({"product_category": "test"})
        assert -1.0 <= result["sentiment_score"] <= 1.0

    @pytest.mark.asyncio
    async def test_platforms_breakdown_provided(self):
        result = await _handle_analyze_sentiment({"product_category": "test"})
        platforms = result["platforms"]
        assert "reddit" in platforms
        assert "twitter" in platforms

    @pytest.mark.asyncio
    async def test_respects_timeframe_parameter(self):
        result = await _handle_analyze_sentiment(
            {
                "product_category": "test",
                "timeframe_hours": 48,
            }
        )
        assert result["timeframe_hours"] == 48

    @pytest.mark.asyncio
    async def test_default_timeframe_is_24_hours(self):
        result = await _handle_analyze_sentiment({"product_category": "test"})
        assert result["timeframe_hours"] == 24


# ---------------------------------------------------------------------------
# calculate_elasticity
# ---------------------------------------------------------------------------


class TestCalculateElasticity:
    @pytest.mark.asyncio
    async def test_returns_elasticity_structure(self):
        result = await _handle_calculate_elasticity({"product_id": "test-001"})
        assert "elasticity_coefficient" in result
        assert "interpretation" in result
        assert "optimal_range" in result

    @pytest.mark.asyncio
    async def test_coefficient_is_negative_for_normal_goods(self):
        result = await _handle_calculate_elasticity({"product_id": "test-001"})
        assert result["elasticity_coefficient"] < 0

    @pytest.mark.asyncio
    async def test_optimal_range_has_min_max(self):
        result = await _handle_calculate_elasticity({"product_id": "test-001"})
        assert result["optimal_range"]["min"] < result["optimal_range"]["max"]


# ---------------------------------------------------------------------------
# assess_risk
# ---------------------------------------------------------------------------


class TestAssessRisk:
    @pytest.mark.asyncio
    async def test_returns_risk_structure(self):
        result = await _handle_assess_risk({"signal": {}, "sentiment_score": -0.5})
        assert "risk_level" in result
        assert "risk_factors" in result
        assert "mitigation" in result

    @pytest.mark.asyncio
    async def test_risk_factors_is_list(self):
        result = await _handle_assess_risk({"signal": {}, "sentiment_score": -0.3})
        assert isinstance(result["risk_factors"], list)
        assert len(result["risk_factors"]) > 0

    @pytest.mark.asyncio
    async def test_includes_revenue_risk_projection(self):
        result = await _handle_assess_risk({"signal": {}, "sentiment_score": -0.5})
        assert "revenue_risk_if_no_action" in result


# ---------------------------------------------------------------------------
# calculate_optimal_price
# ---------------------------------------------------------------------------


def _optimal_price_args(direction: str, max_safe_change_pct: float = 15.0) -> dict:
    """calculate_optimal_price's arguments for a $100.00 product costing $45.00 with a 20% margin floor."""
    return {
        "current_price": 100.0,
        "cost_basis": 45.0,
        "margin_floor_pct": 20.0,
        "assessment": {"recommended_direction": direction, "max_safe_change_pct": max_safe_change_pct},
        "signal": {},
    }


class TestCalculateOptimalPrice:
    @pytest.mark.asyncio
    async def test_decrease_direction_lowers_price(self):
        result = await _handle_calculate_optimal_price(_optimal_price_args("decrease"))
        assert result["optimal_price"] < 100.0

    @pytest.mark.asyncio
    async def test_increase_direction_raises_price(self):
        result = await _handle_calculate_optimal_price(_optimal_price_args("increase"))
        assert result["optimal_price"] > 100.0

    @pytest.mark.asyncio
    async def test_hold_direction_gives_no_price(self):
        """A hold allows no price change: there is no price to suggest (it suggested the current one)."""
        result = await _handle_calculate_optimal_price(_optimal_price_args("hold"))
        assert result["optimal_price"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("direction", ["decrease", "increase"])
    async def test_stays_within_the_max_safe_change_and_the_minimum_price(self, direction):
        result = await _handle_calculate_optimal_price(_optimal_price_args(direction, max_safe_change_pct=3.0))
        assert result["optimal_price"] == (97.0 if direction == "decrease" else 103.0)

    @pytest.mark.asyncio
    async def test_gives_no_confidence(self):
        """It answered a fixed 0.87, a confidence the Strategist could pass on as its own."""
        result = await _handle_calculate_optimal_price(_optimal_price_args("decrease"))
        assert "confidence" not in result

    @pytest.mark.asyncio
    async def test_returns_weighted_factors(self):
        result = await _handle_calculate_optimal_price(
            {
                "current_price": 100.0,
                "assessment": {},
                "signal": {},
            }
        )
        factors = result["factors_weighted"]
        assert sum(factors.values()) == pytest.approx(1.0, abs=0.01)

    @pytest.mark.asyncio
    async def test_change_pct_consistent_with_prices(self):
        result = await _handle_calculate_optimal_price(_optimal_price_args("decrease"))
        expected_pct = (result["optimal_price"] - 100.0) / 100.0 * 100
        assert result["change_pct"] == pytest.approx(expected_pct, abs=0.1)


# ---------------------------------------------------------------------------
# write_price_to_chain
# ---------------------------------------------------------------------------


class TestWritePriceToChain:
    @pytest.mark.asyncio
    async def test_returns_success_with_tx_hash(self):
        result = await _handle_write_price_to_chain(
            {
                "product_id": "test-001",
                "new_price": 87.99,
                "confidence": 0.87,
            }
        )
        assert result["success"] is True
        assert result["tx_hash"] is not None
        assert result["tx_hash"].startswith("0x")

    @pytest.mark.asyncio
    async def test_tx_hash_is_valid_length(self):
        result = await _handle_write_price_to_chain(
            {
                "product_id": "test-001",
                "new_price": 87.99,
                "confidence": 0.87,
            }
        )
        # Ethereum-style tx hashes are 66 chars (0x + 64 hex)
        assert len(result["tx_hash"]) == 66

    @pytest.mark.asyncio
    async def test_returns_chain_metadata(self):
        result = await _handle_write_price_to_chain(
            {
                "product_id": "test-001",
                "new_price": 87.99,
                "confidence": 0.87,
            }
        )
        assert "chain" in result
        assert "block_number" in result
        assert "gas_used" in result
        assert result["simulated"] is True

    @pytest.mark.asyncio
    async def test_links_to_no_block_explorer(self):
        """The hash is made up: its bscscan link pointed at a transaction that does not exist."""
        result = await _handle_write_price_to_chain(
            {
                "product_id": "test-001",
                "new_price": 87.99,
                "confidence": 0.87,
            }
        )
        assert "explorer_url" not in result
        assert "bscscan" not in str(result)

    @pytest.mark.asyncio
    async def test_returns_execution_timestamp(self):
        result = await _handle_write_price_to_chain(
            {
                "product_id": "test-001",
                "new_price": 87.99,
                "confidence": 0.87,
            }
        )
        assert "executed_at" in result
        assert result["executed_at"] is not None

"""
The Scout's, the Analyst's and the Strategist's tool loop.

All three agents declare functions and their prompts tell the model to use them. When the model
calls one, its answer has no text (google-genai's response.text is None): before the loop,
nothing ran the call, the Scout stopped and the Analyst made up an assessment (BUG-326).

Now the orchestrator runs each call through handle_tool_call (local, simulated data, no side
effects), but only for the functions declared for that agent, sends back the model's turn
unchanged (Gemini 3 needs its thought signatures) and one user turn with the function
responses, and asks again: at most 3 tool rounds, then the run stops with AgentResponseError.

The Strategist's calculate_optimal_price was declared but never answered: it had one request
and no loop. It now runs in the same loop. Its write_price_to_chain is never run as a tool:
a call to it ends the loop, and the orchestrator checks it before the (simulated) write.

The SDK's types are replaced by recorders in the orchestrator module's globals, so the
requests are checked as built, whichever copy of google.genai the module was imported with.
tests/test_autonomous_sdk_wire.py makes the same checks with the real SDK.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest

from services.ai_trend_analysis.autonomous_orchestrator import (
    AgentResponseError,
    AutonomousOrchestrator,
    MarketAssessment,
    MarketSignal,
)

SCOUT_ANSWER = {
    "competitor_name": "X",
    "competitor_price": 80.0,
    "price_change_pct": -15.0,
    "signal_type": "price_drop",
    "product_category": "electronics",
    "source": "api",
    "confidence": 0.9,
}
ASSESSMENT_ANSWER = {
    "sentiment_score": -0.42,
    "sentiment_label": "bearish",
    "demand_elasticity": -1.8,
    "risk_level": "medium",
    "risk_factors": ["Competitor undercut"],
    "opportunity_score": 0.65,
    "market_context": "Bearish market",
    "recommended_direction": "decrease",
    "max_safe_change_pct": 15.0,
}
SIGNAL = MarketSignal(**SCOUT_ANSWER)
ASSESSMENT = MarketAssessment(**ASSESSMENT_ANSWER)  # a decrease of at most 15%: $85.00 to $99.99 from $99.99
CALCULATE_ARGS = {
    "current_price": 99.99,
    "assessment": {"recommended_direction": "decrease", "max_safe_change_pct": 15.0},
    "signal": {"competitor_price": 80.0, "confidence": 0.9},
}
# calculate_optimal_price runs with the run's own numbers (those of _run_strategist(SIGNAL,
# ASSESSMENT, 99.99, 45.0, 20.0, ...)) in place of the model's copies of them.
RUN_NUMBERS = {
    "current_price": 99.99,
    "cost_basis": 45.0,
    "margin_floor_pct": 20.0,
    "assessment": {"recommended_direction": "decrease", "max_safe_change_pct": 15.0},
}
CALCULATE_ARGS_RUN = {**CALCULATE_ARGS, **RUN_NUMBERS}


def _record(**kwargs) -> SimpleNamespace:
    return SimpleNamespace(**kwargs)


RECORDING_TYPES = SimpleNamespace(
    Tool=MagicMock(name="Tool"),
    GoogleSearch=MagicMock(name="GoogleSearch"),
    GenerateContentConfig=_record,
    ThinkingConfig=_record,
    ToolConfig=_record,
    HttpOptions=_record,
    Content=_record,
    Part=_record,
    FunctionResponse=_record,
)


def _text_reply(text: str | None) -> SimpleNamespace:
    """An answer of one text part, shaped like google-genai's GenerateContentResponse."""
    content = SimpleNamespace(role="model", parts=[SimpleNamespace(text=text, function_call=None, thought=None)])
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(content=content)], function_calls=None)


def _calling(*calls: tuple) -> SimpleNamespace:
    """An answer that calls functions: one part per (name, args[, id]); no text, as Gemini answers then."""
    parts = []
    for name, args, *call_id in calls:
        function_call = SimpleNamespace(name=name, args=args, id=call_id[0] if call_id else None)
        parts.append(SimpleNamespace(text=None, function_call=function_call, thought=None, thought_signature=b"sig"))
    content = SimpleNamespace(role="model", parts=parts)
    return SimpleNamespace(
        text=None, candidates=[SimpleNamespace(content=content)], function_calls=[p.function_call for p in parts]
    )


def _calling_with_text(text: str, *calls: tuple) -> SimpleNamespace:
    """An answer with a text part before its function calls (google-genai's .text then gives that text)."""
    answer = _calling(*calls)
    answer.candidates[0].content.parts.insert(0, SimpleNamespace(text=text, function_call=None, thought=None))
    answer.text = text
    return answer


def _write(price: float, confidence: float = 0.9, call_id: str | None = None) -> tuple:
    return ("write_price_to_chain", {"product_id": "prod-1", "new_price": price, "confidence": confidence}, call_id)


def _orchestrator(replies: list) -> tuple[AutonomousOrchestrator, AsyncMock]:
    """
    An orchestrator whose model calls are answered by `replies`, in order; returns it and the
    model-call mock. The service of services/ai_generator.py is replaced by a fake (injected).
    """
    from services.ai_generator import AIGeneratorService

    ai = create_autospec(AIGeneratorService, instance=True, name="ai_generator")  # its signatures
    ai.supports_gemini_config.return_value = True
    ai.generate_content_with_config.side_effect = replies
    return AutonomousOrchestrator(ai=ai), ai.generate_content_with_config


@pytest.fixture
def module_globals():
    """The orchestrator module's globals, with the SDK types replaced by recorders for the test."""
    names = AutonomousOrchestrator._run_scout.__globals__
    with patch.dict(names, {"types": RECORDING_TYPES}):
        yield names


@pytest.fixture
def handlers(module_globals):
    """handle_tool_call, spied on: the real (simulated) handlers still run."""
    real = module_globals["handle_tool_call"]
    spy = AsyncMock(side_effect=real)
    with patch.dict(module_globals, {"handle_tool_call": spy}):
        yield spy


def _contents(call) -> object:
    return call.kwargs["contents"]


class TestScoutToolLoop:
    async def test_runs_the_called_function_and_asks_again_with_its_result(self, handlers):
        call_turn = _calling(("fetch_competitor_price", {"product_category": "electronics"}))
        orchestrator, generate = _orchestrator([call_turn, _text_reply(json.dumps(SCOUT_ANSWER))])

        signal = await orchestrator._run_scout("prod-1", "electronics")

        assert signal == MarketSignal(**{**SCOUT_ANSWER, "timestamp": signal.timestamp})
        handlers.assert_awaited_once_with("fetch_competitor_price", {"product_category": "electronics"})
        first, second = generate.await_args_list
        prompt = _contents(first)
        assert isinstance(prompt, str)  # the first request is the plain prompt, as before
        user, model, answers = _contents(second)
        assert (user.role, [part.text for part in user.parts]) == ("user", [prompt])
        assert model is call_turn.candidates[0].content  # the model's turn, unchanged
        assert answers.role == "user"
        (part,) = answers.parts
        assert part.function_response.name == "fetch_competitor_price"
        assert part.function_response.response["competitor_name"] == "CompetitorX"  # the simulated handler's data
        assert part.function_response.response["simulated"] is True  # and the model is told so
        assert second.kwargs["config"] is first.kwargs["config"]

    async def test_answer_without_function_calls_needs_one_request(self, handlers):
        orchestrator, generate = _orchestrator([_text_reply(json.dumps(SCOUT_ANSWER))])

        await orchestrator._run_scout("prod-1", "electronics")

        assert generate.await_count == 1
        handlers.assert_not_awaited()


class TestAnalystToolLoop:
    async def test_answers_every_call_of_a_turn_in_order_with_its_id(self, handlers):
        call_turn = _calling(
            ("analyze_sentiment", {"product_category": "electronics"}, "call-1"),
            ("calculate_elasticity", {"product_id": "prod-1"}, "call-2"),
        )
        orchestrator, generate = _orchestrator([call_turn, _text_reply(json.dumps(ASSESSMENT_ANSWER))])

        assessment = await orchestrator._run_analyst(SIGNAL)

        assert assessment == MarketAssessment(**ASSESSMENT_ANSWER)
        assert [call.args[0] for call in handlers.await_args_list] == ["analyze_sentiment", "calculate_elasticity"]
        _user, _model, answers = _contents(generate.await_args_list[1])
        responses = [part.function_response for part in answers.parts]
        assert [(r.name, r.id) for r in responses] == [
            ("analyze_sentiment", "call-1"),
            ("calculate_elasticity", "call-2"),
        ]
        assert responses[0].response["sentiment_score"] == -0.42
        assert responses[1].response["elasticity_coefficient"] == -1.8
        assert [r.response["simulated"] for r in responses] == [True, True]  # fixed demo data, and said to be

    @pytest.mark.parametrize("name", ["write_price_to_chain", "fetch_competitor_price", "delete_everything"])
    async def test_a_function_not_declared_for_the_agent_gets_an_error_and_runs_nothing(self, module_globals, name):
        write_price = AsyncMock()
        handle_tool_call = AsyncMock()
        orchestrator, generate = _orchestrator(
            [_calling((name, {"new_price": 1.0}, "call-9")), _text_reply(json.dumps(ASSESSMENT_ANSWER))]
        )

        with patch.dict(
            module_globals, {"_handle_write_price_to_chain": write_price, "handle_tool_call": handle_tool_call}
        ):
            await orchestrator._run_analyst(SIGNAL)

        write_price.assert_not_awaited()
        handle_tool_call.assert_not_awaited()
        _user, _model, answers = _contents(generate.await_args_list[1])
        (part,) = answers.parts
        assert (part.function_response.name, part.function_response.id) == (name, "call-9")
        assert set(part.function_response.response) == {"error"}

    async def test_a_failing_function_is_answered_with_an_error_and_the_loop_goes_on(self, module_globals):
        failing = AsyncMock(side_effect=TypeError("unsupported operand"))
        orchestrator, generate = _orchestrator(
            [
                _calling(("assess_risk", {"signal": {}, "sentiment_score": "x"})),
                _text_reply(json.dumps(ASSESSMENT_ANSWER)),
            ]
        )

        with patch.dict(module_globals, {"handle_tool_call": failing}):
            assessment = await orchestrator._run_analyst(SIGNAL)

        assert assessment.recommended_direction == "decrease"
        _user, _model, answers = _contents(generate.await_args_list[1])
        assert set(answers.parts[0].function_response.response) == {"error"}


class TestBoundedRounds:
    @pytest.mark.parametrize("agent", ["scout", "analyst"])
    async def test_stops_after_three_tool_rounds_without_an_answer(self, handlers, agent):
        name = "detect_price_change" if agent == "scout" else "assess_risk"
        args = (
            {"current_price": 1.0, "last_known_price": 2.0, "product_id": "p"} if agent == "scout" else {"signal": {}}
        )
        orchestrator, generate = _orchestrator([_calling((name, args)) for _ in range(4)])

        with pytest.raises(AgentResponseError, match="agent produced unparseable response") as raised:
            if agent == "scout":
                await orchestrator._run_scout("prod-1", "electronics")
            else:
                await orchestrator._run_analyst(SIGNAL)

        assert raised.value.agent == agent
        assert generate.await_count == 4  # the first request, then one per tool round
        assert handlers.await_count == 3
        # Every round adds the model's turn and the function responses to the conversation.
        assert [len(_contents(call)) for call in generate.await_args_list[1:]] == [3, 5, 7]

    async def test_an_answer_in_the_third_round_is_used(self, handlers):
        call = _calling(("analyze_sentiment", {"product_category": "electronics"}))
        orchestrator, generate = _orchestrator([call, call, call, _text_reply(json.dumps(ASSESSMENT_ANSWER))])

        assessment = await orchestrator._run_analyst(SIGNAL)

        assert assessment.max_safe_change_pct == 15.0
        assert generate.await_count == 4

    async def test_no_text_and_no_function_call_is_an_unusable_answer(self, handlers):
        orchestrator, _generate = _orchestrator([_text_reply(None)])

        with pytest.raises(AgentResponseError, match="Analyst agent produced unparseable response"):
            await orchestrator._run_analyst(SIGNAL)
        handlers.assert_not_awaited()


class TestWhitespaceIsNotAnAnswer:
    """
    A text part of whitespace counted as the agent's answer: the loop stopped there without
    running the call next to it, and the run stopped on an answer of " " or "\\n".
    """

    @pytest.mark.parametrize("blank", [" ", "\n", " \t\r\n "])
    @pytest.mark.parametrize("agent", ["scout", "analyst"])
    async def test_whitespace_next_to_a_call_does_not_end_the_loop(self, handlers, agent, blank):
        if agent == "scout":
            turn = _calling_with_text(blank, ("fetch_competitor_price", {"product_category": "electronics"}))
            answer = SCOUT_ANSWER
        else:
            turn = _calling_with_text(blank, ("analyze_sentiment", {"product_category": "electronics"}))
            answer = ASSESSMENT_ANSWER
        orchestrator, generate = _orchestrator([turn, _text_reply(json.dumps(answer))])

        if agent == "scout":
            result = await orchestrator._run_scout("prod-1", "electronics")
        else:
            result = await orchestrator._run_analyst(SIGNAL)

        assert {key: getattr(result, key) for key in answer} == answer
        handlers.assert_awaited_once()
        assert generate.await_count == 2

    async def test_whitespace_next_to_a_call_does_not_end_the_strategists_loop(self, handlers):
        turn = _calling_with_text("\n", ("calculate_optimal_price", CALCULATE_ARGS))
        orchestrator, generate = _orchestrator([turn, _text_reply("Hold: the gain is too small.")])

        decision = await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        handlers.assert_awaited_once_with("calculate_optimal_price", CALCULATE_ARGS_RUN)
        assert generate.await_count == 2
        assert decision.reasoning.endswith(" Hold: the gain is too small.")


class TestStrategistToolLoop:
    """
    calculate_optimal_price was declared to the Strategist but never answered: one request, no
    loop, so a call to it ended the run with nothing decided. It now runs in the same bounded
    loop as the Scout's and the Analyst's functions (simulated, no side effects). A call to
    write_price_to_chain ends the loop: it is never run as a tool, and the orchestrator checks
    it (confidence, allowed range, direction, minimum price) before the simulated write.
    """

    @pytest.fixture
    def write_price(self, module_globals):
        spy = AsyncMock(return_value={"tx_hash": "0xabc", "executed_at": "2026-12-11T00:00:00Z", "simulated": True})
        with patch.dict(module_globals, {"_handle_write_price_to_chain": spy}):
            yield spy

    async def test_calculate_optimal_price_is_answered_and_the_write_that_follows_is_checked_and_made(
        self, handlers, write_price
    ):
        calculate = _calling(("calculate_optimal_price", CALCULATE_ARGS, "call-3"))
        write = _calling_with_text("Lower the price to $89.99.", _write(89.99, call_id="call-4"))
        orchestrator, generate = _orchestrator([calculate, write])

        decision = await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        handlers.assert_awaited_once_with("calculate_optimal_price", CALCULATE_ARGS_RUN)  # never write_price_to_chain
        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": 89.99, "confidence": 0.9})
        first, second = generate.await_args_list
        prompt = _contents(first)
        assert isinstance(prompt, str)
        user, model, answers = _contents(second)
        assert (user.role, [part.text for part in user.parts]) == ("user", [prompt])
        assert model is calculate.candidates[0].content  # the model's turn, unchanged (thought signatures)
        (part,) = answers.parts
        assert (part.function_response.name, part.function_response.id) == ("calculate_optimal_price", "call-3")
        assert part.function_response.response["simulated"] is True
        assert part.function_response.response["optimal_price"] == 87.99  # 12% off, within $85.00 to $99.99
        assert "confidence" not in part.function_response.response
        assert second.kwargs["config"] is first.kwargs["config"]
        assert (decision.action, decision.recommended_price, decision.tx_hash) == ("execute", 89.99, "0xabc")
        # calculate_optimal_price's answer is simulated: the decision rests on it, and says so.
        assert decision.simulated_inputs is True
        assert decision.reasoning == (
            "Based on simulated demo data. Simulated on-chain write of $89.99: no store price was changed. "
            "Lower the price to $89.99."
        )

    async def test_a_write_call_ends_the_loop_and_the_other_calls_of_its_turn_do_not_run(self, handlers, write_price):
        turn = _calling(("calculate_optimal_price", CALCULATE_ARGS, "call-1"), _write(89.99, call_id="call-2"))
        orchestrator, generate = _orchestrator([turn])

        decision = await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        assert generate.await_count == 1
        handlers.assert_not_awaited()
        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": 89.99, "confidence": 0.9})
        assert (decision.action, decision.simulated_inputs) == ("execute", False)

    async def test_a_write_call_outside_the_allowed_range_ends_the_loop_and_writes_nothing(self, handlers, write_price):
        orchestrator, generate = _orchestrator([_calling(_write(70.0))])

        decision = await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        assert generate.await_count == 1
        handlers.assert_not_awaited()
        write_price.assert_not_awaited()
        assert decision.action == "escalate"

    async def test_text_next_to_a_call_does_not_end_the_strategists_loop(self, handlers, write_price):
        """The Strategist explains before it calls: the call is still answered, and its next answer decides."""
        turn = _calling_with_text("First, the optimal price.", ("calculate_optimal_price", CALCULATE_ARGS))
        orchestrator, generate = _orchestrator([turn, _text_reply("The gain is too small to act on.")])

        decision = await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        handlers.assert_awaited_once_with("calculate_optimal_price", CALCULATE_ARGS_RUN)
        assert generate.await_count == 2
        write_price.assert_not_awaited()
        assert decision.action == "escalate"
        assert decision.reasoning.endswith(" The gain is too small to act on.")
        assert "First, the optimal price." not in decision.reasoning  # the last answer is the decision

    @pytest.mark.parametrize("name", ["fetch_competitor_price", "assess_risk", "delete_everything"])
    async def test_a_function_not_declared_for_the_strategist_gets_an_error_and_runs_nothing(
        self, module_globals, write_price, name
    ):
        handle_tool_call = AsyncMock()
        orchestrator, generate = _orchestrator([_calling((name, {"new_price": 1.0}, "call-9")), _text_reply("Hold.")])

        with patch.dict(module_globals, {"handle_tool_call": handle_tool_call}):
            decision = await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        handle_tool_call.assert_not_awaited()
        write_price.assert_not_awaited()
        _user, _model, answers = _contents(generate.await_args_list[1])
        (part,) = answers.parts
        assert (part.function_response.name, part.function_response.id) == (name, "call-9")
        assert set(part.function_response.response) == {"error"}
        assert decision.simulated_inputs is False

    async def test_stops_after_three_tool_rounds_without_a_decision_and_writes_nothing(self, handlers, write_price):
        call = _calling(("calculate_optimal_price", CALCULATE_ARGS))
        orchestrator, generate = _orchestrator([call for _ in range(4)])

        with pytest.raises(AgentResponseError, match="Strategist agent produced unparseable response") as raised:
            await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        assert raised.value.agent == "strategist"
        assert generate.await_count == 4
        assert handlers.await_count == 3
        write_price.assert_not_awaited()
        assert [len(_contents(call)) for call in generate.await_args_list[1:]] == [3, 5, 7]

    async def test_a_write_after_the_third_round_is_still_checked_and_made(self, handlers, write_price):
        call = _calling(("calculate_optimal_price", CALCULATE_ARGS))
        orchestrator, generate = _orchestrator([call, call, call, _calling(_write(89.99))])

        decision = await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        assert (generate.await_count, handlers.await_count) == (4, 3)
        write_price.assert_awaited_once()
        assert decision.action == "execute"


class TestTheStrategistsCalculationFollowsItsConstraints:
    """
    calculate_optimal_price, answered since the Strategist got its tool loop, cut 12% or added 5%
    whatever the allowed range and the minimum price the prompt states, with a fixed confidence of
    0.87: the Strategist's own function pointed it at prices its write check then refused. It now
    computes with the run's own numbers (the ones the prompt states and the write is checked
    against, whatever copies the model passes) and suggests a price within the allowed range,
    with no confidence: the one written is the Strategist's own.
    """

    @pytest.fixture
    def write_price(self, module_globals):
        spy = AsyncMock(return_value={"tx_hash": "0xabc", "executed_at": "2026-12-11T00:00:00Z", "simulated": True})
        with patch.dict(module_globals, {"_handle_write_price_to_chain": spy}):
            yield spy

    @pytest.mark.parametrize(
        ("current_price", "direction", "max_safe_change_pct", "suggested", "allowed_range"),
        [
            pytest.param(99.99, "decrease", 5.0, 95.0, {"min": 95.0, "max": 99.99}, id="12pct-is-beyond-the-max"),
            pytest.param(60.0, "decrease", 15.0, 54.0, {"min": 54.0, "max": 60.0}, id="12pct-is-below-the-minimum"),
            pytest.param(99.99, "increase", 2.0, 101.98, {"min": 99.99, "max": 101.98}, id="5pct-is-beyond-the-max"),
        ],
    )
    async def test_a_write_of_the_price_it_suggests_is_made(
        self, handlers, write_price, current_price, direction, max_safe_change_pct, suggested, allowed_range
    ):
        assessment = MarketAssessment(
            **{**ASSESSMENT_ANSWER, "recommended_direction": direction, "max_safe_change_pct": max_safe_change_pct}
        )
        calculate = _calling(("calculate_optimal_price", CALCULATE_ARGS, "call-1"))
        orchestrator, generate = _orchestrator([calculate, _calling(_write(suggested))])

        decision = await orchestrator._run_strategist(SIGNAL, assessment, current_price, 45.0, 20.0, "prod-1")

        _user, _model, answers = _contents(generate.await_args_list[1])
        answered = answers.parts[0].function_response.response
        assert (answered["optimal_price"], answered["allowed_range"]) == (suggested, allowed_range)
        assert answered["minimum_price"] == 54.0
        assert "confidence" not in answered
        write_price.assert_awaited_once_with({"product_id": "prod-1", "new_price": suggested, "confidence": 0.9})
        assert (decision.action, decision.recommended_price) == ("execute", suggested)

    async def test_it_computes_with_the_runs_own_numbers_not_the_models(self, handlers, write_price):
        model_args = {
            "current_price": 500.0,
            "cost_basis": 0.0,
            "margin_floor_pct": 0.0,
            "assessment": {"recommended_direction": "increase", "max_safe_change_pct": 90.0},
            "signal": {"competitor_price": 80.0},
        }
        orchestrator, generate = _orchestrator(
            [_calling(("calculate_optimal_price", model_args)), _text_reply("The gain is too small.")]
        )

        await orchestrator._run_strategist(SIGNAL, ASSESSMENT, 99.99, 45.0, 20.0, "prod-1")

        handlers.assert_awaited_once_with("calculate_optimal_price", {**model_args, **RUN_NUMBERS})
        _user, _model, answers = _contents(generate.await_args_list[1])
        answered = answers.parts[0].function_response.response
        assert (answered["optimal_price"], answered["allowed_range"]) == (87.99, {"min": 85.0, "max": 99.99})

    async def test_it_suggests_no_price_when_no_change_is_allowed(self, handlers, write_price):
        hold = MarketAssessment(**{**ASSESSMENT_ANSWER, "recommended_direction": "hold"})
        orchestrator, generate = _orchestrator(
            [_calling(("calculate_optimal_price", CALCULATE_ARGS)), _text_reply("Holding.")]
        )

        decision = await orchestrator._run_strategist(SIGNAL, hold, 99.99, 45.0, 20.0, "prod-1")

        _user, _model, answers = _contents(generate.await_args_list[1])
        answered = answers.parts[0].function_response.response
        assert (answered["optimal_price"], answered["allowed_range"]) == (None, None)
        write_price.assert_not_awaited()
        assert decision.action == "hold"


class TestToolLoopLogging:
    async def test_logs_tool_names_and_rounds_only(self, handlers, caplog):
        orchestrator, _generate = _orchestrator(
            [
                _calling(("analyze_sentiment", {"product_category": "Arg-9d1e"})),
                _text_reply(json.dumps({**ASSESSMENT_ANSWER, "market_context": "Answer-5b7c"})),
            ]
        )

        with caplog.at_level(logging.DEBUG, logger="services.ai_trend_analysis.autonomous_orchestrator"):
            await orchestrator._run_analyst(SIGNAL)

        assert "analyze_sentiment" in caplog.text
        assert "round 1" in caplog.text
        for private in ("Arg-9d1e", "Answer-5b7c", "Analyze this market signal", "CompetitorX", "-0.42"):
            assert private not in caplog.text

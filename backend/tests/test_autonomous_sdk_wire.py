"""
The autonomous pipeline's requests as the real google-genai SDK builds them.

The three agents (Scout, Analyst, Strategist) run in an interpreter of their own, with
the SDK installed in this environment and the application's own modules, untouched by
the stand-in google.genai modules other test files install in this one. Only the SDK's
HTTP layer is replaced (BaseApiClient._async_request_once): each request is recorded as
it would go out (URL, JSON body, timeout) and answered from a script, so nothing is
sent. The child also refuses any non-local connection itself, and never reads
backend/.env (it switches the env file off, as tests/test_app_starts_without_gemini_key.py
does); its environment is built here, with a fake Gemini key. The orchestrator is built the
way the route builds it, so its requests go out through services/ai_generator.py
(generate_content_with_config, the app's one AI entry point, BUG-358) and that service's
own Gemini client.

Scripted answers: the Scout calls its functions in two rounds before it answers, and each
of its answers also holds a search that Google ran for it; the Analyst calls its functions
once (and one that is not declared for it); the Strategist explains and calls
calculate_optimal_price, then explains and calls write_price_to_chain with a price within
the allowed range. The tests check what was sent:
  * the model in each request path;
  * no additionalProperties anywhere in a request (google-genai refuses a response schema
    that has it before sending anything to the Gemini Developer API);
  * no OBJECT parameter without properties, at any depth of any function declaration (the
    Gemini API answers 400 INVALID_ARGUMENT to one);
  * the thinking level of each agent, and none of temperature, top_p, top_k, candidate_count;
  * the flag the Gemini API demands from a request with a built-in tool and functions of ours
    (the Scout's), and no tool config from the other agents;
  * the per-request timeout;
  * that a tool round's request carries the model's turn exactly as it was answered
    (thought signatures and Google's own search included) and one user turn with the
    function responses.
and what was decided: a simulated write, said to be one, on data said to be simulated.

A second child runs the Strategist alone on answers the real SDK parses: answers with nothing
in them (blocked, cut off, an empty or blank text, a thought signature alone) stop the run;
an answer without a write call writes nothing; a write call is checked before it is made.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

pytestmark = [pytest.mark.slow, pytest.mark.timeout(300)]

BACKEND_DIR = Path(__file__).resolve().parents[1]
CLOSED_PORT = "127.0.0.1:9"  # nothing listens on the discard port
MODEL_PATH = "models/gemini-3.6-flash:generateContent"
REMOVED_PARAMETERS = {"temperature", "topP", "topK", "candidateCount"}

CHILD = r'''
import asyncio
import json
import logging
import sys

logging.disable(logging.CRITICAL)


# No network from this interpreter: any connection or lookup that is not local is refused.
def _refuse_network(event, args):
    local = (None, "", "localhost", "127.0.0.1", "::1", b"localhost")
    if event == "socket.getaddrinfo" and args[0] not in local:
        raise RuntimeError("network refused")
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] not in local:
        raise RuntimeError("network refused")


sys.addaudithook(_refuse_network)

# backend/.env is not read: `_env_file=None` is pydantic-settings' own switch.
import pydantic_settings

_load_settings = pydantic_settings.BaseSettings.__init__


def _load_settings_without_env_file(self, *args, **kwargs):
    kwargs.setdefault("_env_file", None)
    _load_settings(self, *args, **kwargs)


pydantic_settings.BaseSettings.__init__ = _load_settings_without_env_file

from google.genai import _api_client
from google.genai import version as genai_version

SCRIPT = json.loads(sys.argv[1])
replies = [json.dumps(reply) for reply in SCRIPT["replies"]]
sent = []


async def _send(self, http_request, stream=False, **kwargs):
    """The SDK's HTTP layer: record the request as it would go out, answer from the script."""
    sent.append(
        {
            "url": http_request.url,
            "timeout": http_request.timeout,
            "body": json.loads(json.dumps(http_request.data)),
        }
    )
    return _api_client.HttpResponse(headers={}, response_stream=[replies.pop(0)])


_api_client.BaseApiClient._async_request_once = _send

from services.ai_trend_analysis import autonomous_orchestrator as orchestrator_module
from services.ai_trend_analysis.autonomous_orchestrator import AutonomousOrchestrator


async def strategist_answers(orchestrator):
    """The Strategist alone, once per scripted answer: what it decided, and how many prices it wrote."""
    writes = []

    async def write(args):
        writes.append(args)
        return {"tx_hash": "0x" + "ab" * 32, "executed_at": "2026-12-11T00:00:00+00:00"}

    orchestrator_module._handle_write_price_to_chain = write
    signal = orchestrator_module.MarketSignal(**SCRIPT["signal"])
    assessment = orchestrator_module.MarketAssessment(**SCRIPT["assessment"])
    outcomes = []
    for _ in SCRIPT["replies"]:
        written = len(writes)
        try:
            decision = await orchestrator._run_strategist(signal, assessment, 99.99, 45.0, 20.0, "prod-1")
            outcome = {"action": decision.action, "price": decision.recommended_price}
        except orchestrator_module.AgentResponseError as error:
            outcome = {"stopped": error.agent}
        outcome["writes"] = len(writes) - written
        outcomes.append(outcome)
    return outcomes


async def main():
    outcome = {"sdk": genai_version.__version__, "error": None, "decision": None}
    try:
        orchestrator = AutonomousOrchestrator()
        if SCRIPT.get("strategist_only"):
            outcome["strategist"] = await strategist_answers(orchestrator)
        else:
            decision = await orchestrator.run_pipeline(
                product_id="prod-1", current_price=99.99, product_category="electronics", cost_basis=45.0,
                margin_floor_pct=20.0,
            )
            outcome["decision"] = json.loads(decision.model_dump_json())
    except Exception as exc:
        outcome["error"] = type(exc).__name__ + ": " + " ".join(str(exc).split())[:300]
    outcome["sent"] = sent
    outcome["unanswered"] = len(replies)
    print("WIRE " + json.dumps(outcome))


asyncio.run(main())
'''

SIGNAL = {
    "competitor_name": "X",
    "competitor_price": 80.0,
    "price_change_pct": -15.0,
    "signal_type": "price_drop",
    "product_category": "electronics",
    "source": "api",
    "confidence": 0.9,
}
ASSESSMENT = {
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


def _search(search_id: str, query: str) -> list[dict]:
    """A search Google ran for the model, as the API reports it when a request has the flag for it."""
    call = {"id": search_id, "toolType": "GOOGLE_SEARCH_WEB", "args": {"queries": [query]}}
    result = {
        "id": search_id,
        "toolType": "GOOGLE_SEARCH_WEB",
        "response": {"search_suggestions": f"<div>{query}</div>"},
    }
    return [
        {"toolCall": call, "thoughtSignature": "c2lnbmF0dXJlLXNlYXJjaA=="},
        {"toolResponse": result, "thoughtSignature": "c2lnbmF0dXJlLXJlc3VsdA=="},
    ]


# The model's turns that call functions, with Gemini 3 thought signatures (base64) on the first call part.
# The Scout takes two tool rounds, and Google searches for it in each turn.
SCOUT_CALL_TURN = {
    "role": "model",
    "parts": [
        *_search("search-1", "electronics competitor price drop"),
        {
            "functionCall": {
                "id": "scout-call-1",
                "name": "fetch_competitor_price",
                "args": {"product_category": "electronics"},
            },
            "thoughtSignature": "c2lnbmF0dXJlLXNjb3V0",
        },
    ],
}
SCOUT_SECOND_CALL_TURN = {
    "role": "model",
    "parts": [
        *_search("search-2", "electronics price history"),
        {
            "functionCall": {
                "id": "scout-call-2",
                "name": "detect_price_change",
                "args": {"current_price": 80.0, "last_known_price": 94.0, "product_id": "prod-1"},
            },
            "thoughtSignature": "c2lnbmF0dXJlLXNjb3V0LTI=",
        },
    ],
}
ANALYST_CALL_TURN = {
    "role": "model",
    "parts": [
        {
            "functionCall": {"id": "call-1", "name": "analyze_sentiment", "args": {"product_category": "electronics"}},
            "thoughtSignature": "c2lnbmF0dXJlLWFuYWx5c3Q=",
        },
        # Not one of the Analyst's functions: answered with an error, and no handler runs.
        {"functionCall": {"id": "call-2", "name": "write_price_to_chain", "args": {"new_price": 1.0}}},
    ],
}
# The Strategist explains, then calls calculate_optimal_price: text next to a call does not end its loop.
STRATEGIST_CALL_TURN = {
    "role": "model",
    "parts": [
        {"text": "First, the optimal price within the constraints."},
        {
            "functionCall": {
                "id": "call-3",
                "name": "calculate_optimal_price",
                "args": {
                    "current_price": 99.99,
                    "assessment": {"recommended_direction": "decrease", "max_safe_change_pct": 15.0},
                    "signal": {"competitor_price": 80.0, "confidence": 0.9},
                },
            },
            "thoughtSignature": "c2lnbmF0dXJlLXN0cmF0ZWdpc3Q=",
        },
    ],
}
REASONING = "Match the competitor within the safe range: $87.99."


def _answer(content: dict) -> dict:
    return {"candidates": [{"content": content, "finishReason": "STOP"}]}


def _text(text: str) -> dict:
    return _answer({"role": "model", "parts": [{"text": text}]})


def _write_turn(new_price: float, confidence: float, text: str = REASONING) -> dict:
    """The Strategist's answer: its reasoning, and a write_price_to_chain call (thought signature on the call)."""
    call = {
        "name": "write_price_to_chain",
        "args": {"product_id": "prod-1", "new_price": new_price, "confidence": confidence},
    }
    return _answer(
        {"role": "model", "parts": [{"text": text}, {"functionCall": call, "thoughtSignature": "c2lnbmF0dXJlLXdyaXRl"}]}
    )


REPLIES = [
    _answer(SCOUT_CALL_TURN),
    _answer(SCOUT_SECOND_CALL_TURN),
    _answer({"role": "model", "parts": [*_search("search-3", "electronics news"), {"text": json.dumps(SIGNAL)}]}),
    _answer(ANALYST_CALL_TURN),
    _text(json.dumps(ASSESSMENT)),
    _answer(STRATEGIST_CALL_TURN),
    _write_turn(87.99, 0.9),
]


def _environment() -> dict[str, str]:
    """Fake settings only; a Gemini key that is not a key. Nothing is inherited but the basics."""
    inherited = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT")
    env = {name: os.environ[name] for name in inherited if name in os.environ}
    env.update(
        {
            "ENVIRONMENT": "test",
            "CORS_ORIGINS": "http://localhost:3000",
            "DATABASE_URL": f"postgresql://wire:wire@{CLOSED_PORT}/wire",
            "JWT_SECRET_KEY": "autonomous-sdk-wire-jwt-secret-key-32-chars",
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "REDIS_URL": f"redis://{CLOSED_PORT}/15",
            "CELERY_BROKER_URL": f"redis://{CLOSED_PORT}/15",
            "GEMINI_API_KEY": "test-fake-gemini-key",
            "PYDANTIC_DISABLE_PLUGINS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _run_child(script: dict) -> dict:
    """Run CHILD in an interpreter of its own against the scripted answers; return what it reported."""
    result = subprocess.run(
        [sys.executable, "-c", CHILD, json.dumps(script)],
        cwd=BACKEND_DIR,
        env=_environment(),
        capture_output=True,
        text=True,
        timeout=280,
        check=False,
    )
    reported = [line.removeprefix("WIRE ") for line in result.stdout.splitlines() if line.startswith("WIRE ")]
    transcript = (
        f"exit code {result.returncode}\n--- stdout\n{result.stdout[-3000:]}\n--- stderr\n{result.stderr[-3000:]}"
    )
    assert len(reported) == 1, transcript
    outcome = json.loads(reported[0])
    print(f"google-genai {outcome['sdk']}: {len(outcome['sent'])} requests, error={outcome['error']}")
    return outcome


@pytest.fixture(scope="module")
def wire() -> dict:
    """The pipeline, run once against REPLIES."""
    return _run_child({"replies": REPLIES})


# Strategist answers as the API sends them, parsed by the real SDK: answers with nothing to act on
# (a part with an empty or blank text or a thought signature alone, an answer that was blocked or
# cut off) stop the run. Reasoning in text that ended normally used to reach the BUG-143 fallback,
# which wrote a price; without a write_price_to_chain call nothing is written, and the decision is
# escalated. A write call is made only when it passes every check (confidence, allowed range).
STOPPED = {"stopped": "strategist", "writes": 0}
ESCALATED = {"action": "escalate", "price": 99.99, "writes": 0}
STRATEGIST_ANSWERS = {
    "an-empty-text": (_text(""), STOPPED),
    "a-blank-text": (_text(" "), STOPPED),
    "a-newline": (_text("\n"), STOPPED),
    "a-newline-with-a-thought-signature": (
        _answer({"role": "model", "parts": [{"text": "\n", "thoughtSignature": "c2lnbmF0dXJl"}]}),
        STOPPED,
    ),
    "a-thought-signature-alone": (_answer({"role": "model", "parts": [{"thoughtSignature": "c2lnbmF0dXJl"}]}), STOPPED),
    "cut-off-before-any-text": (
        {"candidates": [{"content": {"role": "model", "parts": [{"text": ""}]}, "finishReason": "MAX_TOKENS"}]},
        STOPPED,
    ),
    "blocked": (
        {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"thoughtSignature": "c2lnbmF0dXJl"}]},
                    "finishReason": "SAFETY",
                }
            ]
        },
        STOPPED,
    ),
    "blocked-without-content": ({"candidates": [{"finishReason": "SAFETY"}]}, STOPPED),
    "prompt-blocked": ({"promptFeedback": {"blockReason": "SAFETY"}}, STOPPED),
    "cut-off-mid-reasoning": (
        {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": "Lower the"}]}, "finishReason": "MAX_TOKENS"}
            ]
        },
        STOPPED,
    ),
    # The control: an answer, so the run goes on, but no write call, so nothing is written (BUG-143).
    "reasoning-that-ended-normally": (_text("Lower the price to stay competitive."), ESCALATED),
    "a-declined-execution": (_text("Confidence 0.6 is below 0.7: I will not execute. Escalate."), ESCALATED),
    # 99.99 lowered by the 15% max safe change is 84.9915: the allowed range starts at 85.00.
    "a-write-within-the-allowed-range": (_write_turn(87.99, 0.9), {"action": "execute", "price": 87.99, "writes": 1}),
    "a-write-a-cent-outside-the-allowed-range": (_write_turn(84.99, 0.9), ESCALATED),
    "a-write-with-a-confidence-of-0.7": (_write_turn(87.99, 0.7), ESCALATED),
}


@pytest.fixture(scope="module")
def strategist_wire() -> dict:
    """The Strategist alone, once per answer in STRATEGIST_ANSWERS, in that order."""
    replies = [reply for reply, _expected in STRATEGIST_ANSWERS.values()]
    return _run_child({"strategist_only": True, "signal": SIGNAL, "assessment": ASSESSMENT, "replies": replies})


def _requests_of(wire: dict, agent: str) -> list[dict]:
    """The requests whose system instruction is the given agent's, in the order they were sent."""
    marker = f"You are the {agent} Agent"
    return [request for request in wire["sent"] if marker in json.dumps(request["body"].get("systemInstruction", {}))]


def _thinking_level(request: dict) -> str:
    thinking = request["body"]["generationConfig"]["thinkingConfig"]
    return thinking.get("thinkingLevel", thinking.get("thinking_level"))


def _as_answered(turn: dict) -> dict:
    """`turn` as the API wrote it: the SDK sends toolType back as tool_type, and the API takes either name."""
    return json.loads(json.dumps(turn).replace('"tool_type"', '"toolType"'))


def test_the_pipeline_runs_to_a_decision_on_the_real_sdk(wire):
    assert wire["error"] is None
    assert wire["unanswered"] == 0, "every scripted answer was asked for"
    assert [len(_requests_of(wire, agent)) for agent in ("Scout", "Analyst", "Strategist")] == [3, 2, 2]


def test_the_decision_is_a_simulated_write_on_simulated_data_and_says_so(wire):
    decision = wire["decision"]

    assert (decision["action"], decision["recommended_price"], decision["confidence_score"]) == ("execute", 87.99, 0.9)
    assert decision["tx_hash"].startswith("0x")
    assert decision["simulated_inputs"] is True
    assert decision["reasoning"] == (
        f"Based on simulated demo data. Simulated on-chain write of $87.99: no store price was changed. {REASONING}"
    )


def _objects_without_properties(schema, path: str) -> list[str]:
    """The paths of OBJECT schemas without properties in `schema`, at any depth."""
    if not isinstance(schema, dict):
        return []
    found = [path] if str(schema.get("type", "")).upper() == "OBJECT" and not schema.get("properties") else []
    for name, sub_schema in (schema.get("properties") or {}).items():
        found += _objects_without_properties(sub_schema, f"{path}.{name}")
    found += _objects_without_properties(schema.get("items"), f"{path}[]")
    for index, sub_schema in enumerate(schema.get("anyOf") or []):
        found += _objects_without_properties(sub_schema, f"{path}.anyOf[{index}]")
    return found


def test_no_function_parameter_is_an_object_without_properties(wire):
    """assess_risk's signal, calculate_optimal_price's assessment and signal, and price_history's items had none."""
    declarations = [
        declaration
        for request in wire["sent"]
        for tool in request["body"].get("tools", [])
        for declaration in tool.get("functionDeclarations", [])
    ]
    assert {declaration["name"] for declaration in declarations} == {
        "fetch_competitor_price",
        "detect_price_change",
        "analyze_sentiment",
        "calculate_elasticity",
        "assess_risk",
        "calculate_optimal_price",
        "write_price_to_chain",
    }

    missing = sorted(
        {
            f"{declaration['name']}: {path}"
            for declaration in declarations
            for key in ("parameters", "parametersJsonSchema")
            for path in _objects_without_properties(declaration.get(key), key)
        }
    )
    assert missing == []


def test_every_request_goes_to_gemini_3_6_flash(wire):
    assert wire["sent"]
    for request in wire["sent"]:
        assert request["url"].endswith(MODEL_PATH)


def test_no_request_carries_additional_properties(wire):
    assert wire["sent"]
    for request in wire["sent"]:
        assert "additionalProperties" not in json.dumps(request["body"])
        assert "additional_properties" not in json.dumps(request["body"])


def test_thinking_levels_and_no_removed_sampling_parameters(wire):
    levels = [_thinking_level(_requests_of(wire, agent)[0]) for agent in ("Scout", "Analyst", "Strategist")]

    assert levels == ["MINIMAL", "MEDIUM", "HIGH"]
    for request in wire["sent"]:
        assert not REMOVED_PARAMETERS & set(request["body"]["generationConfig"])


def test_response_formats_and_declared_tools(wire):
    scout, analyst, strategist = (_requests_of(wire, agent)[0]["body"] for agent in ("Scout", "Analyst", "Strategist"))

    def functions(body):
        return sorted(
            declaration["name"] for tool in body["tools"] for declaration in tool.get("functionDeclarations", [])
        )

    assert functions(scout) == ["detect_price_change", "fetch_competitor_price"]
    assert any("googleSearch" in tool for tool in scout["tools"])
    assert functions(analyst) == ["analyze_sentiment", "assess_risk", "calculate_elasticity"]
    assert functions(strategist) == ["calculate_optimal_price", "write_price_to_chain"]
    for body in (scout, analyst):
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        assert "raw_data" not in json.dumps(body["generationConfig"]["responseSchema"])
    assert "responseSchema" not in strategist["generationConfig"]


def test_only_the_scout_asks_for_googles_own_tool_calls(wire):
    """
    The Scout has a built-in tool (the search) next to functions of ours. The Gemini API answers
    400 INVALID_ARGUMENT to that without the flag, in every request of a run, and refuses the
    function calling mode AUTO next to it, so none is sent.
    """
    tool_configs = {
        agent: [request["body"].get("toolConfig") for request in _requests_of(wire, agent)]
        for agent in ("Scout", "Analyst", "Strategist")
    }

    assert tool_configs == {
        "Scout": [{"includeServerSideToolInvocations": True}] * 3,
        "Analyst": [None, None],
        "Strategist": [None, None],
    }


def test_per_request_timeouts_in_seconds(wire):
    timeouts = {
        agent: {r["timeout"] for r in _requests_of(wire, agent)} for agent in ("Scout", "Analyst", "Strategist")
    }

    assert timeouts == {"Scout": {120.0}, "Analyst": {120.0}, "Strategist": {180.0}}


@pytest.mark.parametrize(
    ("agent", "call_turn", "expected_responses"),
    [
        pytest.param(
            "Scout",
            SCOUT_CALL_TURN,
            [("fetch_competitor_price", "scout-call-1", "competitor_name")],
            id="scout",
        ),
        pytest.param(
            "Analyst",
            ANALYST_CALL_TURN,
            [("analyze_sentiment", "call-1", "sentiment_score"), ("write_price_to_chain", "call-2", "error")],
            id="analyst",
        ),
        pytest.param(
            "Strategist",
            STRATEGIST_CALL_TURN,
            [("calculate_optimal_price", "call-3", "optimal_price")],
            id="strategist",
        ),
    ],
)
def test_tool_round_sends_back_the_model_turn_and_the_function_responses(wire, agent, call_turn, expected_responses):
    first, second = _requests_of(wire, agent)[:2]
    contents = second["body"]["contents"]

    assert [turn["role"] for turn in first["body"]["contents"]] == ["user"]
    assert [turn["role"] for turn in contents] == ["user", "model", "user"]
    assert contents[0] == first["body"]["contents"][0]  # the same prompt
    assert _as_answered(contents[1]) == call_turn  # as answered: thought signatures and Google's search included
    responses = [part["functionResponse"] for part in contents[2]["parts"]]
    assert [(r["name"], r.get("id")) for r in responses] == [(name, call_id) for name, call_id, _ in expected_responses]
    for response, (_name, _call_id, key) in zip(responses, expected_responses, strict=True):
        assert key in response["response"]
    # The rest of the request is the first one's.
    assert {k: v for k, v in second["body"].items() if k != "contents"} == {
        k: v for k, v in first["body"].items() if k != "contents"
    }


def test_a_second_tool_round_sends_back_both_model_turns(wire):
    """Google wants every earlier turn back whole: its own searches, the call ids, the thought signatures."""
    first, _second, third = _requests_of(wire, "Scout")
    contents = third["body"]["contents"]

    assert [turn["role"] for turn in contents] == ["user", "model", "user", "model", "user"]
    assert [_as_answered(contents[1]), _as_answered(contents[3])] == [SCOUT_CALL_TURN, SCOUT_SECOND_CALL_TURN]
    answered = [part["functionResponse"] for turn in (contents[2], contents[4]) for part in turn["parts"]]
    assert [(response["name"], response["id"]) for response in answered] == [
        ("fetch_competitor_price", "scout-call-1"),
        ("detect_price_change", "scout-call-2"),
    ]
    assert third["body"]["tools"] == first["body"]["tools"]


def test_the_strategists_function_answers_within_the_allowed_range(wire):
    """
    calculate_optimal_price answered 12% off whatever the allowed range and the minimum price, with
    a fixed confidence of 0.87. It answers with the run's own numbers (99.99, a 15% decrease at most,
    a minimum price of 54.00), within the range the prompt states, and gives no confidence.
    """
    (part,) = _requests_of(wire, "Strategist")[1]["body"]["contents"][2]["parts"]
    response = part["functionResponse"]["response"]

    assert (response["optimal_price"], response["allowed_range"], response["minimum_price"]) == (
        87.99,
        {"min": 85.0, "max": 99.99},
        54.0,
    )
    assert "confidence" not in response
    assert response["simulated"] is True


def test_the_undeclared_function_ran_no_handler(wire):
    """write_price_to_chain is the Strategist's: asked for by the Analyst, it gets an error and executes nothing."""
    analyst_round = _requests_of(wire, "Analyst")[1]["body"]["contents"][2]["parts"]
    refused = [
        part["functionResponse"] for part in analyst_round if part["functionResponse"]["name"] == "write_price_to_chain"
    ]

    assert len(refused) == 1
    assert set(refused[0]["response"]) == {"error"}
    assert "tx_hash" not in json.dumps(refused[0])


@pytest.mark.parametrize("case", list(STRATEGIST_ANSWERS))
def test_strategist_answers_with_nothing_to_act_on_stop_the_run_on_the_real_sdk(strategist_wire, case):
    """
    The answers are parsed by the SDK itself: its FinishReason (a str enum), its .text for a
    part with an empty text (""), a blank one (" ", "\\n": text, but no answer) or a thought
    signature alone (None), and its function calls (a write is made only when its checks pass).
    """
    assert strategist_wire["error"] is None
    assert strategist_wire["unanswered"] == 0
    outcomes = dict(zip(STRATEGIST_ANSWERS, strategist_wire["strategist"], strict=True))

    assert outcomes[case] == STRATEGIST_ANSWERS[case][1]

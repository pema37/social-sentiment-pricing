"""
BUG-499: the Visual Pricing analysis routes sent the text of the exception that stopped an
analysis to the caller, and logged it.

  * POST /api/v1/visual-pricing/analyze (SSE) ended its stream with {"error": str(e)};
  * POST /api/v1/visual-pricing/analyze-sync answered AnalyzeResponse(success=False, error=str(e));
  * WS /api/v1/visual-pricing/ws/analyze sent {"error": str(e)};
  * each logged f"...: {e}".

Whatever visual_analyzer raises (an SDK's or a library's error can quote addresses, keys, or
the prompt with the merchant's product), the caller now gets one fixed text,
ANALYSIS_FAILED, and the log gets the exception's type. The frontend pages that call the SSE
route (app/(dashboard)/pricing/visual/page.tsx, app/demo/visual-pricing/page.tsx) throw
`data.error` and show its message: they show the fixed text.

The real route module, mounted where main.py mounts it and driven by Starlette's TestClient;
visual_analyzer.analyze is a stand-in that yields what it is given and then raises; the
caller is signed in (get_current_user / authenticate_websocket replaced) and has AI budget
left (core.rate_limit's two functions replaced: test_ai_spend_routes.py tests them).
Nothing leaves the process.
"""

import importlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

PNG = b"\x89PNG\r\n\x1a\n"
SCREENSHOT = {"screenshot": ("shot.png", PNG, "image/png")}
FORM = {"product_name": "Serum", "product_price": "40"}
SOCKET_REQUEST = {
    "image_base64": "iVBORw0KGgo=",  # PNG, in base64
    "image_type": "png",
    "product_name": "Serum",
    "product_price": 40,
    "product_features": ["vegan"],
}

ANALYZE = "/api/v1/visual-pricing/analyze"
ANALYZE_SYNC = "/api/v1/visual-pricing/analyze-sync"
ANALYZE_SOCKET = "/api/v1/visual-pricing/ws/analyze"

ANALYSIS_FAILED = "Analysis failed. Please try again."

# What a failing analysis raises: nothing of it may reach the caller or the log.
SECRET = "connect to 10.0.0.5:5432 failed with key sk-live-0000 while sending SECRET-PROMPT-TEXT"
LEAKS = ("10.0.0.5", "sk-live", "SECRET-PROMPT-TEXT")

ERRORS = [
    pytest.param(RuntimeError(SECRET), id="RuntimeError"),
    pytest.param(ValueError(SECRET), id="ValueError"),
    pytest.param(ConnectionError(SECRET), id="ConnectionError"),
]


@pytest.fixture(scope="module")
def visual_pricing(real_application_modules):
    """The route module, imported the way main.py imports it."""
    return importlib.import_module("api.v1.routes.visual_pricing")


@pytest.fixture
def log(visual_pricing, monkeypatch):
    recorder = MagicMock(name="visual_pricing.logger")
    monkeypatch.setattr(visual_pricing, "logger", recorder)
    return recorder


@pytest.fixture
def client(visual_pricing, monkeypatch):
    user = SimpleNamespace(id=uuid4(), email="merchant@example.test", is_active=True)

    async def signed_in(_websocket, _token):
        return str(user.id)

    monkeypatch.setattr(visual_pricing, "authenticate_websocket", signed_in)
    monkeypatch.setattr(visual_pricing, "charge_ai_pipeline", lambda _user_id: None)
    monkeypatch.setattr(visual_pricing, "ai_pipeline_allowed", lambda _user_id: True)
    app = FastAPI()
    app.include_router(visual_pricing.router, prefix="/api/v1")
    app.dependency_overrides[importlib.import_module("core.deps").get_current_user] = lambda: user
    with TestClient(app, base_url="https://api.actualprice.test") as test_client:
        yield test_client


def scanning(visual_pricing):
    return visual_pricing.AgentMessage(agent=visual_pricing.AgentRole.SCOUT, thought_type=None, content="Scanning")


def finding(visual_pricing, agent: str, **metadata):
    """The last message of an agent."""
    return visual_pricing.AgentMessage(
        agent=visual_pricing.AgentRole(agent), thought_type=None, content="", is_final=True, metadata=metadata
    )


def analysis(visual_pricing, monkeypatch, *messages, error=None) -> list[dict]:
    """visual_analyzer.analyze, replaced: yields `messages`, then raises `error`. Returns its calls."""
    calls: list[dict] = []

    def analyze(**kwargs):
        calls.append(kwargs)

        async def run():
            for message in messages:
                yield message
            if error is not None:
                raise error

        return run()

    monkeypatch.setattr(visual_pricing.visual_analyzer, "analyze", analyze)
    return calls


def events(response) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in response.text.splitlines() if line.startswith("data: ")]


def assert_logged_by_type(log, message: str):
    log.error.assert_called_once_with(message)
    assert not any(leak in str(log.mock_calls) for leak in LEAKS)


class TestTheStream:
    def test_a_finished_analysis_ends_with_done(self, visual_pricing, client, log, monkeypatch):
        """The positive control."""
        analysis(visual_pricing, monkeypatch, scanning(visual_pricing))

        response = client.post(ANALYZE, data=FORM, files=SCREENSHOT)

        assert response.status_code == 200
        assert [event.get("content", event) for event in events(response)] == ["Scanning", {"done": True}]
        log.error.assert_not_called()

    @pytest.mark.parametrize("error", ERRORS)
    def test_a_failed_analysis_ends_with_the_fixed_text(self, visual_pricing, client, log, monkeypatch, error):
        analysis(visual_pricing, monkeypatch, scanning(visual_pricing), error=error)

        response = client.post(ANALYZE, data=FORM, files=SCREENSHOT)

        assert response.status_code == 200
        assert events(response)[-1] == {"error": ANALYSIS_FAILED}
        assert events(response)[0]["content"] == "Scanning"  # what came before the failure still went out
        assert not any(leak in response.text for leak in LEAKS)
        assert_logged_by_type(log, f"SSE stream error: {type(error).__name__}")


class TestTheAnswer:
    def test_a_finished_analysis_is_a_success(self, visual_pricing, client, log, monkeypatch):
        recommendation = {"recommended_price": 38.0}
        analysis(
            visual_pricing,
            monkeypatch,
            scanning(visual_pricing),
            finding(
                visual_pricing, "analyst", failure="The comparison failed.", analysis={"market_position": "premium"}
            ),
            finding(visual_pricing, "strategist", recommendation=recommendation),
        )

        response = client.post(ANALYZE_SYNC, data=FORM, files=SCREENSHOT)

        assert (response.status_code, response.json()["success"], response.json()["error"]) == (200, True, None)
        assert response.json()["recommendation"] == recommendation
        log.error.assert_not_called()

    def test_without_a_recommendation_it_answers_why_and_what_was_found(self, visual_pricing, client, monkeypatch):
        """BUG-623: it answered success=True, with nothing that said why there was none."""
        competitor = {"product_name": "Rival", "price": "$24.99"}
        analysis(
            visual_pricing,
            monkeypatch,
            finding(visual_pricing, "scout", extracted_data=competitor),
            finding(visual_pricing, "analyst", analysis={"market_position": "premium"}),
            finding(visual_pricing, "strategist", failure="No price recommendation."),
        )

        assert client.post(ANALYZE_SYNC, data=FORM, files=SCREENSHOT).json() == {
            "success": False,
            "competitor_data": competitor,
            "analysis": {"market_position": "premium"},
            "recommendation": None,
            "error": "No price recommendation.",
        }

    def test_an_analysis_that_ends_with_nothing_is_a_failed_one(self, visual_pricing, client, monkeypatch):
        analysis(visual_pricing, monkeypatch, scanning(visual_pricing))

        response = client.post(ANALYZE_SYNC, data=FORM, files=SCREENSHOT)

        assert (response.json()["success"], response.json()["error"]) == (False, ANALYSIS_FAILED)

    @pytest.mark.parametrize("error", ERRORS)
    def test_a_failed_analysis_answers_the_fixed_text(self, visual_pricing, client, log, monkeypatch, error):
        analysis(visual_pricing, monkeypatch, scanning(visual_pricing), error=error)

        response = client.post(ANALYZE_SYNC, data=FORM, files=SCREENSHOT)

        assert response.status_code == 200
        assert response.json() == {
            "success": False,
            "competitor_data": None,
            "analysis": None,
            "recommendation": None,
            "error": ANALYSIS_FAILED,
        }
        assert not any(leak in response.text for leak in LEAKS)
        assert_logged_by_type(log, f"Analysis failed: {type(error).__name__}")


class TestTheSocket:
    def test_a_finished_analysis_ends_with_done(self, visual_pricing, client, log, monkeypatch):
        analysis(visual_pricing, monkeypatch, scanning(visual_pricing))

        with client.websocket_connect(ANALYZE_SOCKET) as connection:
            connection.send_json(SOCKET_REQUEST)
            first, last = connection.receive_json(), connection.receive_json()

        assert (first["content"], last) == ("Scanning", {"done": True})
        log.error.assert_not_called()

    @pytest.mark.parametrize("error", ERRORS)
    def test_a_failed_analysis_sends_the_fixed_text(self, visual_pricing, client, log, monkeypatch, error):
        analysis(visual_pricing, monkeypatch, scanning(visual_pricing), error=error)

        with client.websocket_connect(ANALYZE_SOCKET) as connection:
            connection.send_json(SOCKET_REQUEST)
            first, last = connection.receive_json(), connection.receive_json()

        assert first["content"] == "Scanning"
        assert last == {"error": ANALYSIS_FAILED}
        assert_logged_by_type(log, f"WebSocket error: {type(error).__name__}")

    def test_a_request_the_route_cannot_read_gets_the_fixed_text_too(self, visual_pricing, client, log, monkeypatch):
        """float("40 dollars") raised a ValueError whose text quoted the request back."""
        calls = analysis(visual_pricing, monkeypatch, scanning(visual_pricing))

        with client.websocket_connect(ANALYZE_SOCKET) as connection:
            connection.send_json({**SOCKET_REQUEST, "product_price": "40 dollars SECRET-PROMPT-TEXT"})
            answer = connection.receive_json()

        assert answer == {"error": ANALYSIS_FAILED}
        assert calls == []
        assert_logged_by_type(log, "WebSocket error: ValueError")


class TestAPriceNoProductCanHave:
    """
    BUG-623: "inf" is greater than 0 and "nan" is not less, so both went on to four paid requests.
    The bounds are the market analysis's (2026-12-23).
    """

    @pytest.mark.parametrize("price", ["inf", "nan", "-inf", "0", "-5", "0.001", "100000000"])
    @pytest.mark.parametrize("route", [ANALYZE, ANALYZE_SYNC])
    def test_the_form_refuses_it(self, visual_pricing, client, monkeypatch, route, price):
        calls = analysis(visual_pricing, monkeypatch, scanning(visual_pricing))

        response = client.post(route, data={**FORM, "product_price": price}, files=SCREENSHOT)

        assert response.status_code == 422
        assert calls == []

    @pytest.mark.parametrize("price", ["inf", "nan", 0, -5, 0.001, 100_000_000])
    def test_the_socket_refuses_it(self, visual_pricing, client, monkeypatch, price):
        calls = analysis(visual_pricing, monkeypatch, scanning(visual_pricing))

        with client.websocket_connect(ANALYZE_SOCKET) as connection:
            connection.send_json({**SOCKET_REQUEST, "product_price": price})
            answer = connection.receive_json()

        assert answer == {"error": "product_price must be a number from 0.01 to 99,999,999.99"}
        assert calls == []

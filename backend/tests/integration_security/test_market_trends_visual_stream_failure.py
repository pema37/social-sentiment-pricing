"""
A failed Gemini stream in the Market Trends Visual analysis (2026-12-16, review findings A2/F8).

AIGeneratorService.stream_content and stream_image_analysis used to end a failed stream
silently: each agent then announced "Observation complete" / "Forecast complete" with default
values, the SSE stream ended with {"done": true}, and a chart that could not be read gave an
empty "success". They now raise GeminiStreamError (fixed text, no cause). This file checks
what the one production caller, api/v1/routes/market_trends_visual, does with it:

- an agent stops with the error instead of reporting complete;
- the SSE route ends with the router's fixed ANALYSIS_FAILED event, never with the SDK's text;
- the non-streaming route answers 503 when Gemini gave no answer (BUG-1032), else 500 with
  ANALYSIS_FAILED;
- the chart-only route does the same with the router's IMAGE_ANALYSIS_FAILED (until 2026-12-21 it
  answered 200 with "Image analysis failed: " + the error's text, until 2026-12-23 200 with a fixed
  text: BUG-944, until 2026-12-29 500 also when Gemini gave no answer: BUG-1110).

Application modules are imported inside the tests (see conftest.real_application_modules).
"""

import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

SECRET = "SECRET-PROMPT-TEXT"


class _ProviderError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


async def _one_chunk_then_break(status_code=500):
    yield SimpleNamespace(text="partial")
    raise _ProviderError(f"broke while reading: {SECRET}", status_code=status_code)


@pytest.fixture
def generator(monkeypatch):
    """The ai_generator singleton with a google-genai client whose streams send one chunk, then break."""
    module = importlib.import_module("services.ai_generator")
    client = MagicMock(name="genai.Client")
    client.aio.models.generate_content_stream = AsyncMock(side_effect=lambda **kwargs: _one_chunk_then_break())
    client.models.generate_content_stream.side_effect = AssertionError("the sync stream was used")
    monkeypatch.setattr(module.ai_generator, "gemini_client", client)
    monkeypatch.setattr(module.ai_generator, "_using_new_api", True)
    return module


@pytest.fixture
def router_module(monkeypatch, generator):
    module = importlib.import_module("api.v1.routes.market_trends_visual.router")
    monkeypatch.setattr(module, "charge_ai_pipeline", lambda user_id: None)
    monkeypatch.setattr(module, "charge_ai_call", lambda user_id: None)
    return module


def _analyzer():
    return importlib.import_module("api.v1.routes.market_trends_visual.service").MarketTrendsAnalyzer()


async def test_an_agent_stops_with_the_error_instead_of_reporting_complete(generator):
    messages = []
    with pytest.raises(generator.GeminiStreamError):
        async for message in _analyzer().run_observer_agent("Widget", "Toys", {}):
            messages.append(message)

    # The activation line, then the chunk that arrived; no final "Observation complete".
    assert [m.content for m in messages][1:] == ["partial"]
    assert not any(m.is_final for m in messages)


@pytest.mark.parametrize(
    ("provider_status", "status", "text"),
    [
        (500, 503, "AI service is temporarily unavailable. Please try again later."),
        (429, 503, "AI service is temporarily unavailable. Please try again later."),
        (400, 500, "Failed to analyze the chart image."),
    ],
)
async def test_the_chart_only_route_says_whether_a_model_answered(
    router_module, generator, monkeypatch, provider_status, status, text
):
    async def upload(image):
        return b"img", "png"

    monkeypatch.setattr(router_module, "read_image_upload", upload)
    generator.ai_generator.gemini_client.aio.models.generate_content_stream.side_effect = lambda **_: (
        _one_chunk_then_break(provider_status)
    )

    with pytest.raises(HTTPException) as excinfo:
        await router_module.analyze_image_only("Widget", "Toys", image=None, current_user=SimpleNamespace(id=1))

    assert (excinfo.value.status_code, excinfo.value.detail) == (status, text)
    assert SECRET not in str(excinfo.value.__cause__)


async def test_the_chart_only_route_answers_503_without_gemini(router_module, generator, monkeypatch):
    async def upload(image):
        return b"img", "png"

    monkeypatch.setattr(router_module, "read_image_upload", upload)
    monkeypatch.setattr(generator.ai_generator, "gemini_client", None)

    with pytest.raises(HTTPException) as excinfo:
        await router_module.analyze_image_only("Widget", "Toys", image=None, current_user=SimpleNamespace(id=1))

    assert excinfo.value.status_code == 503


async def test_the_sse_stream_ends_with_the_routers_fixed_error(router_module):
    data = router_module.MarketDataInput(product="Widget", category="Toys")

    response = await router_module.analyze_trends_stream(data, current_user=SimpleNamespace(id=1))
    events = [event async for event in response.body_iterator]

    payloads = [json.loads(event.removeprefix("data: ").strip()) for event in events]
    assert payloads[-1] == {"error": router_module.ANALYSIS_FAILED}
    assert {"done": True} not in payloads
    assert not any(SECRET in event for event in events)


@pytest.mark.parametrize(
    ("provider_status", "status", "text"),
    [
        (500, 503, "AI service is temporarily unavailable. Please try again later."),
        (429, 503, "AI service is temporarily unavailable. Please try again later."),
        (400, 500, "Failed to analyze market trends."),
    ],
)
async def test_the_non_streaming_route_tells_no_answer_from_a_fault(
    router_module, generator, provider_status, status, text
):
    generator.ai_generator.gemini_client.aio.models.generate_content_stream.side_effect = lambda **kwargs: (
        _one_chunk_then_break(provider_status)
    )
    data = router_module.MarketDataInput(product="Widget", category="Toys")

    with pytest.raises(HTTPException) as excinfo:
        await router_module.analyze_trends(data, current_user=SimpleNamespace(id=1))

    assert (excinfo.value.status_code, excinfo.value.detail) == (status, text)


async def test_without_a_gemini_client_no_analysis_is_reported_complete(router_module, generator, monkeypatch):
    """The agents reported their default values, and the route answered 200 "Analysis complete"."""
    monkeypatch.setattr(generator.ai_generator, "gemini_client", None)
    data = router_module.MarketDataInput(product="Widget", category="Toys")

    with pytest.raises(HTTPException) as excinfo:
        await router_module.analyze_trends(data, current_user=SimpleNamespace(id=1))
    response = await router_module.analyze_trends_stream(data, current_user=SimpleNamespace(id=1))
    events = [event async for event in response.body_iterator]

    assert (excinfo.value.status_code, excinfo.value.detail) == (503, generator.AI_UNAVAILABLE)
    assert [json.loads(event.removeprefix("data: ")) for event in events] == [{"error": router_module.ANALYSIS_FAILED}]

"""
The Market Trends Visual chart analysis says it failed in a fixed text (round 3b, step small-b,
2026-12-21).

MarketTrendsAnalyzer.analyze_image (api/v1/routes/market_trends_visual/service.py) returned
f"Image analysis failed: {e!s}" when the chart could not be read. That text is the "analysis" of
POST /trends-visual/analyze/image-only, and with a chart the full analysis writes it into the
Observer's prompt, so the error's own text reached the merchant (and the model). It raises
ChartNotReadError, whose text is the fixed IMAGE_ANALYSIS_FAILED, and logs the error's type only.

BUG-944 (2026-12-23): the fixed text was taken for an analysis, and the stream announced it as
"Visual analysis complete". It says that the chart could not be read, and goes on without it.

service.py is loaded from its file inside a stand-in package (its __init__ would import every
router); ai_generator is the real singleton with its two stream methods replaced.
"""

import importlib
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
import structlog

ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes"
PACKAGE = "r3b_small_b_trends_visual"

SECRET = "SECRET-provider-text: quota exceeded for project ssp-prod-4417 key AIzaSy-SECRET"


class ProviderError(Exception):
    """What an SDK raises (its text quotes the request or the account)."""


@pytest.fixture(scope="module")
def service(real_application_modules):
    """service.py, whose relative import of .schemas needs its package (loaded without its __init__)."""
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(ROUTES / "market_trends_visual")]
    sys.modules[PACKAGE] = package
    try:
        yield importlib.import_module(f"{PACKAGE}.service")
    finally:
        for name in [name for name in sys.modules if name == PACKAGE or name.startswith(PACKAGE + ".")]:
            del sys.modules[name]


@pytest.fixture
def model(service, monkeypatch):
    """The ai_generator the service calls: the chart stream fails with SECRET; the text stream records its prompts."""
    prompts: list[str] = []

    async def stream_image_analysis(image_bytes, image_type, prompt, model=None):
        yield "partial chart reading "
        raise ProviderError(SECRET)

    async def stream_content(prompt, model=None, **kwargs):
        prompts.append(prompt)
        yield "OBSERVATION: steady."

    monkeypatch.setattr(service.ai_generator, "stream_image_analysis", stream_image_analysis)
    monkeypatch.setattr(service.ai_generator, "stream_content", stream_content)
    monkeypatch.setattr(service.ai_generator, "supports_gemini_config", lambda: True)
    return SimpleNamespace(prompts=prompts)


async def test_a_chart_that_cannot_be_read_raises_a_fixed_text(service, model):
    with structlog.testing.capture_logs() as logged, pytest.raises(service.ChartNotReadError) as raised:
        await service.MarketTrendsAnalyzer().analyze_image(b"img", "png", "Widget", "Toys")

    assert str(raised.value) == service.IMAGE_ANALYSIS_FAILED == "Image analysis failed."
    assert raised.value.__cause__ is None and raised.value.__suppress_context__  # no traceback quotes the error
    assert "SECRET" not in repr(logged)
    assert [(entry["event"], entry["log_level"], entry.get("error_type")) for entry in logged] == [
        ("Image analysis failed", "error", "ProviderError")
    ]


def _chart_answers(service, monkeypatch, *texts):
    async def stream_image_analysis(image_bytes, image_type, prompt, model=None):
        for text in texts:
            yield text

    monkeypatch.setattr(service.ai_generator, "stream_image_analysis", stream_image_analysis)


@pytest.mark.parametrize("texts", [(), ("", "  \n")], ids=["nothing", "blank"])
async def test_a_model_that_answers_nothing_has_not_read_the_chart(service, model, monkeypatch, texts):
    _chart_answers(service, monkeypatch, *texts)

    with pytest.raises(service.ChartNotReadError):
        await service.MarketTrendsAnalyzer().analyze_image(b"img", "png", "Widget", "Toys")


async def _analyse_with_a_chart(service):
    analyzer = service.MarketTrendsAnalyzer()
    return [
        message
        async for message in analyzer.analyze_stream(
            "Widget", "Toys", {"price": 10}, image_bytes=b"img", image_type="png"
        )
    ]


async def test_the_stream_says_that_the_chart_was_not_read_and_goes_on(service, model):
    messages = await _analyse_with_a_chart(service)

    texts = [message.content for message in messages]
    assert texts[1] == "⚠️ The chart could not be read. The analysis goes on with the numbers alone."
    assert not any("Visual analysis complete" in text for text in texts)
    assert len(model.prompts) == 3  # the three agents ran
    assert not any("VISUAL CHART ANALYSIS" in prompt for prompt in model.prompts)
    assert not any("SECRET" in prompt for prompt in model.prompts)
    assert not any("SECRET" in message.content or "SECRET" in repr(message.metadata) for message in messages)


async def test_a_chart_that_is_read_reaches_the_observer(service, model, monkeypatch):
    _chart_answers(service, monkeypatch, "Uptrend since March", ", support at $80.")

    messages = await _analyse_with_a_chart(service)

    assert messages[1].content == "Visual analysis complete. Identified chart patterns and trends."
    assert "VISUAL CHART ANALYSIS:\nUptrend since March, support at $80." in model.prompts[0]


async def test_a_chart_that_is_read_is_returned_as_before(service, monkeypatch):
    _chart_answers(service, monkeypatch, "Uptrend since March", ", support at $80.")

    text = await service.MarketTrendsAnalyzer().analyze_image(b"img", "png", "Widget", "Toys")

    assert text == "Uptrend since March, support at $80."

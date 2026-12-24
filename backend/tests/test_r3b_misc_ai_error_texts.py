"""
Two analysis modules keep an AI provider's error text to themselves (round 3d, step misc,
2026-12-23).

An SDK's error can quote the request, the account or the key. When a model call raised:

  * services/ai_trend_analysis/market_trends_visual.py logged the text and returned it as the
    analysis of the chart. (Nothing imports this module in production today: the next change
    that does would have shown the text to the merchant and to the next agent's prompt.)
  * services/ai_trend_analysis/analyzer.py logged it in analyze, detect_risks and
    generate_insight, whose answers were fixed texts already.

They log the exception's type, and the chart's analysis is a fixed text. (Since BUG-659 detect_risks
ends such a call with an error of its own, not with an empty list, which read "No significant risks
detected".)
"""

from contextlib import suppress
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.ai_trend_analysis import analyzer as analyzer_module
from services.ai_trend_analysis import market_trends_visual as visual_module
from tests.test_ai_trend_analyzer import _make_analyzer, _make_product
from tests.test_r3_mail_a_alerting_logs import LogRecorder

SECRET = "SECRET provider text: quota exceeded for project ssp-prod-4417, key AIzaSy-SECRET"


class ProviderError(Exception):
    """What an SDK raises."""


@pytest.fixture
def logs(monkeypatch):
    """What the two modules log."""
    recorder = LogRecorder()
    for module in (analyzer_module, visual_module):
        monkeypatch.setattr(module, "logger", recorder)
    return recorder


def errors(logs: LogRecorder) -> list[tuple]:
    return [(event, fields) for level, event, _args, fields in logs.calls if level == "error"]


async def test_a_chart_that_cannot_be_read_answers_a_fixed_text(logs, monkeypatch):
    async def analyze_image_stream(*args, **kwargs):
        yield MagicMock(text="partial chart reading ")
        raise ProviderError(SECRET)

    monkeypatch.setattr(visual_module, "ai_clients", MagicMock(analyze_image_stream=analyze_image_stream))

    text = await visual_module.MarketTrendsAnalyzer().analyze_image(b"img", "png", "Widget", "Toys")

    assert text == "Image analysis failed."
    assert errors(logs) == [("Image analysis failed", {"error_type": "ProviderError"})]
    assert "SECRET" not in logs.text()


async def test_a_chart_that_is_read_is_returned_as_before(logs, monkeypatch):
    async def analyze_image_stream(*args, **kwargs):
        for text in ("Uptrend since March", None, ", support at $80."):
            yield MagicMock(text=text)

    monkeypatch.setattr(visual_module, "ai_clients", MagicMock(analyze_image_stream=analyze_image_stream))

    text = await visual_module.MarketTrendsAnalyzer().analyze_image(b"img", "png", "Widget", "Toys")

    assert text == "Uptrend since March, support at $80."
    assert errors(logs) == []


@pytest.mark.parametrize(
    ("analysis", "event"),
    [
        ("analyze", "AI call failed"),
        ("detect_risks", "AI call failed for risk detection"),
        ("generate_insight", "AI call failed for insight generation"),
    ],
)
async def test_an_analysis_whose_model_call_raises_logs_the_type_only(logs, monkeypatch, analysis, event):
    monkeypatch.setattr(analyzer_module, "ai_clients", MagicMock(call=AsyncMock(side_effect=ProviderError(SECRET))))
    analyzer = _make_analyzer()
    analyzer.collector.get_products.return_value = [_make_product()]
    asked = []

    with suppress(analyzer_module.AnalysisUnavailableError):
        await getattr(analyzer, analysis)(user_id="user-1", before_model_call=lambda: asked.append(analysis))

    assert asked == [analysis]  # the call is still counted against the user's AI budget
    assert errors(logs) == [(event, {"error_type": "ProviderError"})]
    assert "SECRET" not in logs.text()

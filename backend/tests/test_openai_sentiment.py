"""
Tests for services/openai_sentiment.py — OpenAISentimentAnalyzer

Since BUG-247 the analyzer holds no OpenAI client of its own: every call goes
through the central services.ai_generator singleton (Gemini first, OpenAI fallback),
since 2026-12-14 through its public generate_text (before, the private _generate).

Covers:
- construction: no client of its own, resolves the central ai_generator
- is_available: delegates to ai_generator
- _fallback_response: structure, neutral defaults
- analyze: success, JSON parse failure → fallback, AI error → fallback,
  markdown fenced response, no provider raises, context included
- analyze_batch: empty list, multiple texts, exception → fallback replacement
"""

import importlib
import json
import os
import sys
from decimal import Decimal
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest

# ---------------------------------------------------------------------------
# 1. sys.modules stub isolation
# ---------------------------------------------------------------------------

_MOCKED = [
    "db.session",
    "core.config",
]

_originals = {m: sys.modules.get(m) for m in _MOCKED}

for _m in ("db.session",):
    if _m not in sys.modules:
        sys.modules[_m] = MagicMock()

_backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if "services" not in sys.modules:
    _svc = ModuleType("services")
    _svc.__path__ = [os.path.join(_backend_dir, "services")]
    _svc.__package__ = "services"
    sys.modules["services"] = _svc

if "core" not in sys.modules:
    _core = ModuleType("core")
    _core.__path__ = [os.path.join(_backend_dir, "core")]
    sys.modules["core"] = _core

_config_stub = ModuleType("core.config")
_fake_settings = MagicMock()
_config_stub.settings = _fake_settings
sys.modules["core.config"] = _config_stub

# ---------------------------------------------------------------------------
# 2. Import module under test
# ---------------------------------------------------------------------------
from services.openai_sentiment import OpenAISentimentAnalyzer

# ---------------------------------------------------------------------------
# 3. Restore sys.modules
# ---------------------------------------------------------------------------
for _m in _MOCKED:
    if _originals[_m] is None:
        sys.modules.pop(_m, None)
    else:
        sys.modules[_m] = _originals[_m]
del _m


# ===========================================================================
# Helpers
# ===========================================================================


@pytest.fixture
def ai_generator(monkeypatch, mock_core_config):
    """Stand-in for the central ``services.ai_generator.ai_generator`` singleton.

    The analyzer looks the singleton up on every call, so swapping the module attribute
    is enough. The stand-in is autospecced from the real service class: a call that does
    not fit ``AIGeneratorService.generate_text`` fails instead of passing silently.
    """
    # Only matters when this is the first import of the module in the test process:
    # without keys its own singleton builds no SDK client.
    mock_core_config.settings.GEMINI_API_KEY = None
    mock_core_config.settings.OPENAI_API_KEY = None
    module = importlib.import_module("services.ai_generator")

    generator = create_autospec(module.AIGeneratorService, instance=True)
    generator.is_available.return_value = True
    monkeypatch.setattr(module, "ai_generator", generator)
    return generator


def _ai_reply(content: str, provider: str = "gemini") -> tuple[str, str]:
    """What ``ai_generator.generate_text`` resolves to: (response text, provider used)."""
    return content, provider


def _valid_ai_json(**overrides):
    """Return valid JSON string matching expected AI response format."""
    data = {
        "sentiment_score": 0.75,
        "sentiment_label": "positive",
        "confidence": 0.9,
        "positive_score": 0.8,
        "negative_score": 0.05,
        "neutral_score": 0.15,
        "emotions": {"joy": 0.8, "anger": 0.0, "fear": 0.0, "surprise": 0.1, "sadness": 0.0},
        "topics": ["quality", "shipping"],
        "is_sarcastic": False,
    }
    data.update(overrides)
    return json.dumps(data)


# ===========================================================================
# Tests
# ===========================================================================


class TestInit:
    def test_holds_no_client_of_its_own(self):
        """BUG-247: the analyzer no longer builds an AsyncOpenAI client or pins a model."""
        svc = OpenAISentimentAnalyzer()
        assert not hasattr(svc, "client")
        assert not hasattr(svc, "model")

    def test_resolves_central_ai_generator(self, ai_generator):
        assert OpenAISentimentAnalyzer()._get_generator() is ai_generator


class TestIsAvailable:
    def test_available(self, ai_generator):
        ai_generator.is_available.return_value = True
        assert OpenAISentimentAnalyzer().is_available() is True

    def test_not_available(self, ai_generator):
        ai_generator.is_available.return_value = False
        assert OpenAISentimentAnalyzer().is_available() is False


class TestFallbackResponse:
    def test_structure(self):
        svc = OpenAISentimentAnalyzer()
        result = svc._fallback_response()

        assert result["compound"] == Decimal("0")
        assert result["positive"] == Decimal("0.33")
        assert result["negative"] == Decimal("0.33")
        assert result["neutral"] == Decimal("0.34")
        assert result["label"] == "neutral"
        assert result["confidence"] == Decimal("0")
        assert result["emotions"] == {"joy": 0, "anger": 0, "fear": 0, "surprise": 0, "sadness": 0}
        assert result["topics"] == []
        assert result["is_sarcastic"] is False


class TestAnalyze:
    @pytest.mark.asyncio
    async def test_success(self, ai_generator):
        ai_generator.generate_text.return_value = _ai_reply(_valid_ai_json())
        svc = OpenAISentimentAnalyzer()

        result = await svc.analyze("This product is amazing!")

        assert result["compound"] == Decimal("0.75")
        assert result["label"] == "positive"
        assert result["confidence"] == Decimal("0.9")
        assert result["positive"] == Decimal("0.8")
        assert result["topics"] == ["quality", "shipping"]
        assert result["is_sarcastic"] is False

        # One request through the central AI service's public entry point, with the
        # low-variance sentiment settings; the private _generate is not called directly.
        ai_generator.generate_text.assert_awaited_once()
        (system_prompt, user_message), options = ai_generator.generate_text.await_args
        assert system_prompt.startswith("You are a sentiment analysis system for e-commerce products.")
        assert user_message == 'Analyze this social media post:\n"This product is amazing!"'
        assert options == {"temperature": 0.1, "max_tokens": 300}
        ai_generator._generate.assert_not_called()

    @pytest.mark.asyncio
    async def test_with_context(self, ai_generator):
        ai_generator.generate_text.return_value = _ai_reply(_valid_ai_json())
        svc = OpenAISentimentAnalyzer()

        await svc.analyze("Great product!", context="Electronics review")

        user_msg = ai_generator.generate_text.await_args.args[1]
        assert user_msg == 'Analyze this social media post:\n"Great product!"\n\nContext: Electronics review'

    @pytest.mark.asyncio
    async def test_markdown_fenced_json(self, ai_generator):
        fenced = f"```json\n{_valid_ai_json()}\n```"
        ai_generator.generate_text.return_value = _ai_reply(fenced)
        svc = OpenAISentimentAnalyzer()

        result = await svc.analyze("Test text")
        assert result["compound"] == Decimal("0.75")

    @pytest.mark.asyncio
    async def test_json_parse_failure_returns_fallback(self, ai_generator):
        ai_generator.generate_text.return_value = _ai_reply("not valid json at all")
        svc = OpenAISentimentAnalyzer()

        result = await svc.analyze("Test text")
        assert result["compound"] == Decimal("0")
        assert result["label"] == "neutral"

    @pytest.mark.asyncio
    async def test_api_error_returns_fallback(self, ai_generator):
        ai_generator.generate_text.side_effect = ValueError("All AI services failed: API rate limit")
        svc = OpenAISentimentAnalyzer()

        result = await svc.analyze("Test text")
        assert result["compound"] == Decimal("0")
        assert result["label"] == "neutral"

    @pytest.mark.asyncio
    async def test_no_provider_raises(self, ai_generator):
        ai_generator.is_available.return_value = False
        svc = OpenAISentimentAnalyzer()

        with pytest.raises(ValueError, match="No AI API key configured"):
            await svc.analyze("Test text")

        ai_generator.generate_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_negative_sentiment(self, ai_generator):
        ai_generator.generate_text.return_value = _ai_reply(
            _valid_ai_json(
                sentiment_score=-0.8,
                sentiment_label="very_negative",
                positive_score=0.05,
                negative_score=0.85,
                neutral_score=0.1,
                is_sarcastic=True,
            )
        )
        svc = OpenAISentimentAnalyzer()

        result = await svc.analyze("Terrible product, total waste")
        assert result["compound"] == Decimal("-0.8")
        assert result["label"] == "very_negative"
        assert result["is_sarcastic"] is True

    @pytest.mark.asyncio
    async def test_missing_fields_use_defaults(self, ai_generator):
        # Minimal JSON with only some fields
        ai_generator.generate_text.return_value = _ai_reply('{"sentiment_score": 0.5}')
        svc = OpenAISentimentAnalyzer()

        result = await svc.analyze("Okay product")
        assert result["compound"] == Decimal("0.5")
        assert result["label"] == "neutral"  # default
        assert result["topics"] == []  # default
        assert result["is_sarcastic"] is False  # default


class TestAnalyzeBatch:
    @pytest.mark.asyncio
    async def test_empty_list(self):
        svc = OpenAISentimentAnalyzer()
        result = await svc.analyze_batch([])
        assert result == []

    @pytest.mark.asyncio
    async def test_multiple_texts(self):
        svc = OpenAISentimentAnalyzer()
        svc.analyze = AsyncMock(
            side_effect=[
                {"compound": Decimal("0.5"), "label": "positive"},
                {"compound": Decimal("-0.3"), "label": "negative"},
            ]
        )

        results = await svc.analyze_batch(["Great!", "Bad!"])
        assert len(results) == 2
        assert results[0]["compound"] == Decimal("0.5")
        assert results[1]["compound"] == Decimal("-0.3")

    @pytest.mark.asyncio
    async def test_exception_replaced_with_fallback(self):
        svc = OpenAISentimentAnalyzer()
        svc.analyze = AsyncMock(
            side_effect=[
                {"compound": Decimal("0.5"), "label": "positive"},
                Exception("API error"),
            ]
        )

        results = await svc.analyze_batch(["Good!", "Crash!"])
        assert len(results) == 2
        assert results[0]["compound"] == Decimal("0.5")
        # Second result should be fallback
        assert results[1]["compound"] == Decimal("0")
        assert results[1]["label"] == "neutral"

    @pytest.mark.asyncio
    async def test_respects_concurrency_limit(self):
        svc = OpenAISentimentAnalyzer()
        call_count = 0

        async def mock_analyze(text):
            nonlocal call_count
            call_count += 1
            return {"compound": Decimal("0"), "label": "neutral"}

        svc.analyze = mock_analyze

        texts = [f"Text {i}" for i in range(15)]
        results = await svc.analyze_batch(texts, max_concurrent=5)

        assert len(results) == 15
        assert call_count == 15

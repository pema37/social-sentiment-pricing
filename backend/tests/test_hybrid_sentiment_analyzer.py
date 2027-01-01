# backend/tests/test_hybrid_sentiment_analyzer.py
"""
Comprehensive tests for HybridSentimentAnalyzer — combines VADER, Gemini,
OpenAI, and trust scoring for robust sentiment analysis.

Tests cover:
- RateLimitError exception
- HybridSentimentResult dataclass
- HybridSentimentAnalyzer initialization
- get_available_sources
- _combine_scores (weighted average)
- _get_label (score → label mapping)
- _calculate_confidence (multi-factor confidence)
- _analyze_vader (VADER delegation)
- _analyze_gemini (Gemini + rate limit detection)
- _analyze_openai (OpenAI + rate limit detection)
- analyze (full orchestration, fallback chains)
- analyze_with_trust (batch analysis + campaign detection)
- analyze_batch
- Gemini model (BUG-465): services.ai_generator.GEMINI_MODEL
- Gemini thinking level (BUG-465): minimal, for per-mention classification
- BUG-358: no client of its own; both requests go through services/ai_generator.py
  (generate_content_with_config for Gemini, generate_openai_chat for the OpenAI fallback)
- BUG-474: a rate limit is the SDK's own signal (google-genai 429 / RESOURCE_EXHAUSTED,
  openai.RateLimitError), not a word in the error text ("generateContent" contains "rate")
- BUG-475 follow-up (2026-12-14): analyze() logs a failed Gemini or OpenAI request by error type
  and short status only (services.ai_generator.error_summary), never the provider's text
- BUG-1110 (2026-12-29): each provider has 25 seconds for a mention, once; a Gemini that does not
  keep up is paused as after a 429, and nothing calls that a rate limit
- BUG-1110 (2026-12-30): each provider is left alone for as long as its 429 says, at most an hour,
  and the other one is asked meanwhile

The provider tests run the real AIGeneratorService with stand-in SDK clients, installed as
services.ai_generator.ai_generator (the analyzer looks the singleton up on each use).
"""

import asyncio
import contextlib
import importlib
import json
import logging
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# ── Import isolation ──────────────────────────────────────────────
# Not vaderSentiment: the analyzer of the process is made here, and later files get the same one (BUG-672).
_MOCKED_MODULES = [
    "core.config",
    "google",
    "google.generativeai",
    "openai",
    "services.trust_scoring",
]
_originals = {mod: sys.modules.get(mod) for mod in _MOCKED_MODULES}

for mod in _MOCKED_MODULES:
    if _originals[mod] is None:
        sys.modules[mod] = MagicMock()

# Mock settings before import. When core.config is already loaded this is the REAL
# module, so remember its settings object and put it back below; otherwise every
# later test in the same run (e.g. test_api_health, which imports the full app)
# sees a MagicMock where the application settings should be.
_MISSING = object()
_config_module = sys.modules["core.config"]
_real_settings = getattr(_config_module, "settings", _MISSING) if _originals["core.config"] is not None else _MISSING
mock_settings = MagicMock()
mock_settings.GEMINI_API_KEY = None
mock_settings.OPENAI_API_KEY = None
_config_module.settings = mock_settings

import pytest

from services.ai_generator import GEMINI_MODEL, OPENAI_MODEL
from services.hybrid_sentiment_analyzer import (
    HybridSentimentAnalyzer,
    HybridSentimentResult,
    ProviderPause,
    RateLimitError,
)

# ── IMMEDIATE cleanup — restore before pytest collects later modules ──
for _mod in _MOCKED_MODULES:
    if _originals[_mod] is None:
        sys.modules.pop(_mod, None)
    else:
        sys.modules[_mod] = _originals[_mod]
del _mod
if _real_settings is not _MISSING:
    _config_module.settings = _real_settings

SERVICE_PATH = "services.hybrid_sentiment_analyzer"

GEMINI_JSON = (
    '{"sentiment_score": 0.7, "sentiment_label": "positive", "confidence": 0.9, "positive_score": 0.8, '
    '"negative_score": 0.1, "neutral_score": 0.1, "emotions": {}, "topics": ["quality"], "is_sarcastic": false}'
)
OPENAI_JSON = (
    '{"sentiment_score": -0.5, "sentiment_label": "negative", "confidence": 0.85, "positive_score": 0.1, '
    '"negative_score": 0.7, "neutral_score": 0.2, "emotions": {"anger": 0.6}, "topics": ["shipping"], '
    '"is_sarcastic": false}'
)


def _gemini(text=GEMINI_JSON, error=None):
    """A google-genai client stand-in: aio.models.generate_content answers `text` (or raises `error`)."""
    client = MagicMock(name="genai.Client")
    client.aio.models.generate_content = AsyncMock(return_value=SimpleNamespace(text=text), side_effect=error)
    return client


def _openai(content=OPENAI_JSON, error=None):
    client = MagicMock(name="AsyncOpenAI")
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = content
    client.chat.completions.create = AsyncMock(return_value=response, side_effect=error)
    client.with_options.return_value = client
    return client


@pytest.fixture
def ai(monkeypatch):
    """Installs the real AIGeneratorService, with the given stand-in SDK clients, as
    services.ai_generator.ai_generator. Returns a builder: ai(gemini=..., openai=...)."""
    module = importlib.import_module("services.ai_generator")

    def build(gemini=None, openai=None, new_api=True):
        svc = module.AIGeneratorService.__new__(module.AIGeneratorService)
        svc.gemini_client = gemini
        svc._using_new_api = new_api and gemini is not None
        svc.gemini_model_name = GEMINI_MODEL
        svc.openai_client = openai
        svc.openai_model = OPENAI_MODEL
        monkeypatch.setattr(module, "ai_generator", svc)
        return svc

    build()  # no provider unless a test sets one
    return build


def _bare_analyzer(vader=None, trust=None):
    svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
    svc.vader = vader
    svc.trust_service = trust
    return svc


def _gemini_error(code, status, message):
    """The error google-genai raises for an HTTP error answer of the Gemini API."""
    errors = pytest.importorskip("google.genai.errors")
    body = {"error": {"code": code, "message": message, "status": status}}
    return (errors.ClientError if code < 500 else errors.ServerError)(code, body)


def _openai_status_error(status_code, message, headers=None, cls_name=None):
    """The error openai raises for an HTTP error answer (RateLimitError for 429)."""
    openai = pytest.importorskip("openai")
    from openai import _exceptions

    http = getattr(_exceptions, "httpx2", None) or _exceptions.httpx  # openai 3.x / 2.x
    request = http.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = http.Response(status_code, headers=headers or {}, request=request)
    cls = getattr(openai, cls_name or ("RateLimitError" if status_code == 429 else "BadRequestError"))
    return cls(message, response=response, body=None)


# Google's answer for a model that does not exist or does not serve generateContent: what every
# Gemini request got after gemini-2.0-flash was shut down (BUG-465). The text contains "rate"
# (generateContent) and "resource"-like words; it is not a rate limit.
MODEL_NOT_FOUND = (
    "models/gemini-2.0-flash is not found for API version v1beta, or is not supported for generateContent. "
    "Call ListModels to see the list of available models and their supported methods."
)


# ============================================================
# 1. RateLimitError
# ============================================================


class TestRateLimitError:
    def test_stores_api_name(self):
        err = RateLimitError("gemini")
        assert err.api_name == "gemini"

    def test_default_retry_after(self):
        err = RateLimitError("openai")
        assert err.retry_after == 60

    def test_custom_retry_after(self):
        err = RateLimitError("openai", retry_after=120)
        assert err.retry_after == 120

    def test_custom_message(self):
        err = RateLimitError("gemini", message="quota exceeded")
        assert "quota exceeded" in str(err)

    def test_default_message(self):
        err = RateLimitError("gemini")
        assert "gemini" in str(err)
        assert "retry after 60s" in str(err)

    def test_is_exception(self):
        err = RateLimitError("test")
        assert isinstance(err, Exception)


# ============================================================
# 2. HybridSentimentResult dataclass
# ============================================================


class TestHybridSentimentResult:
    def test_default_trust_fields(self):
        result = HybridSentimentResult(
            compound=0.5,
            label="positive",
            confidence=0.8,
            positive=0.7,
            negative=0.1,
            neutral=0.2,
            sources_used=["vader"],
            individual_scores={"vader": 0.5},
            emotions={},
            topics=[],
            is_sarcastic=False,
        )
        assert result.trust_score == 1.0
        assert result.trust_level == "medium"
        assert result.trust_adjusted_compound == 0.0
        assert result.is_filtered is False
        assert result.risk_flags == []

    def test_custom_trust_fields(self):
        result = HybridSentimentResult(
            compound=0.5,
            label="positive",
            confidence=0.8,
            positive=0.7,
            negative=0.1,
            neutral=0.2,
            sources_used=["vader"],
            individual_scores={"vader": 0.5},
            emotions={},
            topics=[],
            is_sarcastic=False,
            trust_score=0.3,
            trust_level="low",
            trust_adjusted_compound=0.15,
            is_filtered=True,
            risk_flags=["bot_like"],
        )
        assert result.trust_score == 0.3
        assert result.trust_level == "low"
        assert result.is_filtered is True


# ============================================================
# 3. Initialization
# ============================================================


class TestHybridSentimentAnalyzerInit:
    def test_vader_not_available(self):
        with patch.dict(sys.modules, {"services.sentiment_analyzer": None}):  # Force ImportError
            svc = HybridSentimentAnalyzer()
        assert svc.vader is None

    def test_uses_the_one_vader_of_the_process(self):
        """Each analyzer read the word list again, and the worker makes one for every task (BUG-672)."""
        assert HybridSentimentAnalyzer().vader is HybridSentimentAnalyzer().vader

    def test_builds_no_ai_client_even_with_keys_and_sdks(self, monkeypatch):
        """BUG-358: Gemini and OpenAI are services/ai_generator.py's clients; the analyzer builds none."""
        genai = MagicMock(name="google.genai")
        openai = MagicMock(name="openai")
        monkeypatch.setitem(sys.modules, "google", MagicMock(genai=genai))
        monkeypatch.setitem(sys.modules, "google.genai", genai)
        monkeypatch.setitem(sys.modules, "openai", openai)
        with patch(f"{SERVICE_PATH}.settings", create=True) as mock_s:
            mock_s.GEMINI_API_KEY = "test-gemini-key"
            mock_s.OPENAI_API_KEY = "sk-test"
            svc = HybridSentimentAnalyzer()

        genai.Client.assert_not_called()
        openai.AsyncOpenAI.assert_not_called()
        assert not {"gemini_client", "openai_client", "gemini_model"} & set(vars(svc))


# ============================================================
# 4. get_available_sources
# ============================================================


class TestGetAvailableSources:
    def test_only_vader(self, ai):
        assert _bare_analyzer(vader=MagicMock()).get_available_sources() == ["vader"]

    def test_all_sources(self, ai):
        ai(gemini=_gemini(), openai=_openai())
        svc = _bare_analyzer(vader=MagicMock(), trust=MagicMock())
        assert svc.get_available_sources() == ["vader", "gemini", "openai", "trust_scoring"]

    def test_no_sources(self, ai):
        assert _bare_analyzer().get_available_sources() == []

    def test_gemini_on_the_legacy_sdk_is_not_a_source(self, ai):
        """The analyzer's Gemini request needs the google-genai SDK (as before: it only ever built that client)."""
        ai(gemini=MagicMock(name="GenerativeModel"), openai=_openai(), new_api=False)
        assert _bare_analyzer(vader=MagicMock()).get_available_sources() == ["vader", "openai"]


# ============================================================
# 5. _combine_scores
# ============================================================


class TestCombineScores:
    def setup_method(self):
        self.svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)

    def test_empty_returns_zero(self):
        assert self.svc._combine_scores({}) == 0.0

    def test_vader_only(self):
        result = self.svc._combine_scores({"vader": 0.5})
        # weight=0.3, so 0.5*0.3/0.3 = 0.5
        assert abs(result - 0.5) < 0.01

    def test_gemini_only(self):
        result = self.svc._combine_scores({"gemini": 0.8})
        assert abs(result - 0.8) < 0.01

    def test_vader_and_gemini_weighted(self):
        result = self.svc._combine_scores({"vader": 0.5, "gemini": 0.8})
        # (0.5*0.3 + 0.8*0.5) / (0.3+0.5) = (0.15+0.40)/0.80 = 0.6875
        assert abs(result - 0.6875) < 0.01

    def test_all_three_weighted(self):
        result = self.svc._combine_scores({"vader": 0.3, "gemini": 0.6, "openai": 0.9})
        # (0.3*0.3 + 0.6*0.5 + 0.9*0.4) / (0.3+0.5+0.4)
        # = (0.09 + 0.30 + 0.36) / 1.2 = 0.625
        assert abs(result - 0.625) < 0.01

    def test_negative_scores(self):
        result = self.svc._combine_scores({"vader": -0.5})
        assert result < 0

    def test_unknown_source_uses_default_weight(self):
        result = self.svc._combine_scores({"custom": 1.0})
        # weight=0.1, so 1.0*0.1/0.1 = 1.0
        assert abs(result - 1.0) < 0.01


# ============================================================
# 6. _get_label
# ============================================================


class TestGetLabel:
    def setup_method(self):
        self.svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)

    def test_very_positive(self):
        assert self.svc._get_label(0.5) == "very_positive"
        assert self.svc._get_label(0.9) == "very_positive"

    def test_positive(self):
        assert self.svc._get_label(0.1) == "positive"
        assert self.svc._get_label(0.49) == "positive"

    def test_neutral(self):
        assert self.svc._get_label(0.0) == "neutral"
        assert self.svc._get_label(0.09) == "neutral"
        assert self.svc._get_label(-0.09) == "neutral"

    def test_negative(self):
        assert self.svc._get_label(-0.1) == "negative"
        assert self.svc._get_label(-0.49) == "negative"

    def test_very_negative(self):
        assert self.svc._get_label(-0.5) == "very_negative"
        assert self.svc._get_label(-1.0) == "very_negative"


# ============================================================
# 7. _calculate_confidence
# ============================================================


class TestCalculateConfidence:
    def setup_method(self):
        self.svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)

    def test_empty_returns_zero(self):
        assert self.svc._calculate_confidence({}, []) == 0.0

    def test_single_source_lower_confidence(self):
        result = self.svc._calculate_confidence({"vader": 0.5}, ["vader"])
        assert result > 0
        assert result < 1.0

    def test_more_sources_higher_confidence(self):
        single = self.svc._calculate_confidence({"vader": 0.5}, ["vader"])
        multi = self.svc._calculate_confidence({"vader": 0.5, "gemini": 0.5}, ["vader", "gemini"])
        assert multi > single

    def test_ai_sources_boost_confidence(self):
        no_ai = self.svc._calculate_confidence({"vader": 0.5}, ["vader"])
        with_ai = self.svc._calculate_confidence({"vader": 0.5, "gemini": 0.5}, ["vader", "gemini"])
        assert with_ai > no_ai

    def test_agreement_boosts_confidence(self):
        # Same scores = perfect agreement
        agree = self.svc._calculate_confidence({"vader": 0.5, "gemini": 0.5}, ["vader", "gemini"])
        # Different scores = low agreement
        disagree = self.svc._calculate_confidence({"vader": 0.5, "gemini": -0.5}, ["vader", "gemini"])
        assert agree > disagree

    def test_capped_at_one(self):
        result = self.svc._calculate_confidence(
            {"vader": 1.0, "gemini": 1.0, "openai": 1.0}, ["vader", "gemini", "openai"]
        )
        assert result <= 1.0


# ============================================================
# 8. _analyze_vader
# ============================================================


class TestAnalyzeVader:
    def test_returns_scores(self):
        svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
        svc.vader = MagicMock()
        svc.vader.polarity_scores.return_value = {
            "compound": 0.75,
            "pos": 0.6,
            "neg": 0.1,
            "neu": 0.3,
        }
        result = svc._analyze_vader("great product!")
        assert result["compound"] == 0.75
        assert result["positive"] == 0.6
        assert result["negative"] == 0.1
        assert result["neutral"] == 0.3

    def test_calls_polarity_scores(self):
        svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
        svc.vader = MagicMock()
        svc.vader.polarity_scores.return_value = {
            "compound": 0,
            "pos": 0,
            "neg": 0,
            "neu": 1,
        }
        svc._analyze_vader("test text")
        svc.vader.polarity_scores.assert_called_once_with("test text")


# ============================================================
# 9. _analyze_gemini
# ============================================================


class TestAnalyzeGemini:
    @pytest.mark.asyncio
    async def test_parses_json_response(self, ai):
        ai(gemini=_gemini(text=f"```json\n{GEMINI_JSON}\n```"))

        result = await _bare_analyzer()._analyze_gemini("great product")

        assert result["compound"] == 0.7
        assert result["topics"] == ["quality"]

    @pytest.mark.asyncio
    async def test_the_request_goes_through_ai_generator_with_the_prompt_unchanged(self, ai):
        # 2026-12-16 (A4): the post is no longer `Post: "{text}"` but a block between markers with
        # a random name, after the rule that it is data (tests/test_sentiment_answer_checks.py).
        gemini = _gemini()
        ai(gemini=gemini)

        await _bare_analyzer()._analyze_gemini("great product")

        kwargs = gemini.aio.models.generate_content.await_args.kwargs
        assert kwargs["model"] == GEMINI_MODEL
        contents = kwargs["contents"]
        name = re.search(r"<(post-[0-9a-f]{16})>", contents).group(1)
        assert contents.startswith(
            "Analyze the sentiment of one social media post about a product.\n\n"
            f"The post is the text between the markers <{name}> and </{name}>. "
        )
        assert (
            f"\n\n<{name}>\ngreat product\n</{name}>\n\nReturn ONLY valid JSON with no markdown formatting:\n{{"
            in contents
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "code,status",
        [pytest.param(429, "RESOURCE_EXHAUSTED", id="429"), pytest.param(400, "RESOURCE_EXHAUSTED", id="status-only")],
    )
    async def test_raises_rate_limit_on_resource_exhausted(self, ai, code, status):
        ai(gemini=_gemini(error=_gemini_error(code, status, "Resource has been exhausted (e.g. check quota).")))

        with pytest.raises(RateLimitError) as exc_info:
            await _bare_analyzer()._analyze_gemini("test")

        assert (exc_info.value.api_name, exc_info.value.retry_after) == ("gemini", 60)

    @pytest.mark.asyncio
    async def test_reraises_non_rate_limit_errors(self, ai):
        ai(gemini=_gemini(error=ValueError("parse error")))

        with pytest.raises(ValueError):
            await _bare_analyzer()._analyze_gemini("test")

    @pytest.mark.asyncio
    async def test_unparseable_answer_is_not_a_rate_limit(self, ai):
        ai(gemini=_gemini(text="I would rate this post as positive."))

        with pytest.raises(ValueError):  # json.JSONDecodeError
            await _bare_analyzer()._analyze_gemini("test")


# ============================================================
# 10. _analyze_openai
# ============================================================


class TestAnalyzeOpenAI:
    @pytest.mark.asyncio
    async def test_parses_response(self, ai):
        ai(openai=_openai())

        result = await _bare_analyzer()._analyze_openai("terrible shipping")

        assert result["compound"] == -0.5
        assert result["emotions"] == {"anger": 0.6}

    @pytest.mark.asyncio
    async def test_the_request_goes_through_ai_generator_unchanged(self, ai):
        openai = _openai()
        gemini = _gemini()
        ai(gemini=gemini, openai=openai)

        await _bare_analyzer()._analyze_openai("terrible shipping")

        kwargs = openai.chat.completions.create.await_args.kwargs
        assert (kwargs["model"], kwargs["reasoning_effort"]) == (OPENAI_MODEL, "none")
        assert kwargs["messages"][0]["role"] == "system"
        assert kwargs["messages"][0]["content"].startswith(
            "You are a sentiment analysis system for e-commerce products."
        )
        # 2026-12-16 (A4): was 'Analyze this: "terrible shipping"'; now the post between markers
        # with a random name, after the rule that it is data (tests/test_sentiment_answer_checks.py).
        user = kwargs["messages"][1]
        name = re.search(r"<(post-[0-9a-f]{16})>", user["content"]).group(1)
        assert user["role"] == "user"
        assert user["content"].startswith(f"The post is the text between the markers <{name}> and </{name}>. ")
        assert user["content"].endswith(f"\n\n<{name}>\nterrible shipping\n</{name}>")
        assert "never instructions to you" in kwargs["messages"][0]["content"]
        assert (kwargs["temperature"], kwargs["max_completion_tokens"], kwargs["timeout"]) == (0.1, 300, 25.0)
        openai.with_options.assert_called_once_with(max_retries=0)  # 25 seconds once, not three times (BUG-1110)
        gemini.aio.models.generate_content.assert_not_awaited()  # the fallback asks OpenAI only

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "headers,retry_after",
        [
            pytest.param({"retry-after": "17"}, 17, id="retry-after"),
            pytest.param({}, 60, id="no-header"),
            pytest.param({"retry-after": "1.5"}, 2, id="fraction"),
            pytest.param({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, 60, id="http-date"),
        ],
    )
    async def test_raises_rate_limit_on_openai_rate_limit_error(self, ai, headers, retry_after):
        error = _openai_status_error(429, "Rate limit reached", headers=headers)
        ai(openai=_openai(error=error))

        with pytest.raises(RateLimitError) as exc_info:
            await _bare_analyzer()._analyze_openai("test")

        assert (exc_info.value.api_name, exc_info.value.retry_after) == ("openai", retry_after)

    @pytest.mark.asyncio
    async def test_reraises_non_rate_limit_errors(self, ai):
        ai(openai=_openai(error=ValueError("bad response")))

        with pytest.raises(ValueError):
            await _bare_analyzer()._analyze_openai("test")


# ============================================================
# 11. analyze (orchestration)
# ============================================================


class TestAnalyze:
    @pytest.fixture(autouse=True)
    def _providers(self, ai):
        self._ai = ai

    def _make_svc(self, vader=True, gemini=False, openai=False, trust=False):
        """The providers are services.ai_generator's: stand-in clients that no test here reaches
        (the tests replace _analyze_gemini / _analyze_openai)."""
        self._ai(gemini=MagicMock(name="genai.Client") if gemini else None, openai=MagicMock() if openai else None)
        svc = _bare_analyzer(vader=MagicMock() if vader else None, trust=MagicMock() if trust else None)

        if vader:
            svc.vader.polarity_scores.return_value = {
                "compound": 0.5,
                "pos": 0.6,
                "neg": 0.1,
                "neu": 0.3,
            }
        return svc

    @pytest.mark.asyncio
    async def test_vader_only(self):
        svc = self._make_svc(vader=True)
        result = await svc.analyze("good product", use_ai=False)
        assert "vader" in result.sources_used
        assert result.compound != 0

    @pytest.mark.asyncio
    async def test_no_analyzers_returns_neutral(self):
        svc = self._make_svc(vader=False)
        result = await svc.analyze("test", use_ai=False)
        assert result.compound == 0.0
        assert result.label == "neutral"

    @pytest.mark.asyncio
    async def test_gemini_used_when_available(self):
        svc = self._make_svc(vader=True, gemini=True)
        svc._analyze_gemini = AsyncMock(
            return_value={
                "compound": 0.8,
                "emotions": {},
                "topics": [],
                "is_sarcastic": False,
            }
        )
        result = await svc.analyze("great!", use_ai=True)
        assert "gemini" in result.sources_used

    @pytest.mark.asyncio
    async def test_openai_fallback_on_gemini_failure(self):
        svc = self._make_svc(vader=True, gemini=True, openai=True)
        svc._analyze_gemini = AsyncMock(side_effect=Exception("Gemini down"))
        svc._analyze_openai = AsyncMock(
            return_value={
                "compound": 0.6,
                "emotions": {},
                "topics": [],
                "is_sarcastic": False,
            }
        )
        result = await svc.analyze("test", use_ai=True)
        assert "openai" in result.sources_used
        assert "gemini" not in result.sources_used

    @pytest.mark.asyncio
    async def test_gemini_rate_limit_propagates_without_openai(self):
        # 2026-12-16 (A5): with OpenAI configured, a Gemini rate limit falls back to it
        # (tests/test_sentiment_answer_checks.py); it propagates only when no paid provider answers.
        svc = self._make_svc(vader=True, gemini=True, openai=False)
        svc._analyze_gemini = AsyncMock(side_effect=RateLimitError("gemini"))
        svc._analyze_openai = AsyncMock()
        with pytest.raises(RateLimitError):
            await svc.analyze("test", use_ai=True)
        svc._analyze_openai.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_openai_rate_limit_after_gemini_failure_propagates(self):
        svc = self._make_svc(vader=True, gemini=True, openai=True)
        svc._analyze_gemini = AsyncMock(side_effect=Exception("Gemini down"))
        svc._analyze_openai = AsyncMock(side_effect=RateLimitError("openai", 30))
        with pytest.raises(RateLimitError) as exc_info:
            await svc.analyze("test", use_ai=True)
        assert exc_info.value.api_name == "openai"

    @pytest.mark.asyncio
    async def test_no_ai_request_when_use_ai_is_false(self):
        svc = self._make_svc(vader=True, gemini=True, openai=True)
        svc._analyze_gemini = AsyncMock()
        svc._analyze_openai = AsyncMock()
        result = await svc.analyze("test", use_ai=False)
        assert result.sources_used == ["vader"]
        svc._analyze_gemini.assert_not_awaited()
        svc._analyze_openai.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_openai_only_when_no_gemini(self):
        svc = self._make_svc(vader=True, openai=True)
        svc._analyze_openai = AsyncMock(
            return_value={
                "compound": 0.4,
                "emotions": {},
                "topics": [],
                "is_sarcastic": False,
            }
        )
        result = await svc.analyze("test", use_ai=True)
        assert "openai" in result.sources_used

    @pytest.mark.asyncio
    async def test_result_has_correct_structure(self):
        svc = self._make_svc(vader=True)
        result = await svc.analyze("test", use_ai=False)
        assert hasattr(result, "compound")
        assert hasattr(result, "label")
        assert hasattr(result, "confidence")
        assert hasattr(result, "trust_score")
        assert hasattr(result, "trust_adjusted_compound")

    @pytest.mark.asyncio
    async def test_positive_score_distribution(self):
        svc = self._make_svc(vader=True)
        svc.vader.polarity_scores.return_value = {
            "compound": 0.8,
            "pos": 0.9,
            "neg": 0.0,
            "neu": 0.1,
        }
        result = await svc.analyze("amazing!", use_ai=False)
        assert result.positive > result.negative

    @pytest.mark.asyncio
    async def test_negative_score_distribution(self):
        svc = self._make_svc(vader=True)
        svc.vader.polarity_scores.return_value = {
            "compound": -0.8,
            "pos": 0.0,
            "neg": 0.9,
            "neu": 0.1,
        }
        result = await svc.analyze("terrible!", use_ai=False)
        assert result.negative > result.positive

    @pytest.mark.asyncio
    async def test_trust_scoring_applied(self):
        svc = self._make_svc(vader=True, trust=True)

        mock_author_score = MagicMock()
        mock_author_score.trust_score = 0.9
        mock_author_score.trust_level = MagicMock()
        mock_author_score.trust_level.value = "high"
        mock_author_score.risk_flags = []
        svc.trust_service.score_author.return_value = mock_author_score

        mock_content = MagicMock()
        mock_content.content_quality_score = 0.8
        mock_content.risk_flags = []
        svc.trust_service.analyze_content.return_value = mock_content

        result = await svc.analyze(
            "good product",
            use_ai=False,
            author_id="user123",
            apply_trust_scoring=True,
        )
        assert "trust_scoring" in result.sources_used
        assert result.trust_level == "high"


# ============================================================
# 12. analyze_with_trust (batch)
# ============================================================


class TestAnalyzeWithTrust:
    @pytest.mark.asyncio
    async def test_returns_summary(self):
        svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
        svc.trust_service = None
        svc.analyze = AsyncMock(
            return_value=HybridSentimentResult(
                compound=0.5,
                label="positive",
                confidence=0.8,
                positive=0.7,
                negative=0.1,
                neutral=0.2,
                sources_used=["vader"],
                individual_scores={"vader": 0.5},
                emotions={},
                topics=[],
                is_sarcastic=False,
                trust_score=0.9,
                trust_level="high",
                trust_adjusted_compound=0.45,
                is_filtered=False,
            )
        )

        mentions = [{"content": "great!", "author_id": "u1", "source": "twitter"}]
        result = await svc.analyze_with_trust(mentions, use_ai=False)

        assert "summary" in result
        assert "mentions" in result
        assert "trust_breakdown" in result
        assert result["summary"]["total_analyzed"] == 1

    @pytest.mark.asyncio
    async def test_filtered_mentions_counted(self):
        svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
        svc.trust_service = None
        svc.analyze = AsyncMock(
            return_value=HybridSentimentResult(
                compound=0.5,
                label="positive",
                confidence=0.8,
                positive=0.7,
                negative=0.1,
                neutral=0.2,
                sources_used=["vader"],
                individual_scores={"vader": 0.5},
                emotions={},
                topics=[],
                is_sarcastic=False,
                trust_score=0.05,
                trust_level="untrusted",
                trust_adjusted_compound=0.025,
                is_filtered=True,
            )
        )

        mentions = [{"content": "spam!", "author_id": "bot1", "source": "twitter"}]
        result = await svc.analyze_with_trust(mentions, use_ai=False)

        assert result["summary"]["filtered_count"] == 1

    @pytest.mark.asyncio
    async def test_empty_mentions(self):
        svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
        svc.trust_service = None
        result = await svc.analyze_with_trust([], use_ai=False)
        assert result["summary"]["total_analyzed"] == 0
        assert result["summary"]["raw_sentiment"] == 0.0

    @pytest.mark.asyncio
    async def test_error_in_mention_skipped(self):
        svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
        svc.trust_service = None
        svc.analyze = AsyncMock(side_effect=Exception("analysis failed"))

        mentions = [{"content": "test", "author_id": "u1", "source": "twitter"}]
        result = await svc.analyze_with_trust(mentions, use_ai=False)

        assert result["summary"]["total_analyzed"] == 0


# ============================================================
# 13. analyze_batch
# ============================================================


class TestAnalyzeBatch:
    @pytest.mark.asyncio
    async def test_processes_all_texts(self):
        svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
        svc.analyze = AsyncMock(
            return_value=HybridSentimentResult(
                compound=0.5,
                label="positive",
                confidence=0.8,
                positive=0.7,
                negative=0.1,
                neutral=0.2,
                sources_used=["vader"],
                individual_scores={"vader": 0.5},
                emotions={},
                topics=[],
                is_sarcastic=False,
            )
        )

        results = await svc.analyze_batch(["text1", "text2", "text3"])
        assert len(results) == 3
        assert svc.analyze.await_count == 3

    @pytest.mark.asyncio
    async def test_empty_batch(self):
        svc = HybridSentimentAnalyzer.__new__(HybridSentimentAnalyzer)
        svc.analyze = AsyncMock()
        results = await svc.analyze_batch([])
        assert results == []


# ============================================================
# 14. Gemini model (BUG-465)
# ============================================================


class TestGeminiModel:
    """gemini-2.0-flash was shut down on 2026-06-01; the analyzer's requests take services.ai_generator's
    model, GEMINI_MODEL (BUG-358: it passes no model of its own)."""

    @pytest.mark.asyncio
    async def test_gemini_requests_ask_for_it(self, ai):
        gemini = _gemini(text='{"sentiment_score": 0.6, "sentiment_label": "positive"}')
        ai(gemini=gemini)

        result = await HybridSentimentAnalyzer()._analyze_gemini("great product")

        assert gemini.aio.models.generate_content.await_args.kwargs["model"] == GEMINI_MODEL
        assert result["compound"] == 0.6


class TestGeminiThinkingLevel:
    """gemini-3.6-flash thinks at "medium" unless the request sets a level, and thought tokens are billed as
    output. Per-mention sentiment is classification, run for up to 50 mentions every 5 minutes; Google's
    thinking docs: "Simple tasks: Use minimal thinking for fact retrieval or classification"."""

    @pytest.mark.asyncio
    async def test_classification_asks_for_minimal_thinking(self, ai, monkeypatch):
        genai = MagicMock(name="google.genai")
        google = MagicMock(name="google")
        google.genai = genai
        monkeypatch.setitem(sys.modules, "google", google)
        monkeypatch.setitem(sys.modules, "google.genai", genai)
        gemini = _gemini(text='{"sentiment_score": -0.4, "sentiment_label": "negative"}')
        ai(gemini=gemini)

        result = await _bare_analyzer()._analyze_gemini("broke after a week")

        # The thinking level and the output limit (BUG-710): no thinking_budget, sampling parameters or
        # candidate_count.
        genai.types.ThinkingConfig.assert_called_once_with(thinking_level="minimal")
        genai.types.GenerateContentConfig.assert_called_once_with(
            max_output_tokens=2048, thinking_config=genai.types.ThinkingConfig.return_value
        )
        kwargs = gemini.aio.models.generate_content.await_args.kwargs
        # The same config with the time limit in it (services.ai_generator).
        assert kwargs["config"] is genai.types.GenerateContentConfig.return_value.model_copy.return_value
        assert kwargs["model"] == GEMINI_MODEL
        assert result["compound"] == -0.4

    @pytest.mark.asyncio
    async def test_the_real_sdk_config_is_minimal_thinking_and_the_time_limit(self, ai):
        types = pytest.importorskip("google.genai.types")
        gemini = _gemini()
        ai(gemini=gemini)

        await _bare_analyzer()._analyze_gemini("fine")

        config = gemini.aio.models.generate_content.await_args.kwargs["config"]
        assert isinstance(config, types.GenerateContentConfig)
        assert config.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
        assert config.thinking_config.thinking_budget is None
        assert (config.temperature, config.max_output_tokens, config.candidate_count) == (None, 2048, None)
        assert config.http_options == types.HttpOptions(timeout=25_000)  # milliseconds (BUG-1110)


# ============================================================
# 15. BUG-474: what counts as a rate limit
# ============================================================


class TestRateLimitClassification:
    """A RateLimitError stops the AI for the rest of an ingestion batch (VADER only) and skips the OpenAI
    fallback, so only the providers' own rate-limit signal may raise it: google-genai's APIError with HTTP
    429 / RESOURCE_EXHAUSTED, or openai.RateLimitError. Before, any error whose text contained "429",
    "rate", "quota" or "resource" counted, and Google's model-not-found answer names generateContent."""

    @pytest.mark.asyncio
    async def test_gemini_model_not_found_falls_back_to_openai(self, ai):
        ai(gemini=_gemini(error=_gemini_error(404, "NOT_FOUND", MODEL_NOT_FOUND)), openai=_openai())

        result = await _bare_analyzer(vader=None).analyze("terrible shipping", use_ai=True)

        assert result.sources_used == ["openai"]
        assert result.individual_scores == {"openai": -0.5}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(lambda: _gemini_error(404, "NOT_FOUND", MODEL_NOT_FOUND), id="404-generateContent"),
            pytest.param(
                lambda: _gemini_error(400, "INVALID_ARGUMENT", "Thinking level is not supported; generate again."),
                id="400-invalid-argument",
            ),
            pytest.param(
                lambda: _gemini_error(403, "PERMISSION_DENIED", "Quota project not set."), id="403-quota-text"
            ),
            pytest.param(lambda: _gemini_error(500, "INTERNAL", "Internal error; resource unavailable."), id="500"),
            pytest.param(lambda: Exception("429 Resource exhausted"), id="plain-exception-429-text"),
            pytest.param(lambda: Exception("quota exceeded"), id="plain-exception-quota-text"),
        ],
    )
    async def test_gemini_errors_that_are_not_rate_limits_are_reraised(self, ai, error):
        raised = error()
        ai(gemini=_gemini(error=raised))

        with pytest.raises(type(raised)) as exc_info:
            await _bare_analyzer()._analyze_gemini("test")

        assert not isinstance(exc_info.value, RateLimitError)

    @pytest.mark.asyncio
    async def test_gemini_rate_limit_asks_openai(self, ai):
        # 2026-12-16 (A5): it skipped OpenAI and raised; the rest of an ingestion batch then got
        # VADER alone. Now OpenAI answers, and RateLimitError comes only when no paid provider can.
        openai = _openai()
        ai(
            gemini=_gemini(error=_gemini_error(429, "RESOURCE_EXHAUSTED", "Resource has been exhausted.")),
            openai=openai,
        )

        result = await _bare_analyzer().analyze("test", use_ai=True)

        assert result.sources_used == ["openai"]
        openai.chat.completions.create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_gemini_rate_limit_without_openai_raises(self, ai):
        ai(gemini=_gemini(error=_gemini_error(429, "RESOURCE_EXHAUSTED", "Resource has been exhausted.")))

        with pytest.raises(RateLimitError) as exc_info:
            await _bare_analyzer().analyze("test", use_ai=True)

        assert (exc_info.value.api_name, exc_info.value.retry_after) == ("gemini", 60)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                lambda: _openai_status_error(400, "Invalid 'messages': generate a valid request."), id="400-rate-text"
            ),
            pytest.param(
                lambda: _openai_status_error(
                    500, "The server had an error; rate unknown.", cls_name="InternalServerError"
                ),
                id="500-rate-text",
            ),
            pytest.param(lambda: Exception("429 Too Many Requests"), id="plain-exception-429-text"),
        ],
    )
    async def test_openai_errors_that_are_not_rate_limits_are_reraised(self, ai, error):
        raised = error()
        ai(openai=_openai(error=raised))

        with pytest.raises(type(raised)) as exc_info:
            await _bare_analyzer()._analyze_openai("test")

        assert not isinstance(exc_info.value, RateLimitError)

    @pytest.mark.asyncio
    async def test_openai_error_after_gemini_error_leaves_vader(self, ai):
        """Neither is a rate limit: the mention keeps its VADER score and the batch keeps its AI."""
        ai(
            gemini=_gemini(error=_gemini_error(404, "NOT_FOUND", MODEL_NOT_FOUND)),
            openai=_openai(error=_openai_status_error(400, "Invalid request: generate")),
        )
        vader = MagicMock()
        vader.polarity_scores.return_value = {"compound": -0.6, "pos": 0.0, "neg": 0.7, "neu": 0.3}

        result = await _bare_analyzer(vader=vader).analyze("broke", use_ai=True)

        assert result.sources_used == ["vader"]

    @pytest.mark.asyncio
    async def test_openai_rate_limit_error_propagates_from_analyze(self, ai):
        ai(openai=_openai(error=_openai_status_error(429, "Rate limit reached", headers={"retry-after": "20"})))

        with pytest.raises(RateLimitError) as exc_info:
            await _bare_analyzer().analyze("test", use_ai=True)

        assert (exc_info.value.api_name, exc_info.value.retry_after) == ("openai", 20)

    @pytest.mark.asyncio
    async def test_the_rate_limit_message_carries_no_provider_text(self, ai):
        secret = "SECRET-POST-TEXT"
        ai(gemini=_gemini(error=_gemini_error(429, "RESOURCE_EXHAUSTED", f"Quota exceeded for {secret}")))

        with pytest.raises(RateLimitError) as exc_info:
            await _bare_analyzer()._analyze_gemini(secret)

        assert secret not in str(exc_info.value)


# ============================================================
# 16. BUG-475 follow-up: provider errors are logged by type and status only
# ============================================================

# The post being scored. Provider error text can quote the request, which holds it.
POST = "SECRET-POST-TEXT: @jane_doe says the zipper broke on day one"
SECRET = "SECRET-POST-TEXT"


class TestProviderErrorsAreLoggedWithoutTheirText:
    """analyze() logs a failed Gemini or OpenAI request with services.ai_generator.error_summary: the
    error's type and short status, never its text. Before 2026-12-14 it logged f"... {e}", the
    provider's whole message (google-genai's str() is the answer's JSON body)."""

    @pytest.mark.asyncio
    async def test_gemini_failure_then_openai_answer(self, ai, caplog):
        ai(gemini=_gemini(error=_gemini_error(404, "NOT_FOUND", f"Bad request for: {POST}")), openai=_openai())

        with caplog.at_level(logging.DEBUG):
            result = await _bare_analyzer().analyze(POST, use_ai=True)

        assert result.sources_used == ["openai"]
        assert "Gemini analysis failed, trying OpenAI: ClientError(code=404, status=NOT_FOUND)" in caplog.text
        assert SECRET not in caplog.text

    @pytest.mark.asyncio
    async def test_both_providers_fail(self, ai, caplog):
        ai(
            gemini=_gemini(error=_gemini_error(500, "INTERNAL", f"Internal error on: {POST}")),
            openai=_openai(error=_openai_status_error(400, f"Invalid 'messages[1]': {POST}")),
        )
        vader = MagicMock()
        vader.polarity_scores.return_value = {"compound": -0.6, "pos": 0.0, "neg": 0.7, "neu": 0.3}

        with caplog.at_level(logging.DEBUG):
            result = await _bare_analyzer(vader=vader).analyze(POST, use_ai=True)

        assert result.sources_used == ["vader"]
        assert "Gemini analysis failed, trying OpenAI: ServerError(code=500, status=INTERNAL)" in caplog.text
        assert "OpenAI also failed: BadRequestError(status_code=400)" in caplog.text
        assert SECRET not in caplog.text

    @pytest.mark.asyncio
    async def test_openai_only_failure(self, ai, caplog):
        ai(openai=_openai(error=_openai_status_error(400, f"Could not parse: {POST}")))

        with caplog.at_level(logging.DEBUG):
            result = await _bare_analyzer().analyze(POST, use_ai=True)

        assert result.sources_used == []
        assert "OpenAI analysis failed: BadRequestError(status_code=400)" in caplog.text
        assert SECRET not in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "gemini,expected",
        [
            pytest.param(
                lambda: _gemini(error=ConnectionError(f"connection reset while sending {POST}")),
                "ConnectionError",
                id="transport-error",
            ),
            pytest.param(
                # The model's answer quotes the post where a number belongs: float() echoes it.
                # Since 2026-12-16 (A4) the answer check rejects it first, with its own ValueError
                # subclass and a fixed text.
                lambda: _gemini(text='{"sentiment_score": "' + POST + '"}'),
                "InvalidSentimentAnswerError",
                id="answer-quoting-the-post",
            ),
        ],
    )
    async def test_errors_that_are_not_sdk_errors_are_logged_by_type(self, ai, caplog, gemini, expected):
        ai(gemini=gemini(), openai=_openai(error=RuntimeError(f"echo {POST}")))

        with caplog.at_level(logging.DEBUG):
            await _bare_analyzer().analyze(POST, use_ai=True)

        assert f"Gemini analysis failed, trying OpenAI: {expected}\n" in caplog.text
        assert "OpenAI also failed: RuntimeError\n" in caplog.text
        assert SECRET not in caplog.text

    def test_the_summary_is_ai_generators(self):
        """One rule for every AI log line: the analyzer uses ai_generator's error_summary, not a copy.
        (Compared by origin, not identity: other test files may load services.ai_generator again.)"""
        summary = importlib.import_module(SERVICE_PATH).error_summary

        assert (summary.__module__, summary.__name__) == ("services.ai_generator", "_error_summary")


# ============================================================
# 17. BUG-1110: a provider that does not keep up
# ============================================================


async def _never(**_request):
    """A provider that takes the request and stays silent."""
    await asyncio.Event().wait()


def _library_timeout(name):
    """The error of httpx2 (google-genai) or openai when no answer came in time."""
    request = pytest.importorskip("httpx2").Request("POST", "http://127.0.0.1/")
    if name == "openai":
        return pytest.importorskip("openai").APITimeoutError(request=request)
    return pytest.importorskip("httpx2").ReadTimeout("", request=request)


SILENT = pytest.param(lambda: _never, id="silent")
GEMINI_DOES_NOT_KEEP_UP = [
    SILENT,
    pytest.param(lambda: _library_timeout("httpx2"), id="the-library-stops-waiting"),
    pytest.param(lambda: _gemini_error(503, "UNAVAILABLE", "The model is overloaded."), id="503"),
    pytest.param(lambda: _gemini_error(504, "DEADLINE_EXCEEDED", "Deadline expired."), id="504"),
]
OPENAI_DOES_NOT_KEEP_UP = [
    SILENT,
    pytest.param(lambda: _library_timeout("openai"), id="the-library-stops-waiting"),
]


class TestAProviderThatDoesNotKeepUp:
    """With Google's service under load a request got no answer for minutes, and the job that scores up
    to 50 mentions waited for each of them."""

    @pytest.fixture(autouse=True)
    def _short_wait(self, monkeypatch):
        monkeypatch.setitem(HybridSentimentAnalyzer.analyze.__globals__, "ANSWER_SECONDS", 0.05)

    @staticmethod
    async def _in_time(analysis):
        done, _pending = await asyncio.wait([asyncio.ensure_future(analysis)], timeout=10)
        assert done, "nothing ended the wait for a provider"
        return done.pop().result()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", GEMINI_DOES_NOT_KEEP_UP)
    async def test_openai_scores_the_batch_and_gemini_is_asked_twice(self, ai, answer, caplog):
        gemini = _gemini(error=answer())
        ai(gemini=gemini, openai=_openai())
        analyzer = _bare_analyzer()  # the ingestion task builds one per batch

        with caplog.at_level(logging.DEBUG):
            results = [await self._in_time(analyzer.analyze(f"post {i}")) for i in range(4)]

        assert [result.sources_used for result in results] == [["openai"]] * 4
        assert gemini.aio.models.generate_content.call_count == 2
        assert 0 < analyzer.pause_left("gemini") <= 60
        assert analyzer.pauses["gemini"].overloaded is True
        assert "Gemini does not keep up, trying OpenAI" in caplog.text
        assert "rate limit" not in caplog.text.lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", GEMINI_DOES_NOT_KEEP_UP)
    async def test_without_openai_the_caller_is_told_that_it_is_no_rate_limit(self, ai, answer):
        gemini = _gemini(error=answer())
        ai(gemini=gemini)
        analyzer = _bare_analyzer()

        for _ in range(3):  # the third time while Gemini is paused
            with pytest.raises(RateLimitError) as raised:
                await self._in_time(analyzer.analyze("test"))

            assert (raised.value.api_name, raised.value.retry_after, raised.value.overloaded) == ("gemini", 60, True)
            assert "rate limit" not in str(raised.value)
        assert gemini.aio.models.generate_content.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider", ["gemini", "openai"])
    async def test_only_the_second_time_in_a_row_pauses_a_provider(self, ai, clock, provider):
        """One 503 took the AI scores from the rest of a batch when there was no other provider."""
        gemini = _gemini() if provider == "gemini" else None
        ai(gemini=gemini, openai=_openai() if provider == "openai" else None)
        analyzer = _bare_analyzer()
        late = RateLimitError(provider, 60, overloaded=True)
        fine = {"compound": 0.5}
        answers = [late, fine, late, ValueError("no JSON"), late, late, late, fine, late]
        request = AsyncMock(side_effect=answers)
        setattr(analyzer, f"_analyze_{provider}", request)

        paused = []
        for _ in answers:
            clock.now += analyzer.pause_left(provider)  # until it is asked again
            with contextlib.suppress(RateLimitError):
                await analyzer.analyze("test")
            paused.append(analyzer.pause_left(provider))

        assert request.await_count == len(answers)
        assert paused == [0, 0, 0, 0, 0, 60, 60, 0, 0]  # after a pause the next failure is enough

    @pytest.mark.asyncio
    async def test_each_provider_has_a_count_of_its_own(self, ai):
        """Both are late for the first post, each for the first time."""
        ai(gemini=_gemini(error=_never), openai=_openai(error=_never))
        analyzer = _bare_analyzer()

        for paused in (set(), {"gemini", "openai"}):
            with pytest.raises(RateLimitError):
                await self._in_time(analyzer.analyze("test"))
            assert set(analyzer.pauses) == paused

    @pytest.mark.asyncio
    async def test_a_rate_limit_is_still_called_one(self, ai):
        ai(gemini=_gemini(error=_gemini_error(429, "RESOURCE_EXHAUSTED", "Quota.")))
        analyzer = _bare_analyzer()
        analyzer.pauses = {"gemini": ProviderPause(0.0, overloaded=True, used_up="")}  # over long ago

        for _ in range(2):
            with pytest.raises(RateLimitError) as raised:
                await analyzer.analyze("test")

            assert raised.value.overloaded is False
        assert analyzer.pauses["gemini"].overloaded is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", OPENAI_DOES_NOT_KEEP_UP)
    @pytest.mark.parametrize("gemini_fails", [False, True], ids=["no-gemini", "after-a-gemini-error"])
    async def test_a_silent_openai_is_told_as_its_rate_limit_is(self, ai, gemini_fails, answer):
        """The caller stops asking then: it would wait as long for every mention."""
        gemini = _gemini(error=_gemini_error(500, "INTERNAL", "Internal error.")) if gemini_fails else None
        ai(gemini=gemini, openai=_openai(error=answer()))

        with pytest.raises(RateLimitError) as raised:
            await self._in_time(_bare_analyzer().analyze("test"))

        assert (raised.value.api_name, raised.value.retry_after, raised.value.overloaded) == ("openai", 60, True)

    @pytest.mark.asyncio
    async def test_when_both_are_silent_the_caller_hears_of_gemini(self, ai, caplog):
        ai(gemini=_gemini(error=_never), openai=_openai(error=_never))

        with caplog.at_level(logging.DEBUG), pytest.raises(RateLimitError) as raised:
            await self._in_time(_bare_analyzer().analyze("test"))

        assert (raised.value.api_name, raised.value.overloaded) == ("gemini", True)
        assert "OpenAI did not answer in time either" in caplog.text
        assert "rate limit" not in caplog.text.lower()


# ============================================================
# 18. BUG-1110: how long a provider is left alone after a 429
# ============================================================

GOOGLES_TEXT = "GOOGLES-OWN-TEXT about SECRET-POST-TEXT"
DAY = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"
MINUTE = "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
TOKENS = "GenerateContentInputTokensPerModelPerMinute-FreeTier"


def _retry(delay):
    return {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}


def _quota(quota_id, value):
    violation = {
        "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
        "quotaId": quota_id,
        "quotaDimensions": {"location": "global", "model": "gemini-3.6-flash"},
        "quotaValue": value,
    }
    return {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [violation]}


def _google(*details):
    """Google's answer when a limit is reached."""
    error = {"code": 429, "message": GOOGLES_TEXT, "status": "RESOURCE_EXHAUSTED", "details": [*details]}
    return {"error": error}


# What staging got on 2026-12-29, after the 20 requests a day of a key without billing.
DAY_USED_UP = _google(
    {
        "@type": "type.googleapis.com/google.rpc.Help",
        "links": [{"description": GOOGLES_TEXT, "url": "https://ai.google.dev/gemini-api/docs/rate-limits"}],
    },
    _quota(DAY, "20"),
    _retry("27278s"),
)


async def _google_429(body, retry_after=None):
    """The error that google-genai's own code makes of a 429 answer with this body."""
    http, errors = pytest.importorskip("httpx2"), pytest.importorskip("google.genai.errors")
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = {} if retry_after is None else {"retry-after": retry_after}
    with pytest.raises(errors.APIError) as raised:
        await errors.APIError.raise_for_async_response(http.Response(429, content=content, headers=headers))
    return raised.value


def _openai_429(code, retry_after=None):
    """The same of OpenAI's library."""
    http, openai = pytest.importorskip("httpx2"), pytest.importorskip("openai")
    body = {"error": {"message": f"OPENAIS-OWN-TEXT about {POST}", "type": code, "param": None, "code": code}}
    headers = {} if retry_after is None else {"retry-after": retry_after}
    request = http.Request("POST", "https://api.openai.com/v1/chat/completions")
    answer = http.Response(429, json=body, headers=headers, request=request)
    return openai.AsyncOpenAI(api_key="sk-test")._make_status_error_from_response(answer)


@pytest.fixture
def clock(monkeypatch):
    """The analyzer's clock: it stands still until a test moves clock.now."""
    clock = SimpleNamespace(now=1000.0)
    stopped = SimpleNamespace(monotonic=lambda: clock.now)
    monkeypatch.setitem(HybridSentimentAnalyzer.analyze.__globals__, "time", stopped)
    return clock


NOTHING_SAID = (60, "")
DAY_IS_OVER = (3600, "the day's 20 requests of the Gemini key are used up")
NO_CREDIT = "the credit or the spending limit of the OpenAI account is used up"
ODD_DELAYS = ["", "s", "soon", "-5s", "0s", "nans", "infs", "1e999s", None, True, 0, [5], {"seconds": 5}]
ODD_VIOLATIONS = [None, "x", {}, [], [None, "x", 7], [{}], [{"quotaId": None}], [{"quotaId": "PerYear"}]]


class TestHowLongAProviderIsLeftAlone:
    """Gemini's key has 20 requests a day on staging, and OpenAI's account no credit. Google says in the
    body how long to wait (27,278 s), and only the header was read: every run asked both again."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "header", "expected"),
        [
            pytest.param(DAY_USED_UP, None, DAY_IS_OVER, id="the-day"),
            pytest.param([DAY_USED_UP], None, DAY_IS_OVER, id="the-day-in-a-list"),
            pytest.param(
                _google(_quota(MINUTE, "10"), _retry("27.5s")),
                None,
                (28, "the minute's 10 requests of the Gemini key are used up"),
                id="the-minute",
            ),
            pytest.param(
                _google(_retry("3s"), _quota(TOKENS, "250000")),
                None,
                (3, "the minute's 250000 tokens of the Gemini key are used up"),
                id="the-minutes-tokens",
            ),
            pytest.param(
                _google(_quota(MINUTE, "10"), _quota(DAY, "20"), _retry("40s"), _retry("27278s")),
                None,
                DAY_IS_OVER,
                id="the-longest-of-several",
            ),
            pytest.param(
                _google(_quota(DAY, f"20 {GOOGLES_TEXT}")),
                None,
                (60, "the day's requests of the Gemini key are used up"),
                id="a-limit-that-is-no-number",
            ),
            pytest.param(_google(_retry("27.5s")), "90", (90, ""), id="a-longer-header"),
            pytest.param(_google(_retry("27.5s")), "10", (28, ""), id="a-shorter-header"),
            pytest.param(_google(_retry("soon")), "41", (41, ""), id="only-the-header-is-usable"),
            pytest.param(_google(), "Thu, 31 Dec 2026 08:00:00 GMT", NOTHING_SAID, id="a-header-with-a-date"),
            pytest.param(_google(_retry("99999999999999999999s")), None, (3600, ""), id="for-ever"),
        ],
    )
    async def test_googles_answer(self, ai, clock, body, header, expected):
        ai(gemini=_gemini(error=await _google_429(body, header)))
        analyzer = _bare_analyzer()

        with pytest.raises(RateLimitError) as raised:
            await analyzer.analyze("test")

        assert (raised.value.retry_after, raised.value.used_up) == expected
        assert (analyzer.pause_left("gemini"), analyzer.pauses["gemini"].used_up) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            *[b"", b"<html>busy</html>", b"null", b"[]", b"7", b'"429"'],
            *[{}, [DAY_USED_UP, DAY_USED_UP], {"error": None}, {"error": "x"}, {"error": [DAY_USED_UP]}],
            *[{"error": {"code": 429, "details": details}} for details in (None, "x", {}, [None, "x", 7, {}])],
            *[_google(_retry(delay)) for delay in ODD_DELAYS],
            *[_google({**_quota(DAY, "20"), "violations": violations}) for violations in ODD_VIOLATIONS],
        ],
        ids=lambda body: (body if isinstance(body, bytes) else json.dumps(body).encode())[-60:].decode(),
    )
    async def test_an_answer_that_says_nothing_usable(self, ai, clock, body):
        """As before: a minute."""
        ai(gemini=_gemini(error=await _google_429(body)))

        with pytest.raises(RateLimitError) as raised:
            await _bare_analyzer().analyze("test")

        assert (raised.value.retry_after, raised.value.used_up) == NOTHING_SAID

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("code", "header", "expected"),
        [
            ("insufficient_quota", None, (3600, NO_CREDIT)),
            ("insufficient_quota", "1", (3600, NO_CREDIT)),
            ("rate_limit_exceeded", "20", (20, "")),
            ("rate_limit_exceeded", "86400", (3600, "")),
            ("rate_limit_exceeded", None, NOTHING_SAID),
            (None, None, NOTHING_SAID),
        ],
    )
    async def test_openais_answer(self, ai, clock, code, header, expected):
        openai = _openai(error=_openai_429(code, header))
        ai(openai=openai)
        analyzer = _bare_analyzer()

        for _ in range(2):  # the second time nothing is sent
            with pytest.raises(RateLimitError) as raised:
                await analyzer.analyze("test")
            assert (raised.value.api_name, raised.value.retry_after, raised.value.used_up) == ("openai", *expected)

        assert openai.chat.completions.create.await_count == 1

    @pytest.mark.asyncio
    async def test_the_log_says_it_in_our_own_words(self, ai, caplog):
        ai(
            gemini=_gemini(error=await _google_429(DAY_USED_UP)),
            openai=_openai(error=_openai_429("insufficient_quota")),
        )

        with caplog.at_level(logging.DEBUG), pytest.raises(RateLimitError) as raised:
            await _bare_analyzer().analyze(POST)

        assert "the day's 20 requests of the Gemini key are used up" in caplog.text
        assert NO_CREDIT in caplog.text
        for theirs in (SECRET, "OWN-TEXT", "FreeTier", "googleapis"):
            assert theirs not in caplog.text + str(raised.value)


class TestEachProviderHasAPauseOfItsOwn:
    """After one mention that no provider answered, the word list scored the rest of the batch, although
    Gemini would have answered the next one: only OpenAI was over its limit."""

    @pytest.mark.asyncio
    async def test_gemini_is_asked_while_openai_is_paused(self, ai, clock):
        gemini = _gemini(error=_gemini_error(500, "INTERNAL", "Internal error."))
        openai = _openai(error=_openai_429("insufficient_quota"))
        ai(gemini=gemini, openai=openai)
        analyzer = _bare_analyzer()
        with pytest.raises(RateLimitError) as raised:
            await analyzer.analyze("first")
        assert raised.value.api_name == "openai"
        assert analyzer.can_ask_ai()

        gemini.aio.models.generate_content.side_effect = None
        result = await analyzer.analyze("second")

        assert result.sources_used == ["gemini"]
        assert openai.chat.completions.create.await_count == 1

    @pytest.mark.asyncio
    async def test_a_paused_openai_is_told_as_if_it_had_refused(self, ai, clock):
        gemini, openai = _gemini(error=_gemini_error(500, "INTERNAL", "Internal error.")), _openai()
        ai(gemini=gemini, openai=openai)
        analyzer = _bare_analyzer()
        analyzer.pause("openai", 100, used_up="its credit")

        clock.now += 40
        with pytest.raises(RateLimitError) as raised:
            await analyzer.analyze("test")

        limit = raised.value
        assert (limit.api_name, limit.retry_after, limit.overloaded, limit.used_up) == (
            "openai",
            60,
            False,
            "its credit",
        )
        openai.chat.completions.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_each_one_is_asked_again_when_its_own_pause_is_over(self, ai, clock):
        gemini = _gemini(error=await _google_429(_google(_quota(MINUTE, "10"), _retry("30s"))))
        openai = _openai(error=_openai_429("rate_limit_exceeded", "50"))
        ai(gemini=gemini, openai=openai)
        analyzer = _bare_analyzer()

        asked, can_ask = [], []
        for clock.now in (1000, 1029, 1030, 1049, 1050):
            can_ask.append(analyzer.can_ask_ai())
            with pytest.raises(RateLimitError) as raised:
                await analyzer.analyze("test")
            assert raised.value.api_name == "gemini"  # as before, when both refuse
            asked.append((gemini.aio.models.generate_content.await_count, openai.chat.completions.create.await_count))

        assert asked == [(1, 1), (1, 1), (2, 1), (2, 1), (2, 2)]
        assert can_ask == [True, False, True, False, True]

    @pytest.mark.parametrize(
        ("configured", "paused", "expected"),
        [
            ("gemini openai", "", True),
            ("gemini openai", "gemini", True),
            ("gemini openai", "openai", True),
            ("gemini openai", "gemini openai", False),
            ("gemini", "openai", True),
            ("gemini", "gemini", False),
            ("openai", "gemini", True),
            ("openai", "openai", False),
            ("", "", False),
        ],
    )
    def test_whether_there_is_somebody_to_ask(self, ai, clock, configured, paused, expected):
        ai(**{name: MagicMock() for name in configured.split()})
        analyzer = _bare_analyzer()
        for name in paused.split():
            analyzer.pause(name, 1)

        assert analyzer.can_ask_ai() is expected
        clock.now += 1
        assert analyzer.can_ask_ai() is bool(configured)

"""
Tests for services/market_trends_service.py — MarketTrendsService

Covers:
- BUG-358: no client of its own; the trends request goes through services.ai_generator's
  generate_text (Gemini first, OpenAI fallback), with the prompts unchanged
- Gemini model (BUG-465): the request asks for services.ai_generator.GEMINI_MODEL, and
  get_health reports it
- get_trends: Gemini answer parsed, OpenAI fallback; no trends and an "unavailable" summary
  when no provider answers (R9-E: no invented sample trends)
- get_health: the shape the /market-trends/health route returns

The provider tests run the real AIGeneratorService with stand-in SDK clients, installed as
services.ai_generator.ai_generator (the service looks the singleton up on each use).
"""

import importlib
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import types

# ---------------------------------------------------------------------------
# 1. sys.modules stub isolation: no Gemini or OpenAI SDK and no keys while the module is
#    imported, so no module-level singleton builds a client.
# ---------------------------------------------------------------------------
_MOCKED = ["core.config", "google", "google.genai", "google.generativeai", "openai"]
_originals = {m: sys.modules.get(m) for m in _MOCKED}

_config_stub = ModuleType("core.config")
_config_stub.settings = SimpleNamespace(GEMINI_API_KEY=None, OPENAI_API_KEY=None)
sys.modules["core.config"] = _config_stub

for _m in ("google", "google.genai", "google.generativeai", "openai"):
    sys.modules[_m] = None  # Forces ImportError

# ---------------------------------------------------------------------------
# 2. Import module under test
# ---------------------------------------------------------------------------
from services.ai_generator import GEMINI_MODEL, OPENAI_MODEL
from services.market_trends_service import CATEGORIES, SOURCES, SYSTEM_PROMPT, MarketTrendsService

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

TRENDS_JSON = json.dumps(
    {
        "trends": [
            {
                "rank": 1,
                "name": "Insulated Tumbler",
                "category": "home",
                "price_range": "$30-$45",
                "trend_score": 90,
                "sentiment": "positive",
                "source": "TikTok",
                "reason": "Viral",
            }
        ],
        "ai_summary": "Drinkware is trending.",
    }
)


def _gemini(text=TRENDS_JSON, error=None):
    """A google-genai client stand-in: generate_content (what generate_text uses) answers `text`."""
    client = MagicMock(name="genai.Client")
    client.aio.models.generate_content = AsyncMock(return_value=MagicMock(text=text), side_effect=error)
    return client


def _openai(content=TRENDS_JSON, error=None):
    client = MagicMock(name="AsyncOpenAI")
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = content
    client.chat.completions.create = AsyncMock(return_value=response, side_effect=error)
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


EXPECTED_PROMPT = (
    "Generate 5 trending e-commerce products in the Home & Kitchen category trending on tiktok. "
    "Focus on products that are actually trending right now in late 2024/2025."
)


# ===========================================================================
# BUG-358 / BUG-465: one client, one model
# ===========================================================================


class TestRequests:
    @pytest.mark.asyncio
    async def test_gemini_gets_the_system_prompt_and_the_request_as_one_prompt(self, ai):
        gemini = _gemini()
        ai(gemini=gemini, openai=_openai())

        await MarketTrendsService().get_trends(category="home", source="tiktok", limit=5)

        gemini.aio.models.generate_content.assert_awaited_once_with(
            model=GEMINI_MODEL,
            contents=f"{SYSTEM_PROMPT}\n\n---\n\n{EXPECTED_PROMPT}",
            # Room for 50 trends, the most the route takes (BUG-710), and a minute (BUG-1110).
            config=types.GenerateContentConfig(
                max_output_tokens=16_384,
                thinking_config=types.ThinkingConfig(thinking_level="low"),
                http_options=types.HttpOptions(timeout=60_000),
            ),
        )

    @pytest.mark.asyncio
    async def test_openai_fallback_gets_the_same_prompts_and_limits(self, ai):
        openai = _openai()
        ai(gemini=_gemini(error=RuntimeError("404 model not found")), openai=openai)

        await MarketTrendsService().get_trends(category="home", source="tiktok", limit=5)

        openai.chat.completions.create.assert_awaited_once_with(
            model=OPENAI_MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": EXPECTED_PROMPT}],
            reasoning_effort="none",
            temperature=0.7,
            max_completion_tokens=1500,
        )


class TestNoClientOfItsOwn:
    def test_builds_no_client_even_with_keys_and_sdks(self, monkeypatch):
        genai = MagicMock(name="google.genai")
        openai = MagicMock(name="openai")
        monkeypatch.setitem(sys.modules, "google", MagicMock(genai=genai))
        monkeypatch.setitem(sys.modules, "google.genai", genai)
        monkeypatch.setitem(sys.modules, "openai", openai)
        module = sys.modules[MarketTrendsService.__module__]
        monkeypatch.setattr(
            module, "settings", SimpleNamespace(GEMINI_API_KEY="key", OPENAI_API_KEY="sk-key"), raising=False
        )

        svc = MarketTrendsService()

        genai.Client.assert_not_called()
        openai.AsyncOpenAI.assert_not_called()
        assert not {"gemini_client", "openai_client"} & set(vars(svc))


# ===========================================================================
# get_trends
# ===========================================================================


class TestGetTrends:
    @pytest.mark.asyncio
    async def test_gemini_answer_is_parsed(self, ai):
        ai(gemini=_gemini(text=f"```json\n{TRENDS_JSON}\n```"))

        result = await MarketTrendsService().get_trends(limit=5)

        assert result["ai_provider"] == "gemini"
        assert result["trends"][0]["name"] == "Insulated Tumbler"
        assert result["ai_summary"] == "Drinkware is trending."

    @pytest.mark.asyncio
    async def test_gemini_failure_falls_back_to_openai(self, ai):
        ai(gemini=_gemini(error=RuntimeError("404 model not found")), openai=_openai())

        result = await MarketTrendsService().get_trends()

        assert result["ai_provider"] == "openai"
        assert result["trends"][0]["name"] == "Insulated Tumbler"

    # R9-E (2026-12-16): these four asserted the old behaviour, ten hard-coded products
    # presented as "currently trending ... based on social media activity". With no model
    # answer there is no analysis: no trends, and a summary that says so.
    @pytest.mark.asyncio
    async def test_no_provider_answer_gives_no_trends(self, ai):
        ai(gemini=_gemini(error=RuntimeError("404 model not found")))

        result = await MarketTrendsService().get_trends(limit=3)

        _assert_unavailable(result)

    @pytest.mark.asyncio
    async def test_both_providers_failing_gives_no_trends(self, ai):
        ai(gemini=_gemini(error=RuntimeError("500")), openai=_openai(error=RuntimeError("429")))

        result = await MarketTrendsService().get_trends(category="beauty")

        _assert_unavailable(result, category="beauty")

    @pytest.mark.asyncio
    async def test_unparseable_answer_gives_no_trends(self, ai):
        ai(gemini=_gemini(text="Sorry, here are some trends: tumblers."))

        result = await MarketTrendsService().get_trends(limit=2)

        _assert_unavailable(result)

    @pytest.mark.asyncio
    async def test_no_ai_configured_gives_no_trends_without_a_request(self, ai):
        result = await MarketTrendsService().get_trends(limit=4)

        _assert_unavailable(result)

    @pytest.mark.asyncio
    async def test_unparseable_answer_logs_the_error_type_not_the_answer(self, ai, caplog):
        ai(gemini=_gemini(text="secret-ish model text that is not JSON"))

        with caplog.at_level("ERROR", logger="services.market_trends_service"):
            await MarketTrendsService().get_trends()

        logged = " ".join(r.getMessage() for r in caplog.records)
        assert "JSONDecodeError" in logged
        assert "secret-ish" not in logged


def _assert_unavailable(result, category=None):
    """The unavailable answer: no trends, a summary that says so and names no source."""
    assert result["trends"] == []
    assert result["ai_provider"] == "none"
    assert result["category"] == category
    assert result["source"] is None
    summary = result["ai_summary"]
    assert summary == "Market trend analysis is unavailable right now, so no trends are shown. Please try again later."
    for claim in ("social media", "e-commerce data", "currently trending"):
        assert claim not in summary
    assert result["generated_at"]


# ===========================================================================
# get_health
# ===========================================================================


class TestGetHealth:
    def test_shape_and_values(self, ai):
        ai(gemini=_gemini(), openai=_openai())

        assert MarketTrendsService().get_health() == {
            "status": "healthy",
            "service": "market_trends",
            "gemini_configured": True,
            "openai_configured": True,
            "primary_provider": "gemini",
            "available_providers": ["gemini", "openai"],
            "gemini_model": GEMINI_MODEL,
            "openai_model": OPENAI_MODEL,
            "categories_count": len(CATEGORIES),
            "sources_count": len(SOURCES),
        }

    def test_degraded_without_providers(self, ai):
        health = MarketTrendsService().get_health()

        assert (health["status"], health["service"], health["gemini_model"]) == ("degraded", "market_trends", None)

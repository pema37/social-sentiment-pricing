"""
Tests for services/ai_support_service.py — AISupportService

Covers:
- Module-level constants: SYSTEM_PROMPT, TOPIC_CONTEXT, TOPIC_ACTIONS, etc.
- is_available / get_available_providers: services.ai_generator's providers
- _detect_topic: market_insights, analytics, payments, pricing, general
- _fallback_response: structure
- the Gemini request: the conversation as one prompt (Instructions/User/Assistant lines), what the
  answer may hold and the thinking level (BUG-710)
- the OpenAI fallback: the conversation as chat messages, max_tokens 500, temperature 0.7
- BUG-710: an answer without text or cut off at its limit, and who pays when OpenAI is asked after it
- BUG-1042: one error line for Sentry when no provider is left to answer
- chat: gemini success, gemini fail → openai fallback, both fail, no providers,
  topic context injection, conversation history trimming
- get_topics: returns topics structure
- get_health: healthy, degraded (providers and models are ai_generator's)
- Gemini model (BUG-465): the chat asks for services.ai_generator.GEMINI_MODEL
- BUG-358: no client of its own; every request goes through services/ai_generator.py

The provider tests run the real AIGeneratorService with stand-in SDK clients, installed as
services.ai_generator.ai_generator (the service looks the singleton up on each use).
"""

import importlib
import logging
import os
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import types

# ---------------------------------------------------------------------------
# 1. sys.modules stub isolation
# ---------------------------------------------------------------------------
_MOCKED = [
    "db.session",
    "core.logging",
    "core.config",
    "google",
    "google.genai",
    "google.generativeai",
    "openai",
]
_originals = {m: sys.modules.get(m) for m in _MOCKED}

# Ensure db.session / core.logging stubs
for _m in ("db.session", "core.logging"):
    if _m not in sys.modules:
        sys.modules[_m] = MagicMock()

# Compute real filesystem paths
_backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if "services" not in sys.modules:
    _svc = ModuleType("services")
    _svc.__path__ = [os.path.join(_backend_dir, "services")]
    _svc.__package__ = "services"
    sys.modules["services"] = _svc

# Stub core.config with settings
_config_stub = ModuleType("core.config")
_fake_settings = MagicMock()
_fake_settings.GEMINI_API_KEY = None
_fake_settings.OPENAI_API_KEY = None
_config_stub.settings = _fake_settings
sys.modules["core.config"] = _config_stub

if "core" not in sys.modules:
    _core = ModuleType("core")
    _core.__path__ = [os.path.join(_backend_dir, "core")]
    sys.modules["core"] = _core

# No Gemini or OpenAI SDK while the modules are imported: no singleton builds a client.
for _m in ("google", "google.genai", "google.generativeai", "openai"):
    sys.modules[_m] = None  # Forces ImportError

# ---------------------------------------------------------------------------
# 2. Import module under test
# ---------------------------------------------------------------------------
from schemas.ai_support import ChatMessageSchema
from services.ai_generator import GEMINI_MODEL, OPENAI_MODEL
from services.ai_support_service import (
    DEFAULT_GREETING,
    SUGGESTED_QUESTIONS,
    SYSTEM_PROMPT,
    TOPIC_ACTIONS,
    TOPIC_CONTEXT,
    TOPIC_SUGGESTIONS,
    AISupportService,
)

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

APOLOGY = "I apologize, but I'm having trouble right now. Please try again."
CUT_OFF_NOTE = "\n\n(This answer was cut off because it got too long. Ask me to go on, or ask about one part of it.)"


def _gemini(text="Hello from Gemini!", error=None, finish_reason="STOP"):
    """A google-genai client stand-in: aio.models.generate_content answers `text`."""
    client = MagicMock(name="genai.Client")
    answer = SimpleNamespace(text=text, candidates=[types.Candidate(finish_reason=finish_reason)])
    client.aio.models.generate_content = AsyncMock(return_value=answer, side_effect=error)
    return client


def _openai(content="OpenAI response", error=None, finish_reason="stop"):
    client = MagicMock(name="AsyncOpenAI")
    response = MagicMock()
    response.choices = [MagicMock(finish_reason=finish_reason)]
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


def _gemini_prompt(gemini) -> str:
    return gemini.aio.models.generate_content.await_args.kwargs["contents"]


def _openai_messages(openai) -> list[dict]:
    return openai.chat.completions.create.await_args.kwargs["messages"]


# ===========================================================================
# Module Constants Tests
# ===========================================================================


class TestModuleConstants:
    def test_system_prompt_not_empty(self):
        assert len(SYSTEM_PROMPT) > 100


class TestSystemPromptClaimsOnlyWhatExists:
    """2026-12-16 (review finding A8): the prompt told merchants they could "Accept cryptocurrency
    payments via MNEE tokens" and that sentiment covers Twitter, Reddit and TikTok. Reddit is the
    only social collector (services/ingestion/reddit_service.py); MNEE pays an ActualPrice plan for
    website sign-ups only (api/v1/routes/payments/subscription.py, Ethereum; BSV answers 400), and
    Shopify merchants are billed through Shopify Billing."""

    def test_no_customer_crypto_payments_are_promised(self):
        assert "Accept cryptocurrency payments" not in SYSTEM_PROMPT
        assert "not a way for a store to accept cryptocurrency" in SYSTEM_PROMPT

    def test_social_sources_are_reddit_only(self):
        assert "Twitter, Reddit, TikTok" not in SYSTEM_PROMPT
        assert "Reddit is the only social media source" in SYSTEM_PROMPT

    def test_bsv_is_not_offered(self):
        assert "BSV" not in SYSTEM_PROMPT

    def test_billing_names_shopify_and_mnee_for_website_sign_ups(self):
        assert "pay their ActualPrice plan through Shopify" in SYSTEM_PROMPT
        assert "can pay their plan with MNEE tokens on Ethereum" in SYSTEM_PROMPT

    def test_no_real_time_competitor_claim(self):
        assert "in real-time" not in SYSTEM_PROMPT

    def test_how_often_a_competitors_page_is_read(self):
        """BUG-1146: it said "on a schedule" while no job read one."""
        assert "Each linked page is read once a day (not in real time)" in SYSTEM_PROMPT
        assert "a price that could not be read for 7 days is left out of recommendations" in SYSTEM_PROMPT

    def test_the_recommendations_are_not_said_to_come_from_ai(self):
        """BUG-1146: their price comes from a pricing rule, or from a competitor's price."""
        assert "AI suggests optimal prices" not in SYSTEM_PROMPT
        assert "from the merchant's own pricing rules" in SYSTEM_PROMPT

    def test_the_payments_topic_offers_only_plan_billing(self):
        """2026-12-16 follow-up: the payments topic still said "Ethereum/BSV", offered "Check MNEE
        Balance" and suggested "How do I accept MNEE payments?" (no store can accept MNEE)."""
        assert "BSV" not in TOPIC_CONTEXT["payments"]
        assert "takes no payments from a store's customers" in TOPIC_CONTEXT["payments"]
        assert "Check MNEE Balance" not in TOPIC_ACTIONS["payments"]
        assert "How do I accept MNEE payments?" not in SUGGESTED_QUESTIONS
        [payments] = [t for t in TOPIC_SUGGESTIONS if t["id"] == "payments"]
        assert payments["description"] == "Plans & billing"

    def test_the_rest_of_the_prompt_is_kept(self):
        for kept in (
            "You are the AI Support Assistant for ActualPrice",
            "For billing issues, suggest support@getactualprice.com",
            "Sentiment scores: -1.0 (negative) to +1.0 (positive)",
            "Products can be imported via CSV or Shopify/WooCommerce",
        ):
            assert kept in SYSTEM_PROMPT

    def test_topic_context_keys(self):
        assert set(TOPIC_CONTEXT.keys()) == {"market_insights", "analytics", "payments", "pricing", "general"}

    def test_topic_actions_keys(self):
        assert set(TOPIC_ACTIONS.keys()) == {"market_insights", "analytics", "payments", "pricing", "general"}
        for actions in TOPIC_ACTIONS.values():
            assert isinstance(actions, list)
            assert len(actions) > 0

    def test_topic_suggestions_structure(self):
        assert len(TOPIC_SUGGESTIONS) == 5
        for ts in TOPIC_SUGGESTIONS:
            assert "id" in ts
            assert "label" in ts
            assert "description" in ts

    def test_default_greeting(self):
        assert "ActualPrice" in DEFAULT_GREETING

    def test_suggested_questions(self):
        assert len(SUGGESTED_QUESTIONS) >= 3
        for q in SUGGESTED_QUESTIONS:
            assert isinstance(q, str)
            assert q.endswith("?")


# ===========================================================================
# Providers: services.ai_generator's
# ===========================================================================


class TestIsAvailable:
    def test_no_providers(self, ai):
        assert AISupportService().is_available() is False

    def test_gemini_only(self, ai):
        ai(gemini=_gemini())
        assert AISupportService().is_available() is True

    def test_openai_only(self, ai):
        ai(openai=_openai())
        assert AISupportService().is_available() is True

    def test_both_providers(self, ai):
        ai(gemini=_gemini(), openai=_openai())
        assert AISupportService().is_available() is True


class TestGetAvailableProviders:
    def test_no_providers(self, ai):
        assert AISupportService().get_available_providers() == []

    def test_gemini_only(self, ai):
        ai(gemini=_gemini())
        assert AISupportService().get_available_providers() == ["gemini"]

    def test_openai_only(self, ai):
        ai(openai=_openai())
        assert AISupportService().get_available_providers() == ["openai"]

    def test_both(self, ai):
        ai(gemini=_gemini(), openai=_openai())
        assert AISupportService().get_available_providers() == ["gemini", "openai"]


class TestDetectTopic:
    def test_market_insights_sentiment(self):
        assert AISupportService()._detect_topic("What's the sentiment for my product?") == "market_insights"

    def test_market_insights_twitter(self):
        assert AISupportService()._detect_topic("Check twitter trends") == "market_insights"

    def test_market_insights_reddit(self):
        assert AISupportService()._detect_topic("reddit mentions") == "market_insights"

    def test_analytics(self):
        assert AISupportService()._detect_topic("Show me the dashboard metrics") == "analytics"

    def test_analytics_chart(self):
        assert AISupportService()._detect_topic("Can I see a chart of sales?") == "analytics"

    def test_payments_mnee(self):
        assert AISupportService()._detect_topic("How do MNEE payments work?") == "payments"

    def test_payments_wallet(self):
        assert AISupportService()._detect_topic("Connect my wallet") == "payments"

    @pytest.mark.parametrize(
        "question",
        [
            "How do I pay for my ActualPrice plan?",  # one of SUGGESTED_QUESTIONS; it holds "price"
            "Where is my invoice?",
            "How does ActualPrice billing work?",
            "Can I cancel my subscription?",
        ],
    )
    def test_a_question_about_the_plan_is_about_payments(self, question):
        assert AISupportService()._detect_topic(question) == "payments"

    def test_what_shoppers_pay_is_not_about_the_plan(self):
        assert AISupportService()._detect_topic("What price would shoppers pay for this serum?") == "pricing"

    def test_payments_crypto(self):
        assert AISupportService()._detect_topic("crypto token balance") == "payments"

    def test_pricing(self):
        assert AISupportService()._detect_topic("What price should I set?") == "pricing"

    def test_pricing_competitor(self):
        assert AISupportService()._detect_topic("Track competitor prices") == "pricing"

    def test_general(self):
        assert AISupportService()._detect_topic("Hello how are you?") == "general"

    def test_case_insensitive(self):
        assert AISupportService()._detect_topic("SENTIMENT ANALYSIS") == "market_insights"


class TestFallbackResponse:
    def test_structure(self):
        result = AISupportService()._fallback_response("Something went wrong")
        assert result["message"] == "Something went wrong"
        assert result["topic_detected"] == "general"
        assert result["ai_provider"] == "none"
        assert isinstance(result["suggested_actions"], list)


# ===========================================================================
# The requests: unchanged prompts, sent through services/ai_generator.py
# ===========================================================================


class TestGeminiRequest:
    @pytest.mark.asyncio
    async def test_the_conversation_goes_as_one_prompt_with_a_time_limit(self, ai):
        gemini = _gemini()
        ai(gemini=gemini)

        await AISupportService().chat("Hi there")

        kwargs = gemini.aio.models.generate_content.await_args.kwargs
        config = kwargs.pop("config")
        assert kwargs == {
            "model": GEMINI_MODEL,
            "contents": f"Instructions: {SYSTEM_PROMPT}\n\nUser: Hi there\n\nAssistant:",
        }
        assert (config.max_output_tokens, config.thinking_config.thinking_level) == (4096, types.ThinkingLevel.LOW)
        assert config.http_options.timeout == 60_000  # OpenAI is asked next (BUG-1110)

    @pytest.mark.asyncio
    async def test_history_and_topic_lines(self, ai):
        gemini = _gemini()
        ai(gemini=gemini)
        history = [{"role": "user", "content": "Q1"}, {"role": "assistant", "content": "A1"}]

        await AISupportService().chat("Q2", conversation_history=history, topic="payments")

        assert _gemini_prompt(gemini) == "\n\n".join(
            [
                f"Instructions: {SYSTEM_PROMPT}",
                "User: Q1",
                "Assistant: A1",
                "User: Q2",
                f"Instructions: Context: User selected 'payments' topic. {TOPIC_CONTEXT['payments']}",
                "Assistant:",
            ]
        )


class TestOpenAIFallbackRequest:
    @pytest.mark.asyncio
    async def test_the_conversation_goes_as_chat_messages(self, ai):
        openai = _openai()
        ai(gemini=_gemini(error=RuntimeError("Gemini down")), openai=openai)
        history = [{"role": "user", "content": "Q1"}, {"role": "assistant", "content": "A1"}]

        await AISupportService().chat("Q2", conversation_history=history, topic="pricing")

        openai.chat.completions.create.assert_awaited_once_with(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "Q1"},
                {"role": "assistant", "content": "A1"},
                {"role": "user", "content": "Q2"},
                {"role": "system", "content": f"Context: User selected 'pricing' topic. {TOPIC_CONTEXT['pricing']}"},
            ],
            reasoning_effort="none",
            temperature=0.7,
            max_completion_tokens=500,
        )


class TestChat:
    @pytest.mark.asyncio
    async def test_no_providers_returns_fallback(self, ai):
        result = await AISupportService().chat("Hello")
        assert result["ai_provider"] == "none"
        assert "trouble connecting" in result["message"]

    @pytest.mark.asyncio
    async def test_gemini_success(self, ai):
        openai = _openai()
        ai(gemini=_gemini(text="Gemini says hi!"), openai=openai)

        result = await AISupportService().chat("Tell me about pricing")

        assert result["message"] == "Gemini says hi!"
        assert result["ai_provider"] == "gemini"
        assert result["topic_detected"] == "pricing"
        openai.chat.completions.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_gemini_fails_openai_fallback(self, ai):
        ai(gemini=_gemini(error=RuntimeError("Gemini down")), openai=_openai(content="OpenAI fallback response"))

        result = await AISupportService().chat("Help with payments")

        assert result["message"] == "OpenAI fallback response"
        assert result["ai_provider"] == "openai"

    @pytest.mark.asyncio
    async def test_gemini_without_text_falls_back_to_openai(self, ai):
        ai(gemini=_gemini(text=None), openai=_openai(content="OpenAI answer"))

        result = await AISupportService().chat("Hello")

        assert (result["message"], result["ai_provider"]) == ("OpenAI answer", "openai")

    @pytest.mark.asyncio
    async def test_both_fail_returns_fallback(self, ai):
        ai(gemini=_gemini(error=RuntimeError("Gemini down")), openai=_openai(error=RuntimeError("OpenAI down")))

        result = await AISupportService().chat("Hello")

        assert result["ai_provider"] == "none"
        assert result["message"] == APOLOGY

    @pytest.mark.asyncio
    async def test_gemini_fails_without_openai_returns_fallback(self, ai):
        ai(gemini=_gemini(error=RuntimeError("Gemini down")))

        result = await AISupportService().chat("Hello")

        assert (result["message"], result["ai_provider"]) == (APOLOGY, "none")

    @pytest.mark.asyncio
    async def test_openai_only_no_gemini(self, ai):
        ai(openai=_openai(content="OpenAI direct"))

        result = await AISupportService().chat("Hello")

        assert result["ai_provider"] == "openai"
        assert result["message"] == "OpenAI direct"

    @pytest.mark.asyncio
    async def test_topic_context_injected(self, ai):
        gemini = _gemini(text="Response")
        ai(gemini=gemini)

        await AISupportService().chat("Help", topic="payments")

        prompt = _gemini_prompt(gemini)
        assert prompt.count("Instructions: ") == 2  # SYSTEM_PROMPT + topic context
        assert "Instructions: Context: User selected 'payments' topic." in prompt

    @pytest.mark.asyncio
    async def test_conversation_history_included(self, ai):
        openai = _openai(content="Response")
        ai(openai=openai)
        history = [
            {"role": "user", "content": "Previous question"},
            {"role": "assistant", "content": "Previous answer"},
        ]

        await AISupportService().chat("Follow up", conversation_history=history)

        user_messages = [m for m in _openai_messages(openai) if m["role"] == "user"]
        assert [m["content"] for m in user_messages] == ["Previous question", "Follow up"]

    @pytest.mark.asyncio
    async def test_conversation_history_trimmed_to_20(self, ai):
        openai = _openai(content="Response")
        ai(openai=openai)
        history = [{"role": "user", "content": f"Msg {i}"} for i in range(30)]

        await AISupportService().chat("Latest", conversation_history=history)

        # 1 system + the last 20 of the history + 1 current user message
        user_messages = [m["content"] for m in _openai_messages(openai) if m["role"] == "user"]
        assert user_messages == [f"Msg {i}" for i in range(10, 30)] + ["Latest"]

    @pytest.mark.asyncio
    async def test_suggested_actions_in_response(self, ai):
        ai(gemini=_gemini(text="Here's your pricing info"))

        result = await AISupportService().chat("pricing recommendations")

        assert result["suggested_actions"] == TOPIC_ACTIONS["pricing"]


class TestAnAnswerThatIsNotWhole:
    """BUG-710: the answer has a limit now, and a user can ask for a text of any length."""

    @pytest.mark.asyncio
    async def test_a_cut_off_answer_says_so(self, ai):
        openai = _openai()
        ai(gemini=_gemini(text="Step 1: open", finish_reason="MAX_TOKENS"), openai=openai)

        result = await AISupportService().chat("Explain every page at length")

        assert (result["message"], result["ai_provider"]) == ("Step 1: open" + CUT_OFF_NOTE, "gemini")
        openai.chat.completions.create.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("finish_reason", ["MAX_TOKENS", "STOP"])
    async def test_the_user_can_ask_it_to_go_on(self, ai, finish_reason):
        """The page sends the answer back as history, and the schema refuses a text that is too long."""
        ai(gemini=_gemini(text="a word " * 2_000, finish_reason=finish_reason))

        result = await AISupportService().chat("Explain every page at length")

        assert result["message"].endswith(CUT_OFF_NOTE)
        ChatMessageSchema(role="assistant", content=result["message"])

    @pytest.mark.asyncio
    async def test_an_answer_that_just_fits_stays_whole(self, ai):
        ai(gemini=_gemini(text="x" * 5_000))

        assert (await AISupportService().chat("Explain every page at length"))["message"] == "x" * 5_000

    @pytest.mark.asyncio
    async def test_openais_cut_off_answer_says_so_too(self, ai):
        ai(openai=_openai(content="Step 1: open", finish_reason="length"))

        assert (await AISupportService().chat("Hi"))["message"] == "Step 1: open" + CUT_OFF_NOTE

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", [None, "", " \n"])
    async def test_no_text_from_either_provider_gives_the_apology(self, ai, text):
        """The schema refuses a message without text too: an empty answer broke the rest of the chat."""
        ai(gemini=_gemini(text=text), openai=_openai(content=text))

        result = await AISupportService().chat("Hello")

        assert (result["message"], result["ai_provider"]) == (APOLOGY, "none")


class TestTheSecondCall:
    """BUG-710: OpenAI after an answer of Gemini's that was billed is a second call of the user's budget."""

    @pytest.fixture
    def budget(self, monkeypatch):
        state = SimpleNamespace(left=5, asked=0)

        def one_more_ai_call():
            state.asked += 1
            state.left -= 1
            return state.left >= 0

        names = vars(importlib.import_module("services.ai_generator"))
        monkeypatch.setitem(names, "one_more_ai_call", one_more_ai_call)
        return state

    @pytest.mark.asyncio
    async def test_it_is_counted(self, ai, budget):
        ai(gemini=_gemini(text=None), openai=_openai(content="OpenAI answer"))

        assert (await AISupportService().chat("Hello"))["message"] == "OpenAI answer"
        assert budget.asked == 1

    @pytest.mark.asyncio
    async def test_it_is_not_made_when_the_budget_is_spent(self, ai, budget):
        budget.left = 0
        openai = _openai()
        ai(gemini=_gemini(text=None), openai=openai)

        result = await AISupportService().chat("Hello")

        assert (result["message"], result["ai_provider"]) == (APOLOGY, "none")
        openai.chat.completions.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_request_without_an_answer_needs_none(self, ai, budget):
        budget.left = 0
        ai(gemini=_gemini(error=RuntimeError("503")), openai=_openai(content="OpenAI answer"))

        assert (await AISupportService().chat("Hello"))["message"] == "OpenAI answer"
        assert budget.asked == 0


class TestNoProviderIsLeft:
    """BUG-1042: the user reads an apology; only a line of level error reaches Sentry."""

    @pytest.fixture(autouse=True)
    def _no_line_yet(self, monkeypatch):
        names = vars(importlib.import_module("services.ai_generator"))
        monkeypatch.setitem(names, "_no_provider_left_logged", {})

    @pytest.mark.asyncio
    async def test_one_error_line_when_gemini_fails_and_there_is_no_openai(self, ai, caplog):
        ai(gemini=_gemini(error=RuntimeError("quotes the conversation")))

        for _message in range(3):
            assert (await AISupportService().chat("Hello"))["message"] == APOLOGY

        errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
        assert errors == ["No AI provider is left to answer: purpose=support.chat error=RuntimeError"]


class TestGetTopics:
    def test_returns_structure(self):
        result = AISupportService().get_topics()
        assert "topics" in result
        assert "default_greeting" in result
        assert "suggested_questions" in result
        assert len(result["topics"]) == 5


class TestGetHealth:
    def test_healthy_with_both(self, ai):
        ai(gemini=_gemini(), openai=_openai())

        result = AISupportService().get_health()

        assert result == {
            "status": "healthy",
            "service": "ai_support",
            "gemini_configured": True,
            "openai_configured": True,
            "primary_provider": "gemini",
            "available_providers": ["gemini", "openai"],
            "gemini_model": GEMINI_MODEL,
            "openai_model": OPENAI_MODEL,
            "features": [
                "contextual_responses",
                "conversation_history",
                "topic_detection",
                "suggested_actions",
                "gemini_primary",
                "openai_fallback",
            ],
        }

    def test_healthy_gemini_only(self, ai):
        ai(gemini=_gemini())

        result = AISupportService().get_health()

        assert result["status"] == "healthy"
        assert result["gemini_model"] == GEMINI_MODEL
        assert result["openai_model"] is None

    def test_degraded_no_providers(self, ai):
        result = AISupportService().get_health()

        assert result["status"] == "degraded"
        assert result["service"] == "ai_support"
        assert result["gemini_configured"] is False
        assert result["openai_configured"] is False
        assert result["primary_provider"] == "none"


# ===========================================================================
# BUG-465: the Gemini model is services.ai_generator.GEMINI_MODEL
# BUG-358: no client of its own
# ===========================================================================


class TestGeminiModel:
    """gemini-2.0-flash-exp, gemini-2.0-flash and gemini-pro are gone; the chat asks for GEMINI_MODEL."""

    @pytest.mark.asyncio
    async def test_chat_requests_ask_for_it(self, ai):
        gemini = _gemini()
        ai(gemini=gemini)

        await AISupportService().chat("Hi")

        assert gemini.aio.models.generate_content.await_args.kwargs["model"] == GEMINI_MODEL
        assert AISupportService().get_health()["gemini_model"] == GEMINI_MODEL


class TestNoClientOfItsOwn:
    def test_builds_no_client_even_with_keys_and_sdks(self, monkeypatch):
        genai = MagicMock(name="google.genai")
        openai = MagicMock(name="openai")
        monkeypatch.setitem(sys.modules, "google", MagicMock(genai=genai))
        monkeypatch.setitem(sys.modules, "google.genai", genai)
        monkeypatch.setitem(sys.modules, "openai", openai)
        module = sys.modules[AISupportService.__module__]
        monkeypatch.setattr(
            module, "settings", SimpleNamespace(GEMINI_API_KEY="key", OPENAI_API_KEY="sk-key"), raising=False
        )

        svc = AISupportService()

        genai.Client.assert_not_called()
        openai.AsyncOpenAI.assert_not_called()
        assert not {"gemini_client", "openai_client"} & set(vars(svc))

    @pytest.mark.asyncio
    async def test_legacy_sdk_gemini_is_not_asked_and_openai_answers(self, ai):
        """The chat's Gemini request needs the google-genai SDK (generate_content_with_config). With only the
        deprecated google.generativeai client (not in requirements.txt) the chat goes to OpenAI."""
        legacy = MagicMock(name="GenerativeModel")
        ai(gemini=legacy, openai=_openai(content="OpenAI answer"), new_api=False)

        result = await AISupportService().chat("Hello")

        assert (result["message"], result["ai_provider"]) == ("OpenAI answer", "openai")
        legacy.generate_content.assert_not_called()

# backend/services/ai_support_service.py
"""
AI Support Chat service with Google Gemini (primary) + OpenAI fallback.

Both providers are services/ai_generator.py's clients, the app's one AI entry point
(BUG-358): this module builds none and sends no request itself.
"""

import logging

from services.ai_generator import (
    GEMINI_TEXT_SECONDS,
    UnusableAnswerError,
    gemini_text_config,
    hit_output_limit,
    log_no_provider_left,
    openai_may_follow,
)

logger = logging.getLogger(__name__)

# What Gemini may write for one answer, in tokens, its thinking included (BUG-710): eight times what
# OpenAI gets. A user can ask for a text of any length, so this one can be reached.
GEMINI_MAX_OUTPUT_TOKENS = 4096

# Added to an answer that was cut off at the limit.
CUT_OFF_NOTE = "\n\n(This answer was cut off because it got too long. Ask me to go on, or ask about one part of it.)"
# The page sends the answer back with the next message, and schemas/ai_support.py refuses a longer text there.
HISTORY_TEXT_MAX_LENGTH = 5000


def _ai():
    """services.ai_generator's singleton, looked up on each use (tests swap it)."""
    from services.ai_generator import ai_generator

    return ai_generator


SYSTEM_PROMPT = """You are the AI Support Assistant for ActualPrice, an AI-powered pricing optimization platform for e-commerce merchants.

## About ActualPrice
ActualPrice helps Shopify and WooCommerce merchants optimize their product pricing using:
- **AI Sentiment Analysis**: Analyzes Reddit posts that mention a merchant's products to understand customer perception (Reddit is the only social media source today: there is no Twitter/X or TikTok data)
- **Competitor Price Intelligence**: Compares a merchant's prices with those of the competitor products they linked. Each linked page is read once a day (not in real time), unless the shop's robots.txt forbids it, and when the merchant presses "Refresh price" on the linked product, where today's price can be typed in too; after five failures in a row a page is tried once a week. The linked product says when its page could not be read, and a price that could not be read for 7 days is left out of recommendations
- **Price Recommendations**: Suggested prices from the merchant's own pricing rules, which can react to sentiment, mentions, viral posts and competitor prices, or, when no rule matches, from a competitor's price. The Price Suggestion on a product's page is another one: it comes from the product's average sentiment and the linked competitors' prices

## Billing
- Merchants who use ActualPrice inside their Shopify admin pay their ActualPrice plan through Shopify: the charge appears on their Shopify bill
- Merchants who signed up on the ActualPrice website can pay their plan with MNEE tokens on Ethereum
- ActualPrice does not process payments from a merchant's customers: it is not a way for a store to accept cryptocurrency

## Your Role
Help users with:
1. **Market Insights**: Sentiment analysis, what scores mean
2. **Analytics Support**: Dashboard data, trends, reports
3. **Billing Support**: ActualPrice plans, Shopify billing, MNEE plan payments for website sign-ups
4. **Pricing Strategy**: Price recommendations, pricing rules
5. **Technical Help**: Connecting stores, adding products

## Guidelines
- Be friendly, professional, and concise
- Use bullet points for lists when helpful
- For billing issues, suggest support@getactualprice.com
- Do not promise features this prompt does not describe; if unsure whether something exists, say so and suggest support@getactualprice.com

## Key Features
- Sentiment scores: -1.0 (negative) to +1.0 (positive)
- Price recommendations include confidence scores and reasoning
- Products can be imported via CSV or Shopify/WooCommerce"""


TOPIC_CONTEXT = {
    "market_insights": "Focus on sentiment analysis, social media monitoring, and market trends.",
    "analytics": "Focus on dashboard metrics, reports, charts, and data interpretation.",
    "payments": (
        "Focus on ActualPrice plans and billing: merchants who use the app inside their Shopify admin "
        "pay through Shopify; website sign-ups can pay their plan with MNEE on Ethereum. "
        "ActualPrice takes no payments from a store's customers."
    ),
    "pricing": "Focus on price recommendations, pricing rules, competitor tracking.",
    "general": "Provide general platform help and guidance.",
}

TOPIC_ACTIONS = {
    "market_insights": ["View Sentiment Dashboard", "Check Trending Products", "Analyze Competitor Sentiment"],
    "analytics": ["View Dashboard", "Export Report", "Set Up Alerts"],
    "payments": ["View Billing", "Compare Plans", "Contact Support"],
    "pricing": ["View Price Recommendations", "Configure Pricing Rules", "Compare Competitor Prices"],
    "general": ["Explore Dashboard", "Add a Product", "Connect Your Store"],
}

TOPIC_SUGGESTIONS = [
    {"id": "market_insights", "label": "📊 Market Insights", "description": "Sentiment analysis & trends"},
    {"id": "analytics", "label": "📈 Analytics Help", "description": "Understanding your data"},
    {"id": "payments", "label": "💳 Billing Support", "description": "Plans & billing"},
    {"id": "pricing", "label": "💰 Pricing Strategy", "description": "Price recommendations"},
    {"id": "general", "label": "❓ General Help", "description": "Getting started & more"},
]

# What makes a question one about paying for ActualPrice. Before "pricing" in _detect_topic: the
# app's own name holds the word "price".
_PAYMENT_WORDS = (
    "mnee",
    "payment",
    "wallet",
    "token",
    "ethereum",
    "crypto",
    "billing",
    "invoice",
    "subscription",
    "pay for my",
)

DEFAULT_GREETING = "Hi! 👋 I'm your ActualPrice AI assistant. How can I help you today?"

SUGGESTED_QUESTIONS = [
    "How does sentiment analysis work?",
    "How do I connect my Shopify store?",
    "What do the price recommendations mean?",
    "How do I pay for my ActualPrice plan?",
    "How is the confidence score calculated?",
]


class AISupportService:
    """AI-powered support chat service with Gemini (primary) + OpenAI (fallback), both through
    services/ai_generator.py."""

    def is_available(self) -> bool:
        """Check if any AI service is configured."""
        return _ai().is_available()

    def get_available_providers(self) -> list[str]:
        """Return list of available providers."""
        return _ai().get_available_providers()

    @staticmethod
    def _gemini_prompt(messages: list[dict]) -> str:
        """The conversation as one prompt for Gemini: an Instructions/User/Assistant line per message."""
        prompt_parts = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "system":
                prompt_parts.append(f"Instructions: {content}")
            elif role == "assistant":
                prompt_parts.append(f"Assistant: {content}")
            else:
                prompt_parts.append(f"User: {content}")

        return "\n\n".join(prompt_parts) + "\n\nAssistant:"

    async def chat(
        self, message: str, conversation_history: list[dict[str, str]] | None = None, topic: str | None = None
    ) -> dict:
        """
        Send a message and get AI response.
        Tries Gemini first (primary), falls back to OpenAI if needed.

        Gemini gets the conversation as one prompt (GEMINI_MAX_OUTPUT_TOKENS); OpenAI gets it as
        chat messages (max_tokens 500, temperature 0.7), as a second call of the user's AI budget when
        Gemini answered without text (openai_may_follow). An answer that was cut off says so
        (CUT_OFF_NOTE). The Gemini request needs the google-genai SDK.
        """
        ai = _ai()
        if not ai.is_available():
            return self._fallback_response(
                "I'm having trouble connecting. Please try again or contact support@getactualprice.com"
            )

        # Build messages
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]

        if conversation_history:
            for msg in conversation_history[-20:]:
                messages.append({"role": msg.get("role", "user"), "content": msg.get("content", "")})

        messages.append({"role": "user", "content": message})

        if topic and topic in TOPIC_CONTEXT:
            messages.append(
                {"role": "system", "content": f"Context: User selected '{topic}' topic. {TOPIC_CONTEXT[topic]}"}
            )

        # Try Gemini first (primary), then OpenAI (fallback)
        provider = "none"
        assistant_message = None
        ask_openai = "openai" in ai.get_available_providers()

        if ai.supports_gemini_config():
            try:
                response = await ai.generate_content_with_config(
                    self._gemini_prompt(messages),
                    config=gemini_text_config(GEMINI_MAX_OUTPUT_TOKENS),
                    purpose="support.chat",
                    timeout=GEMINI_TEXT_SECONDS,
                )
                text = response.text
                if not text or not text.strip():
                    raise UnusableAnswerError("The answer has no text")
                if hit_output_limit(response) or len(text) > HISTORY_TEXT_MAX_LENGTH:
                    text = text[: HISTORY_TEXT_MAX_LENGTH - len(CUT_OFF_NOTE)] + CUT_OFF_NOTE
                assistant_message = text
                provider = "gemini"
            except Exception as e:
                # ai_generator has logged the error by type; its text can quote the conversation.
                logger.warning("Gemini failed, trying OpenAI: %s", type(e).__name__)
                if ask_openai:
                    ask_openai = openai_may_follow(e)
                else:
                    log_no_provider_left("support.chat", e)

        if assistant_message is None and ask_openai:
            try:
                assistant_message = await ai.generate_openai_chat(
                    messages, temperature=0.7, max_tokens=500, purpose="support.chat", cut_off_note=CUT_OFF_NOTE
                )
                if not assistant_message or not assistant_message.strip():
                    raise UnusableAnswerError("The answer has no text")
                provider = "openai"
            except Exception as e:
                logger.error("OpenAI also failed: %s", type(e).__name__)
                return self._fallback_response("I apologize, but I'm having trouble right now. Please try again.")

        if assistant_message is None:
            return self._fallback_response("I apologize, but I'm having trouble right now. Please try again.")

        # Detect topic and get suggested actions
        topic_detected = self._detect_topic(message + " " + (assistant_message or ""))
        suggested_actions = TOPIC_ACTIONS.get(topic_detected, TOPIC_ACTIONS["general"])

        return {
            "message": assistant_message,
            "topic_detected": topic_detected,
            "suggested_actions": suggested_actions,
            "ai_provider": provider,
        }

    def _detect_topic(self, text: str) -> str:
        """Detect topic from message content."""
        text_lower = text.lower()
        if any(w in text_lower for w in ["sentiment", "social", "twitter", "reddit", "trending"]):
            return "market_insights"
        elif any(w in text_lower for w in ["dashboard", "chart", "report", "analytics", "metric"]):
            return "analytics"
        elif any(w in text_lower for w in _PAYMENT_WORDS):
            return "payments"
        elif any(w in text_lower for w in ["price", "pricing", "recommend", "competitor"]):
            return "pricing"
        return "general"

    def _fallback_response(self, message: str) -> dict:
        """Return fallback response when AI is unavailable."""
        return {
            "message": message,
            "topic_detected": "general",
            "suggested_actions": ["Try again", "Contact support"],
            "ai_provider": "none",
        }

    def get_topics(self) -> dict:
        """Get available support topics."""
        return {
            "topics": TOPIC_SUGGESTIONS,
            "default_greeting": DEFAULT_GREETING,
            "suggested_questions": SUGGESTED_QUESTIONS,
        }

    def get_health(self) -> dict:
        """Check service health status: the providers and models are services/ai_generator.py's."""
        return {
            **_ai().get_health(),
            "service": "ai_support",
            "features": [
                "contextual_responses",
                "conversation_history",
                "topic_detection",
                "suggested_actions",
                "gemini_primary",
                "openai_fallback",
            ],
        }


# Singleton instance
ai_support_service = AISupportService()

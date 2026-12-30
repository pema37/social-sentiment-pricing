# backend/services/market_trends_service.py
"""
Market Trends service using Gemini (primary) + OpenAI (fallback) to analyze trending products.

Both providers are services/ai_generator.py's clients, the app's one AI entry point
(BUG-358): the trends request goes through its generate_text.
"""

import json
import logging
from datetime import UTC, datetime

from services.ai_generator import GEMINI_LONG_TEXT_TOKENS

logger = logging.getLogger(__name__)


def _ai():
    """services.ai_generator's singleton, looked up on each use (tests swap it)."""
    from services.ai_generator import ai_generator

    return ai_generator


CATEGORIES = [
    {"id": "electronics", "name": "Electronics & Gadgets", "icon": "📱"},
    {"id": "fashion", "name": "Fashion & Apparel", "icon": "👕"},
    {"id": "beauty", "name": "Beauty & Skincare", "icon": "💄"},
    {"id": "home", "name": "Home & Kitchen", "icon": "🏠"},
    {"id": "fitness", "name": "Fitness & Sports", "icon": "💪"},
    {"id": "toys", "name": "Toys & Games", "icon": "🎮"},
    {"id": "pet", "name": "Pet Products", "icon": "🐕"},
    {"id": "food", "name": "Food & Beverages", "icon": "🍕"},
]

SOURCES = ["amazon", "walmart", "tiktok", "instagram", "google_trends"]


SYSTEM_PROMPT = """You are a market trend analyst for e-commerce. Analyze current trending products and provide insights.

You MUST respond with valid JSON only. No markdown, no explanations outside JSON.

Response format:
{
  "trends": [
    {
      "rank": 1,
      "name": "Product Name",
      "category": "electronics",
      "price_range": "$20-$50",
      "trend_score": 85,
      "sentiment": "positive",
      "source": "TikTok",
      "reason": "Brief reason why trending"
    }
  ],
  "ai_summary": "2-3 sentence market overview"
}

Rules:
- trend_score: 0-100 (100 = most trending)
- sentiment: "positive", "neutral", or "negative"
- source: Where the trend originated (Amazon, TikTok, Instagram, etc.)
- Be specific with product names (not generic)
- Include realistic price ranges
- Focus on products e-commerce sellers can actually sell"""


class MarketTrendsService:
    """AI-powered market trends analysis service with Gemini (primary) + OpenAI (fallback), both through
    services/ai_generator.py."""

    def is_available(self) -> bool:
        """Check if any AI service is configured."""
        return _ai().is_available()

    def get_available_providers(self) -> list[str]:
        """Return list of available providers."""
        return _ai().get_available_providers()

    def _parse_json_response(self, content: str) -> dict:
        """Parse JSON from AI response, handling markdown code blocks."""
        content = content.strip()
        if content.startswith("```"):
            content = content.split("```")[1]
            if content.startswith("json"):
                content = content[4:]
        return json.loads(content.strip())

    async def get_trends(self, category: str | None = None, source: str | None = None, limit: int = 10) -> dict:
        """Get trending products with AI analysis.

        Gemini first, OpenAI (max_tokens 1500, temperature 0.7) when Gemini fails, through
        services/ai_generator.py's generate_text; no trends and an "unavailable" summary
        (_fallback_trends) when no provider answers or the answer is not JSON.
        """
        ai = _ai()
        if not ai.is_available():
            return self._fallback_trends(category, limit)

        # Build the prompt
        prompt = f"Generate {limit} trending e-commerce products"
        if category:
            cat_name = next((c["name"] for c in CATEGORIES if c["id"] == category), category)
            prompt += f" in the {cat_name} category"
        if source:
            prompt += f" trending on {source}"
        prompt += ". Focus on products that are actually trending right now in late 2024/2025."

        try:
            content, provider = await ai.generate_text(
                SYSTEM_PROMPT, prompt, temperature=0.7, max_tokens=1500, gemini_max_tokens=GEMINI_LONG_TEXT_TOKENS
            )
        except ValueError as e:
            # Every configured provider failed. Logged by type and short status only (R10-F):
            # ai_generator already logged each provider's error that way.
            from services.ai_generator import error_summary

            logger.error("Market Trends: no AI provider answered: %s", error_summary(e))
            return self._fallback_trends(category, limit)

        # Parse JSON response
        try:
            data = self._parse_json_response(content)

            return {
                "trends": data.get("trends", [])[:limit],
                "ai_summary": data.get("ai_summary", "Market analysis complete."),
                "generated_at": datetime.now(UTC).isoformat(),
                "category": category,
                "source": source,
                "ai_provider": provider,
            }
        except json.JSONDecodeError as e:
            # The error type only: the answer's text is not logged.
            logger.error("Market Trends: failed to parse the AI answer (%s)", type(e).__name__)
            return self._fallback_trends(category, limit)

    def _fallback_trends(self, category: str | None, limit: int) -> dict:
        """The answer when no model analysis exists: no trends, and a summary that says so.

        FIX (R9-E, 2026-12-16): this returned ten hard-coded products whose summary said they
        were "currently trending ... based on social media activity and e-commerce data", so a
        failed or missing model call showed invented trends as analysis. There is no data source
        behind them, so nothing is returned instead; the summary is a fixed text.
        """
        return {
            "trends": [],
            "ai_summary": (
                "Market trend analysis is unavailable right now, so no trends are shown. Please try again later."
            ),
            "generated_at": datetime.now(UTC).isoformat(),
            "category": category,
            "source": None,
            "ai_provider": "none",
        }

    def get_categories(self) -> list[dict]:
        """Return available categories."""
        return CATEGORIES

    def get_sources(self) -> list[str]:
        """Return available data sources."""
        return SOURCES

    def get_health(self) -> dict:
        """Health check for the service: the providers and models are services/ai_generator.py's."""
        return {
            **_ai().get_health(),
            "service": "market_trends",
            "categories_count": len(CATEGORIES),
            "sources_count": len(SOURCES),
        }


# Singleton instance
market_trends_service = MarketTrendsService()

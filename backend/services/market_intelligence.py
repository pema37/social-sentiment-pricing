"""
Market Intelligence Pipeline for ActualPrice.

Multi-agent system: Scout → Analyst → Strategist
- Scout: Gathers live competitor data via You.com APIs (parallel searches)
- Analyst: Synthesizes market position using Gemini streaming
- Strategist: Recommends optimal price with confidence score

The Analyst's and the Strategist's Gemini requests go through services/ai_generator.py, the
app's one AI entry point (BUG-358): its google-genai client and its model, GEMINI_MODEL.

DeveloperWeek 2026 Hackathon - You.com Challenge Track
"""

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from enum import StrEnum

from core.config import settings
from core.logging import get_logger
from services.youcom_client import Freshness, SearchResponse, YouComClient

logger = get_logger(__name__)


def _ai():
    """services.ai_generator's singleton, looked up on each use (tests swap it)."""
    from services.ai_generator import ai_generator

    return ai_generator


# gemini-3.6-flash thinks before it answers ("medium" unless a request sets a level), and
# max_output_tokens counts the thought tokens as well as the answer. A cap sized for the answer
# alone can stop the model while it is still thinking and leave the answer cut short or empty
# (Google's thinking docs, "Token limits and max_output_tokens"). The Analyst and Strategist
# keep thinking at "low", a level Google documents for gemini-3.6-flash, and leave room for it
# under the cap (BUG-465).
GEMINI_THINKING_LEVEL = "low"
GEMINI_MAX_OUTPUT_TOKENS = 8192


# ---------------------------------------------------------------------------
# Enums & Data Models (matches existing AgentMessage shape)
# ---------------------------------------------------------------------------


class AgentRole(StrEnum):
    """Agent roles in the pipeline."""

    SCOUT = "scout"
    ANALYST = "analyst"
    STRATEGIST = "strategist"


class ThoughtType(StrEnum):
    """Types of agent thoughts (matches visual-pricing pattern)."""

    OBSERVATION = "observation"
    ANALYSIS = "analysis"
    HYPOTHESIS = "hypothesis"
    DECISION = "decision"
    RECOMMENDATION = "recommendation"


@dataclass
class AgentEvent:
    """
    Single event from an agent in the pipeline.

    Matches the AgentMessage shape used by visual-pricing, crisis-detection,
    and other demo routes so the frontend can reuse the same components.
    """

    agent: AgentRole
    thought_type: ThoughtType | None
    content: str
    is_final: bool = False
    metadata: dict | None = None

    def to_dict(self) -> dict:
        return {
            "agent": self.agent.value,
            "thought_type": self.thought_type.value if self.thought_type else None,
            "content": self.content,
            "is_final": self.is_final,
            "metadata": self.metadata,
        }

    def to_sse(self) -> str:
        """Format as Server-Sent Event data line."""
        return f"data: {json.dumps(self.to_dict())}\n\n"


@dataclass
class IntelligenceRequest:
    """Input for the market intelligence pipeline."""

    product_name: str
    current_price: float | None = None
    brand: str | None = None
    category: str | None = None
    features: list[str] | None = None


@dataclass
class PriceRecommendation:
    """Structured output from the Strategist agent."""

    recommended_price: float
    confidence: float
    price_range_low: float
    price_range_high: float
    risk_level: str  # low, medium, high
    strategy: str
    reasoning: str
    key_factors: list[str] = field(default_factory=list)
    price_change_percent: float = 0.0
    sources_used: int = 0


# ---------------------------------------------------------------------------
# Scout Agent
# ---------------------------------------------------------------------------


class ScoutAgent:
    """
    Gathers live market data via You.com parallel searches.

    Runs 2-3 searches simultaneously:
    1. Competitor prices
    2. Market sentiment / reviews
    3. Category trends (if category provided)
    """

    def __init__(self, client: YouComClient):
        self._client = client

    async def gather(self, request: IntelligenceRequest) -> AsyncGenerator[AgentEvent]:
        """Run parallel searches and yield events as results arrive."""
        yield AgentEvent(
            agent=AgentRole.SCOUT,
            thought_type=ThoughtType.OBSERVATION,
            content=f'Starting live web search for "{request.product_name}"...',
        )

        # Build parallel search tasks
        tasks: dict[str, asyncio.Task] = {}

        tasks["prices"] = asyncio.create_task(
            self._client.search_competitor_prices(
                product_name=request.product_name,
                category=request.category,
                brand=request.brand,
            )
        )

        tasks["sentiment"] = asyncio.create_task(
            self._client.search_market_sentiment(
                product_name=request.product_name,
                brand=request.brand,
            )
        )

        if request.category:
            tasks["trends"] = asyncio.create_task(
                self._client.search_market_trends(
                    category=request.category,
                    freshness=Freshness.WEEK,
                )
            )

        # Collect results as they complete
        results: dict[str, SearchResponse] = {}
        total_sources = 0

        for name, task in tasks.items():
            try:
                response: SearchResponse = await task
                results[name] = response
                count = response.total_results
                total_sources += count

                label = {
                    "prices": "competitor pricing",
                    "sentiment": "reviews & sentiment",
                    "trends": "market trends",
                }[name]

                yield AgentEvent(
                    agent=AgentRole.SCOUT,
                    thought_type=ThoughtType.OBSERVATION,
                    content=f"Found {count} {label} sources ({response.latency_ms:.0f}ms)",
                )

            except Exception as exc:
                logger.warning("Scout search '%s' failed: %s", name, exc)
                yield AgentEvent(
                    agent=AgentRole.SCOUT,
                    thought_type=ThoughtType.OBSERVATION,
                    content=f"⚠ {name} search unavailable — continuing with other sources",
                )

        # Build combined context block for downstream agents
        context_parts = []
        source_urls = []

        for response in results.values():
            context_parts.append(response.to_context_block())
            for r in response.web_results:
                if r.url:
                    source_urls.append({"title": r.title, "url": r.url})
            for n in response.news_results:
                if n.url:
                    source_urls.append({"title": n.title, "url": n.url})

        combined_context = "\n\n---\n\n".join(context_parts) if context_parts else ""

        yield AgentEvent(
            agent=AgentRole.SCOUT,
            thought_type=ThoughtType.OBSERVATION,
            content=f"✓ Gathered {total_sources} sources from live web data",
            is_final=True,
            metadata={
                "scout_context": combined_context,
                "sources": source_urls[:20],  # Cap at 20 for UI
                "total_sources": total_sources,
            },
        )


# ---------------------------------------------------------------------------
# Analyst Agent
# ---------------------------------------------------------------------------


class AnalystAgent:
    """
    Synthesizes Scout data into a market analysis using Gemini streaming.

    Produces: competitor price range, market sentiment, positioning insights.
    """

    SYSTEM_PROMPT = (
        "You are a market analyst AI for ActualPrice, an e-commerce pricing platform. "
        "Analyze the live web data provided by the Scout agent. "
        "Extract: (1) competitor price range (min, max, average), "
        "(2) overall market sentiment, (3) key positioning factors. "
        "Be specific — cite actual prices and sources when available. "
        "Keep your analysis concise (3-5 bullet points max)."
    )

    async def analyze(self, scout_context: str, request: IntelligenceRequest) -> AsyncGenerator[AgentEvent]:
        """Analyze scout data via Gemini and yield streaming events."""
        yield AgentEvent(
            agent=AgentRole.ANALYST,
            thought_type=ThoughtType.ANALYSIS,
            content="Synthesizing market data from Scout findings...",
        )

        if not scout_context.strip():
            yield AgentEvent(
                agent=AgentRole.ANALYST,
                thought_type=ThoughtType.ANALYSIS,
                content="Limited data available — providing general analysis.",
                is_final=True,
                metadata={"analyst_summary": "Insufficient data for detailed analysis."},
            )
            return

        user_prompt = self._build_prompt(scout_context, request)

        # Try Gemini streaming (services/ai_generator.py's google-genai client and model)
        ai = _ai()
        if ai.supports_gemini_config():
            full_text = ""
            try:
                from google.genai import types

                # No temperature/top_p/top_k: deprecated and ignored from gemini-3.6-flash on (BUG-465).
                config = types.GenerateContentConfig(
                    system_instruction=self.SYSTEM_PROMPT,
                    max_output_tokens=GEMINI_MAX_OUTPUT_TOKENS,
                    thinking_config=types.ThinkingConfig(thinking_level=GEMINI_THINKING_LEVEL),
                )

                async for chunk in ai.stream_content_with_config(
                    user_prompt, config=config, purpose="market_intelligence.analyst"
                ):
                    text = chunk.text if hasattr(chunk, "text") and chunk.text else ""
                    if text:
                        full_text += text
                        yield AgentEvent(
                            agent=AgentRole.ANALYST,
                            thought_type=ThoughtType.ANALYSIS,
                            content=text,
                        )

            except Exception as exc:
                logger.error("Analyst Gemini error: %s", exc)
                full_text = f"Analysis could not be completed via AI: {exc}"
                yield AgentEvent(
                    agent=AgentRole.ANALYST,
                    thought_type=ThoughtType.ANALYSIS,
                    content=full_text,
                )
        else:
            full_text = (
                "Gemini not configured. Based on the Scout data, a manual review of competitor prices is recommended."
            )
            yield AgentEvent(
                agent=AgentRole.ANALYST,
                thought_type=ThoughtType.ANALYSIS,
                content=full_text,
            )

        yield AgentEvent(
            agent=AgentRole.ANALYST,
            thought_type=ThoughtType.ANALYSIS,
            content="✓ Market analysis complete",
            is_final=True,
            metadata={"analyst_summary": full_text},
        )

    def _build_prompt(self, scout_context: str, request: IntelligenceRequest) -> str:
        parts = [f"## Product Under Analysis\n- Name: {request.product_name}"]
        if request.current_price:
            parts.append(f"- Current Price: ${request.current_price:.2f}")
        if request.brand:
            parts.append(f"- Brand: {request.brand}")
        if request.category:
            parts.append(f"- Category: {request.category}")
        if request.features:
            parts.append(f"- Features: {', '.join(request.features)}")

        parts.append(f"\n## Live Web Data (from You.com)\n{scout_context}")
        parts.append(
            "\n## Your Task\n"
            "Analyze the data above. Extract competitor price range, "
            "market sentiment, and positioning insights. Be specific."
        )
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# Strategist Agent
# ---------------------------------------------------------------------------


class StrategistAgent:
    """
    Produces final pricing recommendation with confidence score.

    Uses Gemini to generate structured JSON output.
    """

    SYSTEM_PROMPT = (
        "You are a pricing strategist AI for ActualPrice. "
        "Based on the Analyst's market summary and the Scout's raw data, "
        "recommend an optimal price. "
        "Respond ONLY with a JSON object — no markdown fences, no preamble. "
        "JSON schema:\n"
        "{\n"
        '  "recommended_price": <float>,\n'
        '  "confidence": <float 0-1>,\n'
        '  "price_range_low": <float>,\n'
        '  "price_range_high": <float>,\n'
        '  "risk_level": "<low|medium|high>",\n'
        '  "strategy": "<short strategy label>",\n'
        '  "reasoning": "<2-3 sentence explanation>",\n'
        '  "key_factors": ["<factor1>", "<factor2>", "<factor3>"],\n'
        '  "price_change_percent": <float>\n'
        "}"
    )

    async def recommend(
        self,
        scout_context: str,
        analyst_summary: str,
        request: IntelligenceRequest,
    ) -> AsyncGenerator[AgentEvent]:
        """Generate pricing recommendation and yield events."""
        yield AgentEvent(
            agent=AgentRole.STRATEGIST,
            thought_type=ThoughtType.DECISION,
            content="Calculating optimal pricing strategy...",
        )

        user_prompt = self._build_prompt(scout_context, analyst_summary, request)
        recommendation: PriceRecommendation | None = None

        ai = _ai()
        if ai.supports_gemini_config():
            try:
                from google.genai import types

                # No temperature/top_p/top_k: deprecated and ignored from gemini-3.6-flash on (BUG-465).
                response = await ai.generate_content_with_config(
                    user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=self.SYSTEM_PROMPT,
                        max_output_tokens=GEMINI_MAX_OUTPUT_TOKENS,
                        thinking_config=types.ThinkingConfig(thinking_level=GEMINI_THINKING_LEVEL),
                    ),
                    purpose="market_intelligence.strategist",
                )

                # .text is None when the response holds no answer text (e.g. stopped while thinking):
                # that is reported below as an answer that could not be parsed.
                raw = (response.text or "").strip()
                # Strip markdown fences if present
                if raw.startswith("```"):
                    raw = raw.split("\n", 1)[-1]
                if raw.endswith("```"):
                    raw = raw.rsplit("```", 1)[0]
                raw = raw.strip()

                data = json.loads(raw)
                recommendation = PriceRecommendation(
                    recommended_price=float(data["recommended_price"]),
                    confidence=float(data["confidence"]),
                    price_range_low=float(data["price_range_low"]),
                    price_range_high=float(data["price_range_high"]),
                    risk_level=data.get("risk_level", "medium"),
                    strategy=data.get("strategy", "Market-aligned pricing"),
                    reasoning=data.get("reasoning", "Based on market analysis."),
                    key_factors=data.get("key_factors", []),
                    price_change_percent=float(data.get("price_change_percent", 0)),
                )

                yield AgentEvent(
                    agent=AgentRole.STRATEGIST,
                    thought_type=ThoughtType.RECOMMENDATION,
                    content=(
                        f"Recommended price: ${recommendation.recommended_price:.2f} "
                        f"(confidence: {recommendation.confidence:.0%})"
                    ),
                )

            except json.JSONDecodeError as exc:
                logger.error("Strategist JSON parse error: %s | raw: %s", exc, raw[:200])
                yield AgentEvent(
                    agent=AgentRole.STRATEGIST,
                    thought_type=ThoughtType.DECISION,
                    content="⚠ Could not parse structured recommendation — using fallback.",
                )
                recommendation = self._fallback_recommendation(request)

            except Exception as exc:
                logger.error("Strategist Gemini error: %s", exc)
                yield AgentEvent(
                    agent=AgentRole.STRATEGIST,
                    thought_type=ThoughtType.DECISION,
                    content=f"⚠ AI recommendation unavailable: {exc}",
                )
                recommendation = self._fallback_recommendation(request)
        else:
            yield AgentEvent(
                agent=AgentRole.STRATEGIST,
                thought_type=ThoughtType.DECISION,
                content="Gemini not configured — generating heuristic recommendation.",
            )
            recommendation = self._fallback_recommendation(request)

        # Final event with recommendation payload
        rec_dict = {
            "recommended_price": recommendation.recommended_price,
            "confidence": recommendation.confidence,
            "price_range_low": recommendation.price_range_low,
            "price_range_high": recommendation.price_range_high,
            "risk_level": recommendation.risk_level,
            "strategy": recommendation.strategy,
            "reasoning": recommendation.reasoning,
            "key_factors": recommendation.key_factors,
            "price_change_percent": recommendation.price_change_percent,
            "sources_used": recommendation.sources_used,
        }

        yield AgentEvent(
            agent=AgentRole.STRATEGIST,
            thought_type=ThoughtType.RECOMMENDATION,
            content="✓ Pricing recommendation ready",
            is_final=True,
            metadata={"recommendation": rec_dict},
        )

    def _build_prompt(
        self,
        scout_context: str,
        analyst_summary: str,
        request: IntelligenceRequest,
    ) -> str:
        parts = [f"## Product\n- Name: {request.product_name}"]
        if request.current_price:
            parts.append(f"- Current Price: ${request.current_price:.2f}")
        if request.brand:
            parts.append(f"- Brand: {request.brand}")
        if request.category:
            parts.append(f"- Category: {request.category}")
        if request.features:
            parts.append(f"- Features: {', '.join(request.features)}")

        parts.append(f"\n## Analyst Summary\n{analyst_summary}")
        parts.append(f"\n## Raw Market Data\n{scout_context[:3000]}")
        parts.append(
            "\n## Your Task\nBased on the above, recommend an optimal price. Respond ONLY with the JSON object."
        )
        return "\n".join(parts)

    def _fallback_recommendation(self, request: IntelligenceRequest) -> PriceRecommendation:
        """Heuristic fallback when Gemini is unavailable."""
        base = request.current_price or 50.0
        return PriceRecommendation(
            recommended_price=round(base * 0.95, 2),
            confidence=0.35,
            price_range_low=round(base * 0.80, 2),
            price_range_high=round(base * 1.10, 2),
            risk_level="medium",
            strategy="Conservative market-aligned",
            reasoning=(
                "Heuristic recommendation based on a 5% competitive discount. "
                "Enable Gemini API for AI-powered analysis."
            ),
            key_factors=["No AI analysis available", "Using price heuristic"],
            price_change_percent=-5.0,
        )


# ---------------------------------------------------------------------------
# Pipeline Orchestrator
# ---------------------------------------------------------------------------


class MarketIntelligencePipeline:
    """
    Orchestrates Scout → Analyst → Strategist pipeline.

    Each agent yields AgentEvent objects that are streamed to the
    frontend as SSE events.
    """

    def __init__(self, youcom_api_key: str | None = None):
        api_key = youcom_api_key or getattr(settings, "YOUCOM_API_KEY", None)
        if not api_key:
            raise ValueError("You.com API key required. Set YOUCOM_API_KEY in your .env")
        self._client = YouComClient(api_key=api_key)
        self._scout = ScoutAgent(self._client)
        self._analyst = AnalystAgent()
        self._strategist = StrategistAgent()

    async def run(self, request: IntelligenceRequest) -> AsyncGenerator[AgentEvent]:
        """
        Execute full pipeline and yield events for SSE streaming.

        Events flow: Scout findings → Analyst synthesis → Strategist recommendation
        """
        start = time.time()
        scout_context = ""
        sources: list[dict] = []
        analyst_summary = ""

        # --- Phase 1: Scout ---
        try:
            async for event in self._scout.gather(request):
                yield event
                if event.is_final and event.metadata:
                    scout_context = event.metadata.get("scout_context", "")
                    sources = event.metadata.get("sources", [])
        except Exception as exc:
            logger.error("Scout phase failed: %s", exc)
            yield AgentEvent(
                agent=AgentRole.SCOUT,
                thought_type=ThoughtType.OBSERVATION,
                content=f"⚠ Scout phase encountered an error: {exc}",
                is_final=True,
                metadata={"scout_context": "", "sources": []},
            )

        # --- Phase 2: Analyst ---
        try:
            async for event in self._analyst.analyze(scout_context, request):
                yield event
                if event.is_final and event.metadata:
                    analyst_summary = event.metadata.get("analyst_summary", "")
        except Exception as exc:
            logger.error("Analyst phase failed: %s", exc)
            yield AgentEvent(
                agent=AgentRole.ANALYST,
                thought_type=ThoughtType.ANALYSIS,
                content=f"⚠ Analyst phase encountered an error: {exc}",
                is_final=True,
                metadata={"analyst_summary": "Analysis unavailable."},
            )
            analyst_summary = "Analysis unavailable due to error."

        # --- Phase 3: Strategist ---
        try:
            async for event in self._strategist.recommend(scout_context, analyst_summary, request):
                # Inject sources into the final strategist event
                if event.is_final and event.metadata:
                    event.metadata["sources"] = sources
                    rec = event.metadata.get("recommendation", {})
                    if isinstance(rec, dict):
                        rec["sources_used"] = len(sources)
                yield event
        except Exception as exc:
            logger.error("Strategist phase failed: %s", exc)
            yield AgentEvent(
                agent=AgentRole.STRATEGIST,
                thought_type=ThoughtType.RECOMMENDATION,
                content=f"⚠ Strategist phase encountered an error: {exc}",
                is_final=True,
                metadata={"recommendation": None, "sources": sources},
            )

        elapsed = time.time() - start
        logger.info(
            "Pipeline complete for %r in %.1fs (%d sources)",
            request.product_name,
            elapsed,
            len(sources),
        )

    async def close(self) -> None:
        """Clean up the You.com HTTP client."""
        await self._client.close()

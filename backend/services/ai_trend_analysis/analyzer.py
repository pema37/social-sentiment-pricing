"""
AI Trend Analysis Service - Main Orchestrator

This service coordinates data collection, AI calls, and response parsing
to generate actionable pricing insights and predictions.

FIX (2026-01-17): Updated to await async data collector methods.
All self.collector.get_*() calls now use await.

FIX (2026-12-21): each analysis takes before_model_call, called right before the model is
asked. The trend routes count the call against the user's AI budget there: before, they
counted it before the analysis started, also when no model was asked (a product that is not
the user's, an account without products). "The model is asked" is the call to ai_clients.call:
with no AI provider configured, that answers its fallback without a request, and the call is
counted all the same (as it was before).

FIX (2026-12-21): generate_insight's placeholder for an account without products passed
mentions_count= to ResponseParser.parse_insight_response, whose parameter is data_points: a
TypeError, which POST /trend-analysis/insight answered with 500. Its placeholder for a model
client that raises had the same mistake, but no request reached it: ai_clients.call answers a
failed call with its own fallback and does not raise.

FIX (2026-12-23, BUG-659): the data collector read columns that do not exist, so every analysis of
an account with data failed (see data_collector.py). A product's opportunity told the model the
base price as the current one, and a week's mentions as one day's.
"""

from collections import Counter
from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import get_logger
from services.pricing.recommendation_helpers import margin_floor

from .ai_clients import ai_clients
from .calculators import TrendCalculators
from .data_collector import DataCollector
from .formatters import DataFormatter
from .parsers import ResponseParser
from .prompts import (
    SYSTEM_PROMPT,
    build_insight_prompt,
    build_opportunity_prompt,
    build_risk_prompt,
    build_trend_analysis_prompt,
)
from .schemas import (
    AIInsight,
    PricingOpportunity,
    RiskAlert,
    TrendAnalysisResult,
)

logger = get_logger(__name__)


class ProductNotFoundError(ValueError):
    """
    The product does not exist or is not the user's. The route answers 404 with its text, and
    for this class only: a model answer the parser cannot read raises a ValueError too.
    """


class AnalysisUnavailableError(RuntimeError):
    """
    The model gave no usable answer (ai_clients.call answers its fallback then). The route answers
    503 when no provider answered at all (`no_answer`), else 500: an empty list of risks read "No
    significant risks detected", and an opportunity without a recommendation read "hold", with 50%
    confidence.
    """

    def __init__(self, message: str, fallback: dict):
        super().__init__(message)
        self.no_answer = fallback.get("no_answer", False)  # read by services.ai_generator.no_ai_answer


class AITrendAnalyzer:
    """
    AI-powered trend analysis service.

    Coordinates data collection, AI model calls, and response parsing
    to generate predictions, opportunities, and risk alerts.
    """

    def __init__(self, db: AsyncSession):
        self.db = db
        self.collector = DataCollector(db)
        self.formatter = DataFormatter()
        self.calculator = TrendCalculators()
        self.parser = ResponseParser()

    async def _before_the_model(self, before_model_call: Callable[[], None] | None) -> None:
        """
        What every analysis does right before it asks the model, outside the try around the
        model. It ends the reads' transaction, so that the connection goes back to the pool while
        the model works (BUG-722), then calls before_model_call, whose exception ends the analysis.
        """
        await self.db.commit()
        if before_model_call is not None:
            before_model_call()

    async def analyze(
        self,
        user_id: str,
        days: int = 30,
        product_ids: list[str] | None = None,
        use_model: str = "openai",
        before_model_call: Callable[[], None] | None = None,
    ) -> TrendAnalysisResult:
        """
        Perform comprehensive AI trend analysis.

        Args:
            user_id: The user requesting analysis
            days: Number of days to analyze (default 30)
            product_ids: Optional list of specific product IDs (None = all)
            use_model: Which AI model to use ('openai' or 'gemini')
            before_model_call: Called once, right before the model is asked, and never when
                the analysis answers without it (no products). An exception it raises ends the
                analysis: the route counts the call against the user's AI budget there.

        Returns:
            TrendAnalysisResult with predictions, opportunities, and insights
        """
        logger.info(f"Starting AI trend analysis for user {user_id}, {days} days")

        # 1. Collect data (ASYNC - use await)
        products = await self.collector.get_products(user_id, product_ids)
        sentiment_data = await self.collector.get_sentiment_history(user_id, days, product_ids)
        mentions_data = await self.collector.get_mentions_summary(user_id, days, product_ids)
        competitor_data = await self.collector.get_competitor_data(user_id, product_ids)
        price_changes = await self.collector.get_recent_competitor_activities(user_id, days, product_ids)

        # Handle case where no products exist
        if not products:
            logger.warning(f"No products found for user {user_id}")
            # Return empty result instead of failing
            return self.parser.parse_analysis_response(
                user_id=user_id,
                ai_response={
                    "market_sentiment": "stable",
                    "market_sentiment_score": 0,
                    "predictions": [],
                    "opportunities": [],
                    "risks": [],
                    "executive_summary": "No products found. Add products to enable trend analysis.",
                    "recommended_actions": ["Add products to your catalog"],
                    "key_insights": ["No data available for analysis"],
                },
                products=[],
                model_used=use_model,
                days=days,
                mentions_count=0,
            )

        min_margin_percent = await self.collector.get_min_margin_percent(user_id)
        currencies = await self.collector.get_currencies(products)

        # 2. Calculate metrics
        avg_sentiment = self.calculator.calculate_avg_sentiment(sentiment_data)
        sentiment_trend = self.calculator.calculate_sentiment_trend(sentiment_data)
        volume_change = self.calculator.calculate_volume_change(mentions_data, days)
        competitor_changes = self.calculator.summarize_competitor_changes(price_changes)

        # 3. Build prompt: a prompt lists MAX_LINES products, those people talk about first
        mentioned = Counter(s["product_id"] for s in sentiment_data)
        prompt = build_trend_analysis_prompt(
            product_data=self.formatter.format_products(
                sorted(products, key=lambda product: -mentioned[str(product.id)]), currencies
            ),
            sentiment_history=self.formatter.format_sentiment_history(sentiment_data),
            mentions_summary=self.formatter.format_mentions_summary(mentions_data),
            competitor_data=self.formatter.format_competitor_data(competitor_data),
            avg_sentiment=self.formatter.number(avg_sentiment if sentiment_data else None, "+.2f"),
            sentiment_trend=sentiment_trend,
            volume_change=self.formatter.number(volume_change, "+.0f", "%"),
            competitor_changes=competitor_changes,
            days=days,
        )

        # 4. Call AI
        await self._before_the_model(before_model_call)
        try:
            ai_response, model_used = await ai_clients.call(SYSTEM_PROMPT, prompt, use_model)
        except Exception as e:
            logger.error("AI call failed", error_type=type(e).__name__)
            # Return fallback response
            ai_response = {
                "market_sentiment": "stable",
                "market_sentiment_score": 0,
                "predictions": [],
                "opportunities": [],
                "risks": [],
                "executive_summary": "AI analysis temporarily unavailable. Please try again later.",
                "recommended_actions": ["Check AI API configuration", "Try again in a few minutes"],
                "key_insights": ["Analysis could not be completed"],
            }
            model_used = "fallback"

        # 5. Parse response
        result = self.parser.parse_analysis_response(
            user_id=user_id,
            ai_response=ai_response,
            products=products,
            model_used=model_used,
            days=days,
            mentions_count=len(mentions_data),
            min_margin_percent=min_margin_percent,
        )
        for opportunity in result.opportunities:
            opportunity.currency = currencies.get(opportunity.product_id)

        logger.info(
            f"AI trend analysis complete: {len(result.predictions)} predictions, "
            f"{len(result.opportunities)} opportunities, {len(result.risks)} risks"
        )

        return result

    async def get_product_opportunity(
        self,
        user_id: str,
        product_id: str,
        use_model: str = "openai",
        before_model_call: Callable[[], None] | None = None,
    ) -> PricingOpportunity:
        """
        Analyze a specific product for pricing opportunities.

        Args:
            user_id: The user requesting analysis
            product_id: The product to analyze
            use_model: Which AI model to use
            before_model_call: Called once, right before the model is asked, and never when
                the analysis answers without it: a product that is not the user's raises
                ProductNotFoundError first. An exception it raises ends the analysis: the route
                counts the call against the user's AI budget there.

        Returns:
            PricingOpportunity for the product
        """
        # Get product (ASYNC)
        products = await self.collector.get_products(user_id, [product_id])
        if not products:
            raise ProductNotFoundError(f"Product {product_id} not found")
        product = products[0]

        # Collect product-specific data (ASYNC)
        signals = self.calculator.product_signals(await self.collector.get_product_scores(product_id, days=30), 30)
        mentions = await self.collector.get_product_mentions(product_id, days=30)
        competitors = await self.collector.get_competitor_data(user_id, [product_id])
        min_margin_percent = await self.collector.get_min_margin_percent(user_id)
        currency = (await self.collector.get_currencies(products)).get(product_id)
        number = self.formatter.number
        # What the product costs is not told to the model: only the price it must not go below (BUG-1171)
        lowest = max(filter(None, (product.min_price, margin_floor(product, min_margin_percent))), default=None)

        # Build prompt
        prompt = build_opportunity_prompt(
            product_name=product.name,
            current_price=str(product.current_price),
            min_price=str(lowest) if lowest else "not set",
            max_price=str(product.max_price) if product.max_price else "not set",
            sentiment_score=number(signals["current"], "+.2f"),
            sentiment_7d=number(signals["avg_7d"], "+.2f"),
            sentiment_30d=number(signals["avg_30d"], "+.2f"),
            sentiment_trend=signals["trend"],
            current_volume=number(signals["daily_volume"], ".1f"),
            avg_volume=number(signals["avg_volume"], ".1f"),
            volume_change=number(signals["volume_change"], "+.0f", "%"),
            competitor_prices=self.formatter.format_competitor_data(competitors),
            recent_mentions=self.formatter.format_recent_mentions(mentions),
            currency=currency,
        )

        # Call AI
        await self._before_the_model(before_model_call)
        ai_response, model_used = await ai_clients.call(SYSTEM_PROMPT, prompt, use_model)
        if model_used == "fallback":
            raise AnalysisUnavailableError("the opportunity analysis got no answer from the model", ai_response)

        # Parse response
        opportunity = self.parser.parse_opportunity_response(product, ai_response, min_margin_percent)
        opportunity.currency = currency
        return opportunity

    async def detect_risks(
        self,
        user_id: str,
        use_model: str = "openai",
        before_model_call: Callable[[], None] | None = None,
    ) -> list[RiskAlert]:
        """
        Detect potential risks across all products.

        Args:
            user_id: The user to analyze
            use_model: Which AI model to use
            before_model_call: Called once, right before the model is asked, and never when
                the analysis answers without it (no products). An exception it raises ends the
                analysis: the route counts the call against the user's AI budget there.

        Returns:
            List of RiskAlert objects
        """
        # Collect data (ASYNC)
        products = await self.collector.get_products(user_id)
        negative_mentions = await self.collector.get_negative_mentions(user_id, days=7)
        sentiment_drops = await self.collector.get_sentiment_drops(user_id, days=7)
        competitor_activities = await self.collector.get_recent_competitor_activities(user_id)
        current_alerts = await self.collector.get_current_alerts(user_id)

        if not products:
            logger.warning(f"No products found for risk detection, user {user_id}")
            return []

        # Build prompt
        prompt = build_risk_prompt(
            products=self.formatter.format_products(products, await self.collector.get_currencies(products)),
            negative_mentions=self.formatter.format_negative_mentions(negative_mentions),
            sentiment_drops=self.formatter.format_sentiment_drops(sentiment_drops),
            competitor_activities=self.formatter.format_competitor_activities(competitor_activities),
            current_alerts=self.formatter.format_current_alerts(current_alerts),
        )

        # Call AI
        await self._before_the_model(before_model_call)
        try:
            ai_response, model_used = await ai_clients.call(SYSTEM_PROMPT, prompt, use_model)
        except Exception as e:
            logger.error("AI call failed for risk detection", error_type=type(e).__name__)
            ai_response, model_used = {}, "fallback"
        if model_used == "fallback":
            raise AnalysisUnavailableError("the risk detection got no answer from the model", ai_response)

        # Parse response
        return self.parser.parse_risk_response(ai_response)

    async def generate_insight(
        self,
        user_id: str,
        days: int = 30,
        use_model: str = "openai",
        before_model_call: Callable[[], None] | None = None,
    ) -> AIInsight:
        """
        Generate a market insight report.

        Args:
            user_id: The user to analyze
            days: Number of days to analyze
            use_model: Which AI model to use
            before_model_call: Called once, right before the model is asked, and never when
                the analysis answers without it (no products). An exception it raises ends the
                analysis: the route counts the call against the user's AI budget there.

        Returns:
            AIInsight object with detailed analysis
        """
        # Collect data (ASYNC)
        products = await self.collector.get_products(user_id)
        sentiment_data = await self.collector.get_sentiment_history(user_id, days)
        mentions_data = await self.collector.get_mentions_summary(user_id, days)

        if not products:
            logger.warning(f"No products found for insight generation, user {user_id}")
            # Return placeholder insight
            return self.parser.parse_insight_response(
                ai_response={
                    "title": "No Data Available",
                    "summary": "Add products to enable market insights.",
                    "detailed_analysis": "",
                    "key_factors": [],
                },
                model_used=use_model,
                data_points=0,
            )

        # Calculate metrics
        avg_sentiment = self.calculator.calculate_avg_sentiment(sentiment_data)
        volatility = self.calculator.calculate_sentiment_volatility(sentiment_data)
        top_product = self.calculator.get_top_performing_product(products, sentiment_data)
        worst_product = self.calculator.get_worst_performing_product(products, sentiment_data)
        trends = self.calculator.detect_basic_trends(sentiment_data)
        events = self.calculator.detect_notable_events(sentiment_data, mentions_data)

        # Build prompt; without a scored mention there is no average, no best and no worst product
        prompt = build_insight_prompt(
            days=days,
            total_mentions=len(mentions_data),
            avg_sentiment=self.formatter.number(avg_sentiment if sentiment_data else None, "+.2f"),
            sentiment_volatility=self.formatter.number(volatility if sentiment_data else None, ".2f"),
            top_product=top_product if sentiment_data else "unknown",
            worst_product=worst_product if sentiment_data else "unknown",
            trends=self.formatter.format_trends(trends),
            events=self.formatter.format_events(events),
        )

        # Call AI
        await self._before_the_model(before_model_call)
        try:
            ai_response, model_used = await ai_clients.call(SYSTEM_PROMPT, prompt, use_model)
        except Exception as e:
            logger.error("AI call failed for insight generation", error_type=type(e).__name__)
            model_used = "fallback"
        if model_used == "fallback":
            return self.parser.parse_insight_response(
                ai_response={
                    "title": "Analysis Unavailable",
                    "summary": "AI service temporarily unavailable. Please try again.",
                    "detailed_analysis": "",
                    "key_factors": [],
                },
                model_used="fallback",
                data_points=len(mentions_data),
            )

        # Parse response
        return self.parser.parse_insight_response(ai_response, model_used, len(mentions_data))

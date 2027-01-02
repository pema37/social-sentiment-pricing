# services/analytics/analytics_service.py
"""
Analytics service for dashboard metrics and reporting.

FIX (2026-12-30, BUG-1139): an average sentiment of exactly 0 was answered as none, and the sentiment
page said "No data" of a product whose posts are neutral.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.alert import Alert, AlertStatus
from models.competitor import Competitor
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from models.sentiment import Sentiment
from schemas.analytics import (
    AlertAnalytics,
    DashboardOverview,
    ProductSummary,
    RecommendationStats,
    SentimentAnalytics,
    SentimentDataPoint,
)
from services.integration.store_currency import product_currencies


class AnalyticsService:
    """Service for computing dashboard analytics."""

    def __init__(self, session: AsyncSession, user_id: str):
        self.session = session
        self.user_id = user_id

    async def get_dashboard_overview(self) -> DashboardOverview:
        """Get main dashboard metrics."""
        now = datetime.now(UTC)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

        # Product counts
        result = await self.session.execute(select(func.count(Product.id)).where(Product.user_id == self.user_id))
        total_products = result.scalar_one()

        result = await self.session.execute(
            select(func.count(Product.id)).where(and_(Product.user_id == self.user_id, Product.auto_pricing_enabled))
        )
        auto_pricing_count = result.scalar_one()

        # Competitor count
        result = await self.session.execute(select(func.count(Competitor.id)).where(Competitor.user_id == self.user_id))
        total_competitors = result.scalar_one()

        # Alert counts: unread as the bell has it, until the merchant acknowledges the alert
        result = await self.session.execute(
            select(func.count(Alert.id)).where(and_(Alert.user_id == self.user_id, Alert.status == AlertStatus.PENDING))
        )
        unread_alerts = result.scalar_one()

        result = await self.session.execute(
            select(func.count(Alert.id)).where(and_(Alert.user_id == self.user_id, Alert.created_at >= today_start))
        )
        alerts_today = result.scalar_one()

        # Recommendation counts
        result = await self.session.execute(
            select(func.count(PriceRecommendation.id)).where(
                and_(
                    PriceRecommendation.user_id == self.user_id,
                    PriceRecommendation.status == RecommendationStatus.PENDING,
                )
            )
        )
        pending_recs = result.scalar_one()

        result = await self.session.execute(
            select(func.count(PriceRecommendation.id)).where(
                and_(
                    PriceRecommendation.user_id == self.user_id,
                    PriceRecommendation.status == RecommendationStatus.APPLIED,
                    PriceRecommendation.applied_at >= now - timedelta(days=7),
                )
            )
        )
        applied_7d = result.scalar_one()

        # Sentiment (last 24h)
        sentiment_24h = await self._get_average_sentiment(hours=24)
        sentiment_48h = await self._get_average_sentiment(hours=48, offset_hours=24)

        trend = "stable"
        if sentiment_24h is not None and sentiment_48h is not None:
            diff = sentiment_24h - sentiment_48h
            if diff > 0.05:
                trend = "improving"
            elif diff < -0.05:
                trend = "declining"

        # Mentions count - join through Product to filter by user
        result = await self.session.execute(
            select(func.count(Sentiment.id))
            .join(Product, Sentiment.product_id == Product.id)
            .where(and_(Product.user_id == self.user_id, Sentiment.analyzed_at >= now - timedelta(hours=24)))
        )
        mentions_24h = result.scalar_one()

        return DashboardOverview(
            total_products=total_products,
            products_with_auto_pricing=auto_pricing_count,
            total_competitors=total_competitors,
            unread_alerts=unread_alerts,
            alerts_today=alerts_today,
            pending_recommendations=pending_recs,
            applied_recommendations_7d=applied_7d,
            average_sentiment=sentiment_24h,
            sentiment_trend=trend,
            total_mentions_24h=mentions_24h,
        )

    async def get_product_summaries(self, limit: int = 10) -> list[ProductSummary]:
        """Get product cards for dashboard."""
        now = datetime.now(UTC)

        result = await self.session.execute(
            select(Product).where(Product.user_id == self.user_id).order_by(Product.updated_at.desc()).limit(limit)
        )
        products = result.scalars().all()

        product_ids = [p.id for p in products]
        if not product_ids:
            return []

        # Batch: latest sentiment score per product (single query)
        latest_sentiment_sq = (
            select(
                Sentiment.product_id,
                func.max(Sentiment.analyzed_at).label("max_at"),
            )
            .where(Sentiment.product_id.in_(product_ids))
            .group_by(Sentiment.product_id)
            .subquery()
        )
        sent_result = await self.session.execute(
            select(Sentiment.product_id, Sentiment.compound_score).join(
                latest_sentiment_sq,
                and_(
                    Sentiment.product_id == latest_sentiment_sq.c.product_id,
                    Sentiment.analyzed_at == latest_sentiment_sq.c.max_at,
                ),
            )
        )
        sentiment_map: dict = {row[0]: row[1] for row in sent_result.all()}

        # Batch: mention count 24h per product (single query)
        mention_result = await self.session.execute(
            select(Sentiment.product_id, func.count(Sentiment.id))
            .where(
                and_(
                    Sentiment.product_id.in_(product_ids),
                    Sentiment.analyzed_at >= now - timedelta(hours=24),
                )
            )
            .group_by(Sentiment.product_id)
        )
        mention_map: dict = {row[0]: row[1] for row in mention_result.all()}

        # Batch: pending recommendation flag per product (single query)
        pending_result = await self.session.execute(
            select(PriceRecommendation.product_id, func.count(PriceRecommendation.id))
            .where(
                and_(
                    PriceRecommendation.product_id.in_([str(pid) for pid in product_ids]),
                    PriceRecommendation.status == RecommendationStatus.PENDING,
                )
            )
            .group_by(PriceRecommendation.product_id)
        )
        # product_id is a UUID column; key by str so the str(p.id) lookup below matches
        pending_map: dict = {str(row[0]): row[1] for row in pending_result.all()}

        currencies = await product_currencies(self.session, product_ids)

        summaries = []
        for p in products:
            # Price change from base
            if p.base_price and p.base_price > 0:
                change_pct = float((p.current_price - p.base_price) / p.base_price * 100)
            else:
                change_pct = 0.0

            sentiment_score = sentiment_map.get(p.id)
            mention_count = mention_map.get(p.id, 0)
            has_pending = pending_map.get(str(p.id), 0) > 0

            summaries.append(
                ProductSummary(
                    id=str(p.id),
                    name=p.name,
                    sku=p.sku,
                    current_price=p.current_price,
                    base_price=p.base_price,
                    currency=currencies.get(p.id),
                    price_change_percent=round(change_pct, 2),
                    sentiment_score=float(sentiment_score) if sentiment_score is not None else None,
                    mention_count_24h=mention_count,
                    has_pending_recommendation=has_pending,
                    auto_pricing_enabled=p.auto_pricing_enabled,
                )
            )

        return summaries

    async def get_recommendation_stats(self, days: int = 30) -> RecommendationStats:
        """Get recommendation performance stats."""
        since = datetime.now(UTC) - timedelta(days=days)

        result = await self.session.execute(
            select(func.count(PriceRecommendation.id)).where(
                and_(PriceRecommendation.user_id == self.user_id, PriceRecommendation.created_at >= since)
            )
        )
        total = result.scalar_one()

        async def count_status(status: RecommendationStatus) -> int:
            result = await self.session.execute(
                select(func.count(PriceRecommendation.id)).where(
                    and_(
                        PriceRecommendation.user_id == self.user_id,
                        PriceRecommendation.created_at >= since,
                        PriceRecommendation.status == status,
                    )
                )
            )
            return result.scalar_one()

        applied = await count_status(RecommendationStatus.APPLIED)
        rejected = await count_status(RecommendationStatus.REJECTED)
        expired = await count_status(RecommendationStatus.EXPIRED)
        pending = await count_status(RecommendationStatus.PENDING)

        # Approval rate
        decided = applied + rejected
        approval_rate = (applied / decided * 100) if decided > 0 else 0.0

        # Averages
        result = await self.session.execute(
            select(func.avg(PriceRecommendation.confidence_score), func.avg(PriceRecommendation.change_percent)).where(
                and_(PriceRecommendation.user_id == self.user_id, PriceRecommendation.created_at >= since)
            )
        )
        avg_confidence, avg_change = result.one()

        return RecommendationStats(
            total_generated=total,
            total_applied=applied,
            total_rejected=rejected,
            total_expired=expired,
            total_pending=pending,
            approval_rate=round(approval_rate, 1),
            avg_confidence=None if avg_confidence is None else round(float(avg_confidence), 3),
            avg_price_change_percent=None if avg_change is None else round(float(avg_change), 1),
        )

    async def get_alert_analytics(self, days: int = 7) -> AlertAnalytics:
        """Get alert statistics."""
        since = datetime.now(UTC) - timedelta(days=days)

        result = await self.session.execute(
            select(Alert).where(and_(Alert.user_id == self.user_id, Alert.created_at >= since))
        )
        alerts = result.scalars().all()

        by_type = {}
        by_severity = {}
        by_status = {}

        for alert in alerts:
            # By type
            type_key = alert.alert_type.value
            by_type[type_key] = by_type.get(type_key, 0) + 1

            # By severity
            sev_key = alert.severity.value
            by_severity[sev_key] = by_severity.get(sev_key, 0) + 1

            # By status
            status_key = alert.status.value
            by_status[status_key] = by_status.get(status_key, 0) + 1

        return AlertAnalytics(
            total_alerts_7d=len(alerts),
            by_type=by_type,
            by_severity=by_severity,
            by_status=by_status,
            avg_resolution_time_hours=None,  # Would need resolved_at tracking
        )

    async def get_sentiment_trend(
        self, product_id: str | None = None, days: int = 30, bucket: str = "day"
    ) -> SentimentAnalytics:
        """Get sentiment timeline data for charts."""
        now = datetime.now(UTC)
        start = now - timedelta(days=days)

        # Build base query - join through Product to filter by user
        query = (
            select(
                func.date_trunc(bucket, Sentiment.analyzed_at).label("bucket_time"),
                func.avg(Sentiment.compound_score).label("avg_score"),
                func.count(Sentiment.id).label("mention_count"),
            )
            .join(Product, Sentiment.product_id == Product.id)
            .where(and_(Product.user_id == self.user_id, Sentiment.analyzed_at >= start))
        )

        # Filter by product if specified
        if product_id:
            query = query.where(Sentiment.product_id == product_id)

        # Group and order
        query = query.group_by("bucket_time").order_by("bucket_time")

        result = await self.session.execute(query)
        rows = result.all()

        # Build timeline
        timeline = [
            SentimentDataPoint(
                timestamp=row.bucket_time,
                score=round(float(row.avg_score), 3) if row.avg_score else 0.0,
                mention_count=row.mention_count,
            )
            for row in rows
        ]

        # Calculate current vs previous period
        current_score = None
        previous_score = None

        if timeline:
            mid = len(timeline) // 2
            recent = timeline[mid:] if mid > 0 else timeline
            earlier = timeline[:mid] if mid > 0 else []

            if recent:
                current_score = sum(p.score for p in recent) / len(recent)
            if earlier:
                previous_score = sum(p.score for p in earlier) / len(earlier)

        # Determine trend
        change = None
        trend = "stable"
        if current_score is not None and previous_score is not None:
            change = round(current_score - previous_score, 3)
            if change > 0.05:
                trend = "up"
            elif change < -0.05:
                trend = "down"

        return SentimentAnalytics(
            product_id=product_id,
            period_days=days,
            current_score=None if current_score is None else round(current_score, 3),
            previous_score=None if previous_score is None else round(previous_score, 3),
            change=change,
            trend=trend,
            timeline=timeline,
        )

    async def _get_average_sentiment(self, hours: int = 24, offset_hours: int = 0) -> float | None:
        """Get average sentiment for a time window."""
        now = datetime.now(UTC)
        start = now - timedelta(hours=hours + offset_hours)
        end = now - timedelta(hours=offset_hours)

        # Join through Product to filter by user_id
        result = await self.session.execute(
            select(func.avg(Sentiment.compound_score))
            .join(Product, Sentiment.product_id == Product.id)
            .where(and_(Product.user_id == self.user_id, Sentiment.analyzed_at >= start, Sentiment.analyzed_at < end))
        )
        avg_result = result.scalar_one()

        return None if avg_result is None else round(float(avg_result), 3)

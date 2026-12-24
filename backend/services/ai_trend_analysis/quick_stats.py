"""
The numbers above the AI trend analysis (GET /api/v1/trend-analysis/quick-stats), without a model.

BUG-659 (2026-12-23): the route read Sentiment.created_at and score and SocialMention.created_at,
columns the tables do not have, so it answered 500 to every merchant with a product. It also stated
fixed numbers: no opportunities, "$0" and no risks, whatever the merchant had. The opportunities are
the price recommendations that wait for a decision, the risks the alerts nobody has acknowledged.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.alert import Alert, AlertStatus
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from schemas.trend_analysis import RiskLevel, TrendDirection

# A mean score above it, or below its negative, makes a product a trending one.
TRENDING_SCORE = 0.3
# The most products that are named in each direction.
MAX_NAMES = 5
_LEVELS = [RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL]


class QuickStats:
    """Reads the statistics of one merchant."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def of(self, user_id: UUID, now: datetime | None = None) -> dict:
        """The fields of QuickStatsResponse."""
        now = now or datetime.now(UTC)
        week_ago, two_weeks_ago = now - timedelta(days=7), now - timedelta(days=14)

        this_week = await self._scores(user_id, week_ago, now)
        last_week = await self._scores(user_id, two_weeks_ago, week_ago)
        current, before = _mean(this_week), _mean(last_week)
        change = current - before if current is not None and before is not None else None
        trend = TrendDirection.STABLE
        if change is not None and abs(change) > 0.1:
            trend = TrendDirection.RISING if change > 0 else TrendDirection.FALLING

        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week, earlier = (
            await self._mentions(user_id, week_ago, now),
            await self._mentions(user_id, two_weeks_ago, week_ago),
        )
        by_score = sorted(this_week, key=lambda row: row[1])
        levels = await self._open_alerts(user_id)

        return {
            "current_sentiment": round(current or 0.0, 2),
            "sentiment_trend": trend,
            "sentiment_change_7d": None if change is None else round(change, 2),
            "mentions_today": await self._mentions(user_id, midnight, now),
            "mentions_7d": week,
            "volume_change_percent": round((week - earlier) / earlier * 100, 1) if earlier else None,
            "active_opportunities": await self._waiting_recommendations(user_id, now),
            "active_risks": sum(levels.values()),
            "highest_risk_level": max(levels, key=_LEVELS.index, default=RiskLevel.LOW),
            "trending_up": [name for name, score, _count in reversed(by_score) if score > TRENDING_SCORE][:MAX_NAMES],
            "trending_down": [name for name, score, _count in by_score if score < -TRENDING_SCORE][:MAX_NAMES],
            "last_updated": now,
        }

    async def _scores(self, user_id: UUID, start: datetime, end: datetime) -> list[tuple[str, float, int]]:
        """(name, mean score, mentions) of each product mentioned from `start` until `end`."""
        result = await self.db.execute(
            select(Product.name, func.avg(Sentiment.compound_score), func.count())
            .join(Product, Sentiment.product_id == Product.id)
            .where(Product.user_id == user_id)
            .where(Sentiment.analyzed_at >= start, Sentiment.analyzed_at < end)
            .group_by(Product.id, Product.name)
        )
        return [(name, float(score), count) for name, score, count in result.all()]

    async def _mentions(self, user_id: UUID, start: datetime, end: datetime) -> int:
        """How many posts about the merchant's products were collected from `start` until `end`."""
        result = await self.db.execute(
            select(func.count())
            .select_from(SocialMention)
            .join(Product, SocialMention.product_id == Product.id)
            .where(Product.user_id == user_id)
            .where(SocialMention.collected_at >= start, SocialMention.collected_at < end)
        )
        return result.scalar_one()

    async def _waiting_recommendations(self, user_id: UUID, now: datetime) -> int:
        """The price recommendations that wait for the merchant's decision and still hold."""
        result = await self.db.execute(
            select(func.count())
            .select_from(PriceRecommendation)
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.PENDING)
            .where(PriceRecommendation.valid_until > now)
        )
        return result.scalar_one()

    async def _open_alerts(self, user_id: UUID) -> dict[RiskLevel, int]:
        """How many alerts of each severity the merchant has not acknowledged or resolved."""
        result = await self.db.execute(
            select(Alert.severity, func.count())
            .where(Alert.user_id == user_id)
            .where(Alert.status == AlertStatus.PENDING)
            .group_by(Alert.severity)
        )
        return {RiskLevel(str(severity)): count for severity, count in result.all()}


def _mean(rows: list[tuple[str, float, int]]) -> float | None:
    """The mean over all mentions; None without any."""
    mentions = sum(count for _name, _score, count in rows)
    return sum(score * count for _name, score, count in rows) / mentions if mentions else None

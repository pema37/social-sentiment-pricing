"""
Reads the merchant's data for the AI trend analysis (analyzer.py): products, scored mentions,
competitor prices and alerts, as plain values for the calculators and the formatters.

BUG-659 (2026-12-23): most queries used columns the tables do not have (Sentiment.score,
SocialMention.platform and sentiment_score, CompetitorProduct.price and competitor_name, the alert
status "active"), so each analysis of an account with data ended with HTTP 500, or left the data
out. The unit tests gave the collector MagicMock rows, which have every attribute.
tests/integration_security/test_trend_analysis_data.py runs every query on real tables.

A mention's text and its score stand in one Sentiment row (the ingestion worker and the sentiment
page write it); a SocialMention row is the collected post, without a score.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.alert import Alert, AlertStatus
from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.product import Product
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from services.integration.store_currency import product_currencies
from services.price_text import can_be_compared
from services.pricing.settings_service import SettingsService

# A mention with this compound score or a lower one is a negative one.
NEGATIVE_SCORE = -0.3
# The most rows of one kind that are read for a prompt; the formatters show fewer.
MAX_ROWS = 50
# How much of a post's text is read; the formatters cut it shorter.
_TEXT_LENGTH = 500


def as_uuid(value: object) -> UUID | None:
    """`value` as a UUID; None when it is not one (the ids of a request are any text)."""
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except ValueError:
        return None


def _utc(value: datetime) -> datetime:
    """A stored time in UTC; one without a zone is UTC already."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _number(value: object) -> float | None:
    return None if value is None else float(value)


class DataCollector:
    """Collects data from database for trend analysis."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def _rows(self, query) -> list:
        return list((await self.db.execute(query)).all())

    @staticmethod
    def _of_products(query, product_ids: list[str] | None):
        """`query`, a join with Product, for these products only; for all of them without ids."""
        if not product_ids:
            return query
        return query.where(Product.id.in_([known for known in map(as_uuid, product_ids) if known]))

    # ==========================================
    # Product Data
    # ==========================================

    async def get_products(
        self,
        user_id: str,
        product_ids: list[str] | None = None,
    ) -> list[Product]:
        """The merchant's products, or those of them with these ids, by name."""
        query = select(Product).where(Product.user_id == as_uuid(user_id)).order_by(Product.name, Product.id)
        result = await self.db.execute(self._of_products(query, product_ids))
        return list(result.scalars().all())

    async def get_currencies(self, products: list[Product]) -> dict[str, str]:
        """The currency of each product's prices by its id, without those whose stores have not said it."""
        own = await product_currencies(self.db, {product.id for product in products})
        return {str(product_id): currency for product_id, currency in own.items()}

    async def get_min_margin_percent(self, user_id: str) -> Decimal:
        """The merchant's minimum margin, below which no price is suggested (BUG-520)."""
        return await SettingsService(self.db).min_margin_percent(as_uuid(user_id))

    # ==========================================
    # Sentiment Data
    # ==========================================

    async def get_sentiment_history(
        self,
        user_id: str,
        days: int,
        product_ids: list[str] | None = None,
    ) -> list[dict]:
        """The score of each mention of the last `days` days, the newest first."""
        query = (
            select(Sentiment.product_id, Sentiment.compound_score, Sentiment.analyzed_at)
            .join(Product, Sentiment.product_id == Product.id)
            .where(Product.user_id == as_uuid(user_id))
            .where(Sentiment.analyzed_at >= datetime.now(UTC) - timedelta(days=days))
            .order_by(Sentiment.analyzed_at.desc())
        )
        return [
            {"product_id": str(product_id), "score": float(score), "created_at": _utc(analyzed_at)}
            for product_id, score, analyzed_at in await self._rows(self._of_products(query, product_ids))
        ]

    async def get_product_scores(self, product_id: str, days: int) -> list[tuple[datetime, float]]:
        """(when, score) of one product's mentions of the last `days` days, the newest first."""
        query = (
            select(Sentiment.analyzed_at, Sentiment.compound_score)
            .where(Sentiment.product_id == as_uuid(product_id))
            .where(Sentiment.analyzed_at >= datetime.now(UTC) - timedelta(days=days))
            .order_by(Sentiment.analyzed_at.desc())
        )
        return [(_utc(analyzed_at), float(score)) for analyzed_at, score in await self._rows(query)]

    async def get_sentiment_drops(self, user_id: str, days: int) -> list[dict]:
        """
        The products whose mean score of the newer half of the last `days` days is more than 0.2
        below the one of the older half, the largest drop first.
        """
        now = datetime.now(UTC)
        midpoint = now - timedelta(days=days / 2)
        query = (
            select(Product.id, Product.name, Sentiment.compound_score, Sentiment.analyzed_at)
            .join(Product, Sentiment.product_id == Product.id)
            .where(Product.user_id == as_uuid(user_id))
            .where(Sentiment.analyzed_at >= now - timedelta(days=days))
        )
        names: dict[UUID, str] = {}
        newer: dict[UUID, list[float]] = {}
        older: dict[UUID, list[float]] = {}
        for product_id, name, score, analyzed_at in await self._rows(query):
            names[product_id] = name
            half = newer if _utc(analyzed_at) >= midpoint else older
            half.setdefault(product_id, []).append(float(score))

        drops = []
        for product_id in older.keys() & newer.keys():
            before = sum(older[product_id]) / len(older[product_id])
            now_ = sum(newer[product_id]) / len(newer[product_id])
            if before - now_ > 0.2:
                drops.append({"product_name": names[product_id], "previous_avg": before, "current_avg": now_})
        return sorted(drops, key=lambda drop: (drop["current_avg"] - drop["previous_avg"], drop["product_name"]))

    # ==========================================
    # Mentions Data
    # ==========================================

    async def get_mentions_summary(
        self,
        user_id: str,
        days: int,
        product_ids: list[str] | None = None,
    ) -> list[dict]:
        """Where and when each post of the last `days` days was collected, the newest first."""
        query = (
            select(SocialMention.product_id, SocialMention.source, SocialMention.collected_at)
            .join(Product, SocialMention.product_id == Product.id)
            .where(Product.user_id == as_uuid(user_id))
            .where(SocialMention.collected_at >= datetime.now(UTC) - timedelta(days=days))
            .order_by(SocialMention.collected_at.desc())
        )
        return [
            {"product_id": str(product_id), "platform": source, "created_at": _utc(collected_at)}
            for product_id, source, collected_at in await self._rows(self._of_products(query, product_ids))
        ]

    async def get_product_mentions(self, product_id: str, days: int) -> list[dict]:
        """The newest mentions of one product: their text and score."""
        query = (
            select(func.substr(Sentiment.raw_text, 1, _TEXT_LENGTH), Sentiment.compound_score)
            .where(Sentiment.product_id == as_uuid(product_id))
            .where(Sentiment.analyzed_at >= datetime.now(UTC) - timedelta(days=days))
            .order_by(Sentiment.analyzed_at.desc())
            .limit(MAX_ROWS)
        )
        return [{"content": text or "", "score": float(score)} for text, score in await self._rows(query)]

    async def get_negative_mentions(self, user_id: str, days: int) -> list[dict]:
        """The most negative mentions of the last `days` days: the product, their text and score."""
        query = (
            select(Product.name, func.substr(Sentiment.raw_text, 1, _TEXT_LENGTH), Sentiment.compound_score)
            .join(Product, Sentiment.product_id == Product.id)
            .where(Product.user_id == as_uuid(user_id))
            .where(Sentiment.analyzed_at >= datetime.now(UTC) - timedelta(days=days))
            .where(Sentiment.compound_score <= NEGATIVE_SCORE)
            .order_by(Sentiment.compound_score, Sentiment.analyzed_at.desc())
            .limit(MAX_ROWS)
        )
        return [
            {"product_name": name, "content": text or "", "score": float(score)}
            for name, text, score in await self._rows(query)
        ]

    # ==========================================
    # Competitor Data
    # ==========================================

    async def get_competitor_data(
        self,
        user_id: str,
        product_ids: list[str] | None = None,
    ) -> list[dict]:
        """
        The competitor prices that are tracked and known, the last updated first, without those in
        another currency than the merchant's own (BUG-625): the model would compare the numbers.
        """
        query = (
            select(
                Product.id,
                Product.name,
                Competitor.name,
                CompetitorProduct.current_price,
                CompetitorProduct.currency,
                CompetitorProduct.price_available,
                CompetitorProduct.last_price_update,
            )
            .join(Product, CompetitorProduct.product_id == Product.id)
            .join(Competitor, CompetitorProduct.competitor_id == Competitor.id)
            .where(Product.user_id == as_uuid(user_id))
            .where(CompetitorProduct.is_active)
            .where(CompetitorProduct.current_price > 0)
            .order_by(CompetitorProduct.last_price_update.desc().nulls_last(), Product.name, Competitor.name)
        )
        rows = await self._rows(self._of_products(query, product_ids))
        own = await product_currencies(self.db, {row[0] for row in rows})
        return [
            {
                "product_name": product,
                "competitor_name": competitor,
                "competitor_price": float(price),
                "currency": currency,
                "available": available,
                "last_updated": _utc(updated) if updated else None,
            }
            for product_id, product, competitor, price, currency, available, updated in rows
            if can_be_compared(currency, own.get(product_id))
        ]

    async def get_recent_competitor_activities(
        self,
        user_id: str,
        days: int = 1,
        product_ids: list[str] | None = None,
    ) -> list[dict]:
        """The competitor price changes observed in the last `days` days, the newest first."""
        query = (
            select(
                Product.name,
                Competitor.name,
                CompetitorPriceHistory.old_price,
                CompetitorPriceHistory.new_price,
                CompetitorPriceHistory.currency,
                CompetitorPriceHistory.change_percent,
                CompetitorPriceHistory.observed_at,
            )
            .join(CompetitorProduct, CompetitorPriceHistory.competitor_product_id == CompetitorProduct.id)
            .join(Product, CompetitorProduct.product_id == Product.id)
            .join(Competitor, CompetitorProduct.competitor_id == Competitor.id)
            .where(Product.user_id == as_uuid(user_id))
            .where(CompetitorPriceHistory.observed_at >= datetime.now(UTC) - timedelta(days=days))
            .order_by(CompetitorPriceHistory.observed_at.desc())
        )
        return [
            {
                "product_name": product,
                "competitor_name": competitor,
                "old_price": _number(old),
                "new_price": _number(new),
                "currency": currency,
                "change_percent": _number(percent),
                "observed_at": _utc(observed_at),
            }
            for product, competitor, old, new, currency, percent, observed_at in await self._rows(
                self._of_products(query, product_ids)
            )
        ]

    # ==========================================
    # Alerts Data
    # ==========================================

    async def get_current_alerts(self, user_id: str) -> list[dict]:
        """The alerts the merchant has not acknowledged or resolved, the newest first."""
        query = (
            select(Alert.alert_type, Alert.severity, Alert.message)
            .where(Alert.user_id == as_uuid(user_id))
            .where(Alert.status == AlertStatus.PENDING)
            .order_by(Alert.created_at.desc())
            .limit(MAX_ROWS)
        )
        return [
            {"alert_type": str(alert_type), "severity": str(severity), "message": message}
            for alert_type, severity, message in await self._rows(query)
        ]

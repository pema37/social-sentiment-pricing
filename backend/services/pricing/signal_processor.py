# backend/services/pricing/signal_processor.py
"""
Signal Processor - Gathers and processes market signals for pricing decisions.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import and_, func, select

from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.integration import Integration, ProductIntegrationLink
from models.product import Product
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from services.integration.store_currency import comparable_prices, product_currencies

from .rule_evaluator import MarketSignals


class SignalProcessor:
    """Gathers all market signals for a product."""

    # Trend detection thresholds
    TRENDING_GROWTH_THRESHOLD = Decimal("0.5")  # 50% growth = trending
    STRONG_TREND_THRESHOLD = Decimal("1.0")  # 100% growth = strong trend

    def __init__(self, db: AsyncSession):
        self.db = db

    async def gather_signals(self, product: Product) -> MarketSignals:
        """Gather all market signals for a product."""

        sentiment_score, sentiment_change = await self._get_sentiment_signals(product.id)
        mention_count, mention_baseline = await self._get_volume_signals(product.id)
        viral_detected, viral_reach, viral_engagement, viral_sentiment = await self._get_viral_signals(product.id)
        competitor_prices = await self._get_competitor_prices(product.id)
        platform_prices = await self._get_platform_prices(product.id)

        # Get trend signals
        trend_data = await self._get_trend_signals(product.id)

        return MarketSignals(
            sentiment_score=sentiment_score,
            sentiment_change_24h=sentiment_change,
            mention_count_24h=mention_count,
            mention_baseline=mention_baseline,
            viral_detected=viral_detected,
            viral_reach=viral_reach,
            viral_engagement=viral_engagement,
            viral_sentiment=viral_sentiment,
            competitor_prices=competitor_prices,
            # Trend signals
            trend_direction=trend_data["direction"],
            trend_strength=trend_data["strength"],
            trend_velocity=trend_data["velocity"],
            mention_growth_rate=trend_data["mention_growth_rate"],
            sentiment_momentum=trend_data["sentiment_momentum"],
            is_trending=trend_data["is_trending"],
            # Cross-platform prices
            platform_prices=platform_prices,
            currency=await self._get_currency(product.id),
        )

    async def _get_sentiment_signals(self, product_id: UUID) -> tuple[Decimal | None, Decimal | None]:
        """The mood of the posts written in the last 24 hours, and its change against those of the 24 before."""
        now = datetime.now(UTC)
        day = timedelta(hours=24)

        current = await self._average_score(product_id, now - day, now)
        if current is None:
            return None, None
        previous = await self._average_score(product_id, now - 2 * day, now - day)
        return current, None if previous is None else current - previous

    async def _average_score(self, product_id: UUID, start: datetime, end: datetime) -> Decimal | None:
        """
        The average score of the product's posts written from `start` to `end`, None without one.

        A score has only the time it was made (Sentiment.analyzed_at), which can be months after the post was
        written: a new product's first fetch takes the newest posts there are, however old. They counted as
        today's mood (BUG-736). So the time is that of the stored post with the score's link. A score without
        such a post (a text the merchant had analysed) counts from the time it was made.
        """
        written_at = func.coalesce(SocialMention.published_at, Sentiment.analyzed_at)
        stmt = (
            select(func.avg(Sentiment.compound_score))
            .outerjoin(SocialMention, and_(SocialMention.product_id == product_id, SocialMention.url == Sentiment.url))
            .where(
                Sentiment.product_id == product_id,
                Sentiment.analyzed_at >= start,  # no post is scored before it is written
                written_at >= start,
                written_at < end,
            )
        )
        average = (await self.db.execute(stmt)).scalar()
        return None if average is None else Decimal(str(average)).quantize(Decimal("0.001"))

    def calculate_price_impact(self, signals: MarketSignals, product: Product) -> dict:
        """Calculate price impact factors from signals."""
        impacts = {}

        # Sentiment impact. The score goes from -1 to 1 and 0 is neutral (BUG-1149: 0.5 was taken
        # for neutral, so that a neutral mood counted as -5 %).
        if signals.sentiment_score is not None:
            impacts["sentiment"] = float(signals.sentiment_score * Decimal("5"))  # -5 to +5%

        # Volume impact
        if signals.mention_baseline > 0:
            volume_ratio = signals.mention_count_24h / signals.mention_baseline
            volume_impact = (Decimal(str(volume_ratio)) - 1) * Decimal("5")  # % impact
            impacts["volume"] = float(volume_impact)

        # Viral impact
        if signals.viral_detected:
            impacts["viral"] = 5.0  # +5% for viral content

        # Trend impact
        if signals.is_trending:
            impacts["trend"] = float(signals.trend_strength * Decimal("3"))

        return impacts

    async def _get_volume_signals(self, product_id: UUID) -> tuple[int, int]:
        """Get mention count and baseline."""

        now = datetime.now(UTC)
        last_24h = now - timedelta(hours=24)
        last_7d = now - timedelta(days=7)

        # Count last 24h
        count_stmt = select(func.count(SocialMention.id)).where(
            SocialMention.product_id == product_id, SocialMention.published_at >= last_24h
        )
        result = await self.db.execute(count_stmt)
        count_24h = result.scalar() or 0

        # Average daily count over last 7 days
        baseline_stmt = select(func.count(SocialMention.id)).where(
            SocialMention.product_id == product_id,
            SocialMention.published_at >= last_7d,
            SocialMention.published_at < last_24h,
        )
        result = await self.db.execute(baseline_stmt)
        total_6d = result.scalar() or 0
        baseline = total_6d // 6 if total_6d > 0 else 0

        return count_24h, baseline

    async def _get_viral_signals(self, product_id: UUID) -> tuple[bool, int, int, Decimal | None]:
        """
        How much attention the product's posts of the last 24 hours get: (viral, reach, engagement, mood).

        The ten with the most votes and comments (engagement) count. The reach is how many followers their
        authors have, which Reddit does not tell: 0 for its posts. A pricing rule with a number of its own goes
        by that one, not by `viral`, which is the same for every product (RuleEvaluator).
        """

        now = datetime.now(UTC)
        last_24h = now - timedelta(hours=24)

        # Find high-engagement posts
        stmt = (
            select(SocialMention)
            .where(SocialMention.product_id == product_id, SocialMention.published_at >= last_24h)
            .order_by(SocialMention.engagement_count.desc())
            .limit(10)
        )

        result = await self.db.execute(stmt)
        top_posts = list(result.scalars().all())

        if not top_posts:
            return False, 0, 0, None

        total_reach = sum(p.author_followers or 0 for p in top_posts)
        total_engagement = sum(p.engagement_count or 0 for p in top_posts)

        # Viral threshold: reach > 10000 or engagement > 1000
        viral_detected = total_reach > 10000 or total_engagement > 1000

        return viral_detected, total_reach, total_engagement, await self._mood_of(product_id, top_posts)

    async def _mood_of(self, product_id: UUID, posts: list[SocialMention]) -> Decimal | None:
        """
        The average score of these posts, each counted by its votes and comments; None while none is scored.
        Until 2026-12-31 it was the score of whichever post of the product was scored last.
        """
        weights = {post.url: max(post.engagement_count or 0, 1) for post in posts if post.url}
        if not weights:
            return None
        stmt = select(Sentiment.url, Sentiment.compound_score).where(
            Sentiment.product_id == product_id, Sentiment.url.in_(list(weights))
        )
        scores = (await self.db.execute(stmt)).all()
        if not scores:
            return None
        weighted = sum(score * weights[url] for url, score in scores)
        return (weighted / sum(weights[url] for url, _score in scores)).quantize(Decimal("0.001"))

    async def _get_currency(self, product_id: UUID) -> str | None:
        return (await product_currencies(self.db, [product_id])).get(product_id)

    async def _get_competitor_prices(self, product_id: UUID) -> dict[UUID, Decimal]:
        """
        Get current competitor prices for the product, without those in another currency (BUG-625) and those that
        were not read again for a week (BUG-1146).
        Of a competitor's listings the lowest price counts. One that said "sold out" when it was last
        read (price_available) counts only when the competitor has no available one with a price.
        """

        # The lowest first. Without an order the database's own decided which price counted.
        stmt = (
            select(CompetitorProduct, Competitor.name)
            .join(Competitor, Competitor.id == CompetitorProduct.competitor_id)
            .where(CompetitorProduct.product_id == product_id, CompetitorProduct.is_active)
            .order_by(CompetitorProduct.current_price, CompetitorProduct.id)
        )

        rows = (await self.db.execute(stmt)).all()
        # Entries of one name are one competitor, as in RuleEvaluator._match_competitor_by_name.
        names = {cp.id: name.lower().strip() for cp, name in rows}
        listings = [
            cp
            for cp in await comparable_prices(self.db, [cp for cp, _ in rows])
            # PostgreSQL's numeric can hold NaN
            if cp.current_price and cp.current_price.is_finite() and not cp.price_too_old
        ]
        on_sale = {names[cp.id] for cp in listings if cp.price_available}

        prices = {}
        for cp in listings:
            if cp.price_available or names[cp.id] not in on_sale:
                prices.setdefault(cp.competitor_id, cp.current_price)

        return prices

    async def _get_trend_signals(self, product_id: UUID) -> dict:
        """
        Calculate trend signals for a product.

        Analyzes:
        - Mention growth rate (comparing periods)
        - Sentiment momentum (direction of sentiment change)
        - Overall trend strength and direction
        """

        # Get mentions by day for the last 7 days
        daily_mentions = await self._get_daily_mention_counts(product_id, days=7)

        # Get sentiment by day
        daily_sentiment = await self._get_daily_sentiment(product_id, days=7)

        # Calculate mention growth rate
        mention_growth_rate = self._calculate_growth_rate(daily_mentions)

        # Calculate sentiment momentum
        sentiment_momentum = self._calculate_momentum(daily_sentiment)

        # Determine trend direction and strength
        trend_direction, trend_strength = self._determine_trend(mention_growth_rate, sentiment_momentum)

        # Calculate velocity (rate of acceleration)
        trend_velocity = self._calculate_velocity(daily_mentions)

        # Is it trending?
        is_trending = mention_growth_rate >= self.TRENDING_GROWTH_THRESHOLD

        return {
            "direction": trend_direction,
            "strength": trend_strength,
            "velocity": trend_velocity,
            "mention_growth_rate": mention_growth_rate,
            "sentiment_momentum": sentiment_momentum,
            "is_trending": is_trending,
        }

    async def _get_daily_mention_counts(self, product_id: UUID, days: int = 7) -> list[int]:
        """Get mention counts for each of the last N days."""

        now = datetime.now(UTC)
        counts = []

        for i in range(days):
            day_end = now - timedelta(days=i)
            day_start = now - timedelta(days=i + 1)

            stmt = select(func.count(SocialMention.id)).where(
                SocialMention.product_id == product_id,
                SocialMention.published_at >= day_start,
                SocialMention.published_at < day_end,
            )
            result = await self.db.execute(stmt)
            count = result.scalar() or 0
            counts.append(count)

        # Reverse so oldest is first
        return list(reversed(counts))

    async def _get_daily_sentiment(self, product_id: UUID, days: int = 7) -> list[Decimal | None]:
        """The mood of the posts written on each of the last `days` days, the oldest day first."""
        now = datetime.now(UTC)
        return [
            await self._average_score(product_id, now - timedelta(days=age + 1), now - timedelta(days=age))
            for age in reversed(range(days))
        ]

    def _calculate_growth_rate(self, daily_counts: list[int]) -> Decimal:
        """
        Calculate growth rate comparing recent period to earlier period.
        Returns percentage change as Decimal.
        """
        if len(daily_counts) < 4:
            return Decimal("0")

        # Compare last 3 days to previous 3 days
        recent = sum(daily_counts[-3:])
        earlier = sum(daily_counts[-6:-3]) if len(daily_counts) >= 6 else sum(daily_counts[:3])

        if earlier == 0:
            if recent > 0:
                return Decimal("1.0")  # 100% growth from nothing
            return Decimal("0")

        growth = Decimal(str((recent - earlier) / earlier))
        return growth.quantize(Decimal("0.01"))

    def _calculate_momentum(self, daily_values: list[Decimal | None]) -> Decimal:
        """
        Calculate momentum (direction and acceleration of change).
        Returns value between -1 and 1.
        """
        # Filter out None values
        valid_values = [v for v in daily_values if v is not None]

        if len(valid_values) < 3:
            return Decimal("0")

        # Calculate day-over-day changes
        changes = []
        for i in range(1, len(valid_values)):
            change = valid_values[i] - valid_values[i - 1]
            changes.append(change)

        if not changes:
            return Decimal("0")

        # Average change direction
        avg_change = sum(changes) / len(changes)

        # Normalize to -1 to 1 range (assuming max change of 0.5 per day)
        momentum = avg_change / Decimal("0.5")
        momentum = max(Decimal("-1"), min(Decimal("1"), momentum))

        return momentum.quantize(Decimal("0.01"))

    def _calculate_velocity(self, daily_counts: list[int]) -> Decimal:
        """
        Calculate velocity (rate of acceleration).
        Returns value between 0 and 1.
        """
        if len(daily_counts) < 4:
            return Decimal("0")

        # Calculate day-over-day growth rates
        growth_rates = []
        for i in range(1, len(daily_counts)):
            if daily_counts[i - 1] > 0:
                rate = (daily_counts[i] - daily_counts[i - 1]) / daily_counts[i - 1]
                growth_rates.append(rate)

        if len(growth_rates) < 2:
            return Decimal("0")

        # Calculate acceleration (change in growth rate)
        accelerations = []
        for i in range(1, len(growth_rates)):
            acc = growth_rates[i] - growth_rates[i - 1]
            accelerations.append(acc)

        if not accelerations:
            return Decimal("0")

        avg_acceleration = sum(accelerations) / len(accelerations)

        # Normalize to 0-1 range
        velocity = Decimal(str(abs(avg_acceleration)))
        velocity = min(velocity, Decimal("1"))

        return velocity.quantize(Decimal("0.01"))

    def _determine_trend(self, growth_rate: Decimal, sentiment_momentum: Decimal) -> tuple[str, Decimal]:
        """
        Determine overall trend direction and strength.

        Returns:
            (direction, strength) where direction is "up", "down", or "stable"
            and strength is 0-1.
        """
        # Combine growth rate and sentiment
        combined = (growth_rate * Decimal("0.7")) + (sentiment_momentum * Decimal("0.3"))

        # Determine direction
        if combined >= Decimal("0.1"):
            direction = "up"
        elif combined <= Decimal("-0.1"):
            direction = "down"
        else:
            direction = "stable"

        # Calculate strength (absolute value, capped at 1)
        strength = abs(combined)
        strength = min(strength, Decimal("1"))

        return direction, strength.quantize(Decimal("0.01"))

    async def _get_platform_prices(self, product_id: UUID) -> dict[str, Decimal]:
        """Get current prices for this product across all connected platforms."""
        stmt = (
            select(Integration.platform, ProductIntegrationLink.external_price)
            .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
            .where(
                ProductIntegrationLink.product_id == product_id,
                ProductIntegrationLink.sync_enabled.is_(True),
                ProductIntegrationLink.external_price.isnot(None),
            )
        )
        result = await self.db.execute(stmt)
        rows = result.all()

        prices: dict[str, Decimal] = {}
        for platform, price in rows:
            platform_name = platform.value if hasattr(platform, "value") else str(platform)
            prices[platform_name] = Decimal(str(price))

        return prices

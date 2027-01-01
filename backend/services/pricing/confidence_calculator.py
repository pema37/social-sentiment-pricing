# backend/services/pricing/confidence_calculator.py
"""
Confidence Calculator - Calculates confidence scores for price recommendations.

FIX (2026-12-16) BUG-325 / audit-r2-4, review E1 and E-M1:
  RecommendationService built this calculator without a session and called it without the
  merchant's or the product's id, so historical accuracy and market stability were always 0.5.
  Signal agreement was 0.5 as well: it counted only {"contribution_percent": n} entries, and
  SignalProcessor.calculate_price_impact() returns one signed number per signal. Three of the
  five components were constant, and nothing measured volatility when a recommendation was made.

  evaluate() computes every component once (three reads: price_history, sentiments,
  recommendation_outcomes) and returns two confidences:
    * `snapshot`: computed as before, with no read (historical accuracy and market stability
      neutral, the old signal agreement);
    * `history`: the session-backed one (the merchant's labelled outcomes, the product's price
      and sentiment volatility, the agreement of the impacts as SignalProcessor builds them).
  CONFIDENCE_HISTORY_MODE says which one is in force: stored on the recommendation and used for
  every decision. The competitor fallback (CompetitorFallbackService, a recommendation without a
  rule) evaluates it too, but its confidence of before is its fixed 0.65, which it keeps in shadow
  mode (the snapshot is not used there). Missing data is neutral: no price and no sentiment sample
  leaves market stability at 0.5, and one side alone counts at full weight (the code of before
  counted too few samples as "stable", 0.05: given a session, it would have raised the score of
  the products the app knows least about to the top).

  The volatility reading (Volatility.manual_review) is active in both modes: a highly volatile
  market sends the change to the merchant (CLAUDE.md: "High-volatility signals: flag for manual
  review - do not auto-apply").

  The reads raise their errors, never catch them: callers run them in a SAVEPOINT and catch the
  error outside it. An error caught inside `async with session.begin_nested():` ends the block
  with RELEASE SAVEPOINT, which PostgreSQL refuses in an aborted transaction, and SQLAlchemy then
  sends no ROLLBACK TO SAVEPOINT: the caller's transaction would stay aborted.
"""

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import and_, func, select

from .rule_evaluator import MarketSignals

# Which confidence is in force (BUG-325, review E1). "shadow": the confidence stored on a
# recommendation and used for every decision (the auto-approve threshold, requires_approval) is
# the one computed as before 2026-12-16 (the competitor fallback's fixed 0.65 on a fallback), and
# the session-backed one is stored beside it, in factors["confidence_shadow"], for the owner to
# compare. "live": the session-backed one is the confidence, the fallback's included. Any other
# value means "shadow". Switching to "live" is the owner's decision: it can lift scores over the
# auto-approve threshold where they never reached it.
CONFIDENCE_HISTORY_MODE = "shadow"

SHADOW_MODE = "shadow"
LIVE_MODE = "live"

NEUTRAL = Decimal("0.5")

# Volatility (a coefficient of variation, or half a standard deviation of sentiment):
# up to 5 % is stable, 15 % or more is volatile, and needs the merchant's review.
LOW_VOLATILITY_THRESHOLD = Decimal("0.05")
HIGH_VOLATILITY_THRESHOLD = Decimal("0.15")

# How the price and the sentiment volatility combine when both were measured.
PRICE_VOLATILITY_WEIGHT = Decimal("0.6")
SENTIMENT_VOLATILITY_WEIGHT = Decimal("0.4")

# The samples a volatility needs: price changes within 14 days, analysed posts within 7.
MIN_PRICE_SAMPLES = 3
MIN_SENTIMENT_SAMPLES = 5

WEIGHTS = {
    "data_quality": Decimal("0.25"),
    "signal_agreement": Decimal("0.25"),
    "rule_confidence": Decimal("0.15"),
    "historical_accuracy": Decimal("0.15"),
    "market_stability": Decimal("0.20"),
}

_CENT = Decimal("0.01")


def confidence_mode() -> str:
    """The mode in force: LIVE_MODE only when CONFIDENCE_HISTORY_MODE is exactly "live"."""
    return LIVE_MODE if CONFIDENCE_HISTORY_MODE == LIVE_MODE else SHADOW_MODE


def _signed_number(value: Any) -> float | None:
    """A finite number (int, float or Decimal, not a bool) as a float, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _as_float(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


@dataclass(frozen=True)
class Volatility:
    """
    A product's volatility, from real samples only: `price` is the coefficient of variation of
    the prices recorded under its owner in the last 14 days, `sentiment` half the standard
    deviation of its analysed posts' compound scores in the last 7 days. None where there were too
    few samples to measure.
    """

    price: Decimal | None = None
    sentiment: Decimal | None = None

    @property
    def combined(self) -> Decimal | None:
        """Both sides weighted 0.6 / 0.4; one side alone at full weight; None without a sample."""
        if self.price is None:
            return self.sentiment
        if self.sentiment is None:
            return self.price
        return self.price * PRICE_VOLATILITY_WEIGHT + self.sentiment * SENTIMENT_VOLATILITY_WEIGHT

    @property
    def combined_is_high(self) -> bool:
        combined = self.combined
        return combined is not None and combined >= HIGH_VOLATILITY_THRESHOLD

    @property
    def price_is_high(self) -> bool:
        """The price alone at the threshold or over: what ApprovalService checks again at apply time."""
        return self.price is not None and self.price >= HIGH_VOLATILITY_THRESHOLD

    @property
    def is_high(self) -> bool:
        return self.combined_is_high or self.price_is_high

    def manual_review(self) -> dict | None:
        """
        The factors["manual_review_required"] marker of a highly volatile market, or None.
        The combined volatility at the threshold or over: {"source": "market_volatility",
        "combined": ..., "threshold": 0.15}. Else the price alone at the threshold or over (calm
        sentiment can dilute the combined figure; the automatic apply refuses a volatile price
        whatever the sentiment): {"source": "price_volatility", "price": ..., "threshold": 0.15}.
        """
        threshold = float(HIGH_VOLATILITY_THRESHOLD)
        if self.combined_is_high:
            return {"source": "market_volatility", "combined": float(self.combined), "threshold": threshold}
        if self.price_is_high:
            return {"source": "price_volatility", "price": float(self.price), "threshold": threshold}
        return None


@dataclass(frozen=True)
class ConfidenceScores:
    """The five components of one confidence, and their weighted average (`overall`)."""

    data_quality: Decimal
    signal_agreement: Decimal
    rule_confidence: Decimal
    historical_accuracy: Decimal
    market_stability: Decimal

    @property
    def overall(self) -> Decimal:
        """The weighted average, within 0-1, to the hundredth (as stored on a recommendation)."""
        confidence = sum(
            (getattr(self, component) * weight for component, weight in WEIGHTS.items()),
            Decimal("0"),
        )
        confidence = max(Decimal("0.0"), min(Decimal("1.0"), confidence))
        return confidence.quantize(_CENT)


@dataclass(frozen=True)
class ConfidenceResult:
    """
    One evaluation (ConfidenceCalculator.evaluate): the confidence computed as before
    (`snapshot`), the session-backed one (`history`), and the volatility reading. `mode` says
    which confidence is in force; `session_backed` whether the database was read (a session and an
    id were given).
    """

    mode: str
    snapshot: ConfidenceScores
    history: ConfidenceScores
    volatility: Volatility
    rule_type: str | None = None
    data_factors: dict = field(default_factory=dict)
    session_backed: bool = False

    @property
    def in_force(self) -> ConfidenceScores:
        return self.history if self.mode == LIVE_MODE else self.snapshot

    @property
    def overall(self) -> Decimal:
        """The confidence in force: stored on the recommendation and used for every decision."""
        return self.in_force.overall

    @property
    def high_volatility(self) -> bool:
        return self.volatility.is_high

    def manual_review(self) -> dict | None:
        """factors["manual_review_required"] for a highly volatile market (both modes), or None."""
        return self.volatility.manual_review()

    def breakdown(self) -> dict:
        """The breakdown of the confidence in force, as factors["confidence_breakdown"] stores it."""
        return {"overall": float(self.overall), "components": self._components(self.in_force)}

    def shadow(self) -> dict | None:
        """
        In shadow mode, the session-backed confidence for factors["confidence_shadow"]:
        {"confidence": ..., "components": {...}}. None in live mode (it is the confidence), and
        when nothing was read.
        """
        if self.mode == LIVE_MODE or not self.session_backed:
            return None
        return {"confidence": float(self.history.overall), "components": self._components(self.history)}

    def _components(self, scores: ConfidenceScores) -> dict:
        # The snapshot measured no volatility: its market stability is the neutral 0.5 of before.
        measured = scores is self.history
        return {
            "data_quality": {
                "score": float(scores.data_quality),
                "weight": float(WEIGHTS["data_quality"]),
                "factors": dict(self.data_factors),
            },
            "signal_agreement": {
                "score": float(scores.signal_agreement),
                "weight": float(WEIGHTS["signal_agreement"]),
            },
            "rule_confidence": {
                "score": float(scores.rule_confidence),
                "weight": float(WEIGHTS["rule_confidence"]),
                "rule_type": self.rule_type,
            },
            "historical_accuracy": {
                "score": float(scores.historical_accuracy),
                "weight": float(WEIGHTS["historical_accuracy"]),
            },
            "market_stability": {
                "score": float(scores.market_stability),
                "weight": float(WEIGHTS["market_stability"]),
                "price_volatility": _as_float(self.volatility.price) if measured else None,
                "sentiment_volatility": _as_float(self.volatility.sentiment) if measured else None,
            },
        }


class ConfidenceCalculator:
    """
    Calculates confidence score (0.0-1.0) based on:
    - Data quality: How much data do we have?
    - Signal agreement: Do all signals point same direction?
    - Historical accuracy: How well has this rule type performed?
    - Market stability: How volatile is the market?
    """

    MIN_MENTIONS_FOR_HIGH_CONFIDENCE = 100
    MIN_MENTIONS_FOR_MEDIUM_CONFIDENCE = 25

    # Volatility thresholds
    LOW_VOLATILITY_THRESHOLD = LOW_VOLATILITY_THRESHOLD  # <5% = stable
    HIGH_VOLATILITY_THRESHOLD = HIGH_VOLATILITY_THRESHOLD  # >=15% = volatile

    def __init__(self, db: AsyncSession | None = None):
        self.db = db

    async def evaluate(
        self,
        signals: MarketSignals,
        price_impacts: dict,
        triggered_rule_type: str | None = None,
        *,
        user_id: UUID | None = None,
        product_id: UUID | None = None,
    ) -> ConfidenceResult:
        """
        Every component once, and both confidences (see the module docstring).

        Reads, with a session only: the product's price history recorded under `user_id` and its
        sentiment (with `product_id`), and the merchant's outcomes of the rule type (with
        `user_id`). Without a session or the ids nothing is read: historical accuracy and market
        stability are neutral in both confidences, which then differ only in how the signal
        agreement is read; no shadow record. A failed read raises (see the module docstring).
        """
        data_quality = self._score_data_quality(signals)
        rule_confidence = self._score_rule_confidence(triggered_rule_type, signals)

        volatility = await self.measure_volatility(product_id, user_id=user_id)
        historical_accuracy = await self._score_historical_accuracy(triggered_rule_type, user_id)

        snapshot = ConfidenceScores(
            data_quality=data_quality,
            signal_agreement=self._score_signal_agreement(price_impacts),
            rule_confidence=rule_confidence,
            historical_accuracy=NEUTRAL,
            market_stability=NEUTRAL,
        )
        history = ConfidenceScores(
            data_quality=data_quality,
            signal_agreement=self._score_impact_agreement(price_impacts),
            rule_confidence=rule_confidence,
            historical_accuracy=historical_accuracy,
            market_stability=self._stability_score(volatility),
        )
        return ConfidenceResult(
            mode=confidence_mode(),
            snapshot=snapshot,
            history=history,
            volatility=volatility,
            rule_type=triggered_rule_type,
            data_factors={
                "mention_count_24h": signals.mention_count_24h,
                "has_sentiment": signals.sentiment_score is not None,
                "competitor_count": len(signals.competitor_prices),
            },
            session_backed=self.db is not None and (user_id is not None or product_id is not None),
        )

    async def calculate(
        self,
        signals: MarketSignals,
        price_impacts: dict,
        triggered_rule_type: str | None = None,
        user_id: UUID | None = None,
        product_id: UUID | None = None,
    ) -> Decimal:
        """The confidence in force (CONFIDENCE_HISTORY_MODE): evaluate(...).overall."""
        result = await self.evaluate(
            signals, price_impacts, triggered_rule_type, user_id=user_id, product_id=product_id
        )
        return result.overall

    def _score_data_quality(self, signals: MarketSignals) -> Decimal:
        """Score based on amount and completeness of data."""
        score = Decimal("0.0")

        if signals.mention_count_24h >= self.MIN_MENTIONS_FOR_HIGH_CONFIDENCE:
            score += Decimal("0.4")
        elif signals.mention_count_24h >= self.MIN_MENTIONS_FOR_MEDIUM_CONFIDENCE:
            score += Decimal("0.25")
        elif signals.mention_count_24h > 0:
            score += Decimal("0.1")

        if signals.sentiment_score is not None:
            score += Decimal("0.2")
            if signals.sentiment_change_24h is not None:
                score += Decimal("0.1")

        if signals.competitor_prices:
            if len(signals.competitor_prices) >= 3:
                score += Decimal("0.3")
            elif len(signals.competitor_prices) >= 1:
                score += Decimal("0.2")

        return min(score, Decimal("1.0"))

    def _score_signal_agreement(self, price_impacts: dict) -> Decimal:
        """
        Score based on whether signals agree on direction: the snapshot's reading, unchanged.

        It counts only {"contribution_percent": n} entries, which production never builds
        (SignalProcessor.calculate_price_impact returns numbers), so it is 0.5 for every
        recommendation; and a tie scores 0.6. The session-backed confidence reads the impacts
        with _score_impact_agreement() (review E-M1).
        """
        contributions = []

        for key, impact in price_impacts.items():
            if key == "total_contribution_percent":
                continue
            if isinstance(impact, dict) and "contribution_percent" in impact:
                contributions.append(impact["contribution_percent"])

        if not contributions:
            return Decimal("0.5")

        positive = sum(1 for c in contributions if c > 0)
        negative = sum(1 for c in contributions if c < 0)

        total = len(contributions)

        if positive == total or negative == total:
            return Decimal("1.0")

        majority = max(positive, negative)
        agreement_ratio = majority / total

        if agreement_ratio >= 0.75:
            return Decimal("0.8")
        elif agreement_ratio >= 0.5:
            return Decimal("0.6")
        else:
            return Decimal("0.3")

    def _score_impact_agreement(self, price_impacts: dict) -> Decimal:
        """
        Signal agreement of the session-backed confidence (review E-M1), on the impacts as
        SignalProcessor.calculate_price_impact() builds them: one signed number per signal
        (sentiment, volume, viral, trend), in percent. An entry {"contribution_percent": n} counts
        as n; the total, a zero, a non-number and an infinite or NaN value point nowhere.

          * fewer than two signals with a direction: nothing to agree with, 0.5 (neutral);
          * all one way: 1.0; three in four or more one way: 0.8; another majority: 0.6;
          * as many one way as the other: 0.3. (The snapshot's reading scores such a tie 0.6,
            above neutral.)
        """
        if not isinstance(price_impacts, dict):
            return NEUTRAL

        directions: list[bool] = []
        for key, impact in price_impacts.items():
            if key == "total_contribution_percent":
                continue
            if isinstance(impact, dict):
                impact = impact.get("contribution_percent")
            number = _signed_number(impact)
            if number is None or number == 0:
                continue
            directions.append(number > 0)

        if len(directions) < 2:
            return NEUTRAL

        up = sum(directions)
        down = len(directions) - up
        if up == 0 or down == 0:
            return Decimal("1.0")
        if up == down:
            return Decimal("0.3")
        if Decimal(max(up, down)) / Decimal(len(directions)) >= Decimal("0.75"):
            return Decimal("0.8")
        return Decimal("0.6")

    def _score_rule_confidence(self, rule_type: str | None, signals: MarketSignals) -> Decimal:
        """Score based on rule type and supporting data."""

        if rule_type is None:
            return Decimal("0.5")

        if rule_type == "sentiment_threshold":
            if signals.mention_count_24h >= self.MIN_MENTIONS_FOR_HIGH_CONFIDENCE:
                return Decimal("0.9")
            elif signals.mention_count_24h >= self.MIN_MENTIONS_FOR_MEDIUM_CONFIDENCE:
                return Decimal("0.7")
            return Decimal("0.5")

        elif rule_type == "competitor_relative":
            if signals.competitor_prices:
                return Decimal("0.95")
            return Decimal("0.3")

        elif rule_type == "time_based":
            return Decimal("1.0")

        elif rule_type == "volume_surge":
            if signals.mention_baseline > 0:
                surge_ratio = signals.mention_count_24h / signals.mention_baseline
                if surge_ratio >= 3.0:
                    return Decimal("0.9")
                elif surge_ratio >= 2.0:
                    return Decimal("0.75")
                return Decimal("0.6")
            return Decimal("0.5")

        elif rule_type == "viral_detection":
            # Ten times what counts as viral, or five times (SignalProcessor). Reddit tells no reach.
            if signals.viral_reach >= 100000 or signals.viral_engagement >= 10000:
                return Decimal("0.9")
            elif signals.viral_reach >= 50000 or signals.viral_engagement >= 5000:
                return Decimal("0.75")
            return Decimal("0.6")

        return Decimal("0.5")

    async def _score_historical_accuracy(self, rule_type: str | None, user_id: UUID | None) -> Decimal:
        """
        Score based on historical accuracy of this rule type: the POSITIVE share of the
        merchant's labelled outcomes of the rule type in the last 90 days, 0.5 with fewer than
        five (OutcomeService). One read; its error is raised (see the module docstring).
        """

        if not self.db or not rule_type or not user_id:
            return Decimal("0.5")

        from services.pricing.outcome_service import OutcomeService

        service = OutcomeService(self.db)
        return await service.get_historical_accuracy_for_rule_type(user_id, rule_type)

    def _stability_score(self, volatility: Volatility) -> Decimal:
        """
        Market stability from the volatility reading. Without a sample on either side: 0.5,
        neutral (as without a session). Up to 5 % combined: 1.0; 15 % or more: 0.3; linear in
        between, to the hundredth.

        Low volatility = high confidence (stable market)
        High volatility = low confidence (unpredictable market)
        """
        combined = volatility.combined
        if combined is None:
            return NEUTRAL
        if combined <= self.LOW_VOLATILITY_THRESHOLD:
            return Decimal("1.0")  # Very stable
        if combined >= self.HIGH_VOLATILITY_THRESHOLD:
            return Decimal("0.3")  # Very volatile
        # Linear interpolation between thresholds
        range_size = self.HIGH_VOLATILITY_THRESHOLD - self.LOW_VOLATILITY_THRESHOLD
        position = (combined - self.LOW_VOLATILITY_THRESHOLD) / range_size
        score = Decimal("1.0") - (position * Decimal("0.7"))
        return score.quantize(_CENT)

    async def measure_volatility(
        self,
        product_id: UUID | None,
        *,
        user_id: UUID | None,
        include_sentiment: bool = True,
    ) -> Volatility:
        """
        The product's volatility from real samples (see Volatility): its price history recorded
        under `user_id` (the product's owner; nothing is read without it), and its sentiment
        unless include_sentiment is False. Without a session or a product: no sample.
        At most two reads; their errors are raised (see the module docstring).
        """
        if self.db is None or product_id is None:
            return Volatility()
        price = None
        if user_id is not None:
            price = await self._calculate_price_volatility(product_id, user_id=user_id)
        sentiment = await self._calculate_sentiment_volatility(product_id) if include_sentiment else None
        return Volatility(price=price, sentiment=sentiment)

    async def _calculate_price_volatility(self, product_id: UUID, *, user_id: UUID, days: int = 14) -> Decimal | None:
        """
        Price volatility as the coefficient of variation of the product's prices recorded under
        `user_id` (its owner: every writer of PriceHistory records the owner) in the last `days`,
        capped at 0.5, to the hundredth. None with fewer than 3 changes or a mean of zero: too few
        samples measure nothing (until 2026-12-16 they counted as stable, 0.05). Fetches the
        prices only, not whole rows (every generation reads them).
        """
        from models.price_history import PriceHistory

        cutoff = datetime.now(UTC) - timedelta(days=days)

        result = await self.db.execute(
            select(PriceHistory.new_price)
            .where(
                PriceHistory.product_id == product_id,
                PriceHistory.user_id == user_id,
                PriceHistory.created_at >= cutoff,
            )
            .order_by(PriceHistory.created_at.desc())
        )
        # Get price changes
        prices = list(result.scalars().all())

        if len(prices) < MIN_PRICE_SAMPLES:
            return None  # Not enough data: no measure

        # Calculate mean
        mean_price = sum(prices) / len(prices)
        if mean_price == 0:
            return None

        # Calculate standard deviation
        variance = sum((p - mean_price) ** 2 for p in prices) / len(prices)
        std_dev = variance ** Decimal("0.5")

        # Coefficient of variation
        cv = std_dev / mean_price

        # Cap at 0.5 (50% volatility is extreme)
        return min(cv, Decimal("0.5")).quantize(_CENT)

    async def _calculate_sentiment_volatility(self, product_id: UUID, days: int = 7) -> Decimal | None:
        """
        Sentiment volatility: half the standard deviation of the compound scores of the
        product's 100 latest scored posts written in the last `days` (scores run from -1 to 1), capped
        at 0.5, to the hundredth. None with fewer than 5 posts (until 2026-12-16: 0.05, "stable").
        It is the spread of the posts' scores, not a change over time. Fetches the scores only,
        not the posts' texts (every generation reads them).
        """
        from models.sentiment import Sentiment
        from models.social_mention import SocialMention

        cutoff = datetime.now(UTC) - timedelta(days=days)
        # As SignalProcessor._average_score (BUG-736): the time of the post, not that of its scoring.
        written_at = func.coalesce(SocialMention.published_at, Sentiment.analyzed_at)

        result = await self.db.execute(
            select(Sentiment.compound_score)
            .outerjoin(SocialMention, and_(SocialMention.product_id == product_id, SocialMention.url == Sentiment.url))
            .where(Sentiment.product_id == product_id, Sentiment.analyzed_at >= cutoff, written_at >= cutoff)
            .order_by(written_at.desc())
            .limit(100)
        )
        scores = list(result.scalars().all())

        if len(scores) < MIN_SENTIMENT_SAMPLES:
            return None  # Not enough data: no measure

        # Calculate mean
        mean_score = sum(scores) / len(scores)

        # Calculate standard deviation
        variance = sum((s - mean_score) ** 2 for s in scores) / len(scores)
        std_dev = variance ** Decimal("0.5")

        # Sentiment is -1 to 1, so normalize std_dev
        # Max possible std_dev is ~1 (if scores swing from -1 to 1)
        volatility = std_dev / Decimal("2")  # Normalize to 0-0.5 range

        return min(volatility, Decimal("0.5")).quantize(_CENT)

    async def get_confidence_breakdown(
        self,
        signals: MarketSignals,
        price_impacts: dict,
        triggered_rule_type: str | None = None,
        user_id: UUID | None = None,
        product_id: UUID | None = None,
    ) -> dict:
        """The breakdown of the confidence in force: evaluate(...).breakdown()."""
        result = await self.evaluate(
            signals, price_impacts, triggered_rule_type, user_id=user_id, product_id=product_id
        )
        return result.breakdown()

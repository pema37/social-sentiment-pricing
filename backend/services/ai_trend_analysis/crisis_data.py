"""The crisis detector's data for one of the merchant's products, from its stored sentiment.

BUG-544 (2026-12-21): GET /api/v1/crisis/analyze/stream gave the detector 24 hourly points made
up by generate_mock_data for whatever product the dashboard named: random scores and volumes,
sources picked at random and the text "Sample mention about <product>". The dashboard's crisis
page showed that analysis as the merchant's product sentiment. For a product of the merchant,
the points now come from the product's Sentiment rows:

- the window is the last WINDOW_HOURS hours, by analyzed_at (when the mention was fetched and
  scored; Sentiment keeps no posting time), as on the alerts crisis scan;
- one point per hour that has mentions: the mean compound score, the number of mentions, the
  most common source, and the text of the hour's most negative mention as its sample;
- the baseline (the "normal level" the detector compares with) is the mean compound score of
  the BASELINE_DAYS days before the window, or neutral (0.0) when the product has none.

Hours without mentions get no point: a made-up score for them would move the averages.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.product import Product
from models.sentiment import Sentiment
from services.ai_trend_analysis.crisis_detector import SentimentDataPoint

WINDOW_HOURS = 24
BASELINE_DAYS = 7
# The window's newest mentions, at most: the detector reads the last 50 points of the summary
# and 20 negative samples, so more rows change only the averages.
MAX_WINDOW_ROWS = 5000
# A sample is a post's text, shortened. More is read from the database than kept, because
# whitespace is collapsed before the text is cut.
SAMPLE_TEXT_LENGTH = 280
_SAMPLE_READ_LENGTH = 1000
UNKNOWN_SOURCE = "unknown"


@dataclass(frozen=True)
class CrisisData:
    """What the detector analyses for one product."""

    points: list[SentimentDataPoint]
    baseline: float
    mentions: int


def _as_utc(value: datetime) -> datetime:
    """A stored time in UTC; one without a zone is taken as UTC, as the column stores UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _sample(text: object) -> str | None:
    """A post's text with its whitespace collapsed, cut to SAMPLE_TEXT_LENGTH; None when empty."""
    if not isinstance(text, str):
        return None
    collapsed = " ".join(text.split())
    if not collapsed:
        return None
    if len(collapsed) <= SAMPLE_TEXT_LENGTH:
        return collapsed
    return collapsed[: SAMPLE_TEXT_LENGTH - 1].rstrip() + "…"


def _source(value: object) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return text or UNKNOWN_SOURCE


def hourly_points(rows: Iterable[tuple[datetime, Decimal | float, str | None, str | None]]) -> list[SentimentDataPoint]:
    """
    One point per hour (UTC) of (analyzed_at, compound_score, source, text) rows, oldest first.

    A row without a time or a score is left out. Ties between sources go to the first name in
    alphabetical order, so the same rows always give the same point.
    """
    hours: dict[datetime, list[tuple[float, str, str | None]]] = {}
    for analyzed_at, score, source, text in rows:
        if not isinstance(analyzed_at, datetime) or score is None:
            continue
        hour = _as_utc(analyzed_at).replace(minute=0, second=0, microsecond=0)
        hours.setdefault(hour, []).append((float(score), _source(source), text))

    points = []
    for hour in sorted(hours):
        mentions = hours[hour]
        sources = Counter(source for _score, source, _text in mentions)
        most_common = max(sources.values())
        most_negative = min(mentions, key=lambda mention: mention[0])
        points.append(
            SentimentDataPoint(
                timestamp=hour,
                score=round(sum(score for score, _source, _text in mentions) / len(mentions), 3),
                volume=len(mentions),
                source=min(source for source, count in sources.items() if count == most_common),
                sample_text=_sample(most_negative[2]),
            )
        )
    return points


class CrisisDataService:
    """Reads a product's stored sentiment for the crisis detector."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def product_of(self, user_id: UUID, product_id: UUID) -> Product | None:
        """The product, when it belongs to the user; None otherwise (also for another user's)."""
        result = await self.session.execute(select(Product).where(Product.id == product_id, Product.user_id == user_id))
        return result.scalar_one_or_none()

    async def crisis_data(self, product_id: UUID, now: datetime | None = None) -> CrisisData:
        """The product's points over the last WINDOW_HOURS hours, and its baseline before them."""
        now = _as_utc(now) if now is not None else datetime.now(UTC)
        window_start = now - timedelta(hours=WINDOW_HOURS)
        baseline_start = window_start - timedelta(days=BASELINE_DAYS)

        window = await self.session.execute(
            select(
                Sentiment.analyzed_at,
                Sentiment.compound_score,
                Sentiment.source,
                func.substr(Sentiment.raw_text, 1, _SAMPLE_READ_LENGTH),
            )
            .where(Sentiment.product_id == product_id)
            .where(Sentiment.analyzed_at >= window_start)
            .where(Sentiment.analyzed_at <= now)
            .order_by(Sentiment.analyzed_at.desc())
            .limit(MAX_WINDOW_ROWS)
        )
        points = hourly_points(tuple(row) for row in window.all())

        before = await self.session.execute(
            select(func.avg(Sentiment.compound_score))
            .where(Sentiment.product_id == product_id)
            .where(Sentiment.analyzed_at >= baseline_start)
            .where(Sentiment.analyzed_at < window_start)
        )
        average = before.scalar_one_or_none()

        return CrisisData(
            points=points,
            baseline=round(float(average), 3) if average is not None else 0.0,
            mentions=sum(point.volume for point in points),
        )

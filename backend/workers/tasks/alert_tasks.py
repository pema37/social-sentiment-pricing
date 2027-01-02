# backend/workers/tasks/alert_tasks.py
"""
The scheduled alert evaluator (BUG-390, 2026-12-16).

Nothing created alerts: AlertGenerator had no caller. The task "alerts.evaluate_configurations"
(beat entry "evaluate-alerts" in workers/celery_app.py, every 5 minutes) now reads, for each
active alert configuration of an active merchant, the events of its type since the start of
its window and has AlertGenerator.create_digest() report the new ones in one alert, within the
configuration's cooldown and daily maximum and the hard limits. The alert is committed, then
announced on the merchant's dashboards and queued for its channels (notifications.dispatch_alert).

Alerts are opt-in: a merchant without an active configuration gets none, and a configuration
with no channel (both switches of a type off in the notification settings) makes none. The
window starts the configuration's cooldown plus 10 minutes ago (at least an hour, at most a day), or
10 minutes before its last alert when that is earlier, at most eight days ago: the next alert reports
what the cooldown or a daily maximum held back. Never before the configuration was created: no
backfill (services/notification/alert_rules.py).

Events, from committed rows:
  * competitor_price_change: competitor_price_history rows of the merchant's active products
    and competitors (observed_at in the window), by the configuration's threshold;
  * price_recommendation: PENDING recommendations created in the window;
  * price_applied: price_history rows of applied recommendations (change_reason
    recommendation_applied) in the window;
  * sentiment_drop / sentiment_spike / volume_surge: a shift between the last 24 h and the
    24 h before, from sentiments / social_mentions, without the mock collector's rows, for a
    configuration at least a day old (no backfill). Off: SENTIMENT_ALERTS_ENABLED.
    viral_mention, trend_detected and anomaly_detected have no detector yet: their
    configurations make no alert.

The three price producers apply the threshold in SQL too, so that changes under it never take
the place of one over it, and read the window oldest first, PAGE_ROWS rows at a time (each page
after the last row read), skipping the events the configuration has reported already. They stop
at one event more than an alert reports (MAX_EVENTS_PER_ALERT + 1), at the end of the window, or
after MAX_SCANNED_ROWS rows. With more new events than an alert reports, it reports the oldest
and says there are more ("500+ ..."). The next alert, after the cooldown, reports those that are
still in its window by then; the older ones are not reported, or a large shop's alerts would fall
further and further behind.

One configuration that fails is rolled back, logged by the type of the error and counted; the
others go on. When all of them fail, the run has failed (BUG-940).
"""

import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Numeric, Select, and_, case, func, literal, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.alert import Alert, AlertConfiguration
from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User
from services.notification import alert_rules
from services.notification.alert_generator import MAX_EVENTS_PER_ALERT, AlertGenerator
from services.notification.alert_rules import AlertEvent, Thresholds
from workers.celery_app import celery_app
from workers.event_loop import run_async

logger = logging.getLogger(__name__)

# Sentiment-type alerts read social data. Until 2026-12-11 it was the mock collector's; since then
# ingestion stores real Reddit posts only, where Reddit's credentials are set
# (workers/tasks/ingestion_tasks.py). When these alerts go on is the owner's decision.
SENTIMENT_ALERTS_ENABLED = False

# The price producers read the rows of the window oldest first, PAGE_ROWS at a time (each page
# after the last row of the one before), and stop once they hold EVENTS_WANTED new events (one
# more than an alert reports, so that it can say there are more), when the rows run out, or
# after MAX_SCANNED_ROWS rows.
PAGE_ROWS = 500
MAX_SCANNED_ROWS = 5000
EVENTS_WANTED = MAX_EVENTS_PER_ALERT + 1
# The SQL threshold lets through changes this much under it (as a fraction of the price, or an
# amount): alert_rules.price_change_qualifies decides on every row it lets through.
_SQL_MARGIN = Decimal("0.000001")

# The rows the mock collector made (reddit_service's canned posts): never evidence.
_MOCK_SENTIMENT_URL = "%/comments/mock\\_%"
_MOCK_MENTION_SOURCE_ID = "mock\\_%"

# (session, user_id, since, now, thresholds, product_ids, reported event keys) -> events
Producer = Callable[
    [AsyncSession, UUID, datetime, datetime, Thresholds, frozenset[UUID] | None, frozenset[str]],
    Awaitable[list[AlertEvent]],
]


def _session_maker():
    """The sessions of a run: a NullPool engine of their own, as the notification tasks use."""
    from workers.tasks.notification_tasks import _get_task_session_maker

    return _get_task_session_maker()


@celery_app.task(name="alerts.evaluate_configurations", soft_time_limit=240, time_limit=300)
def evaluate_alert_configurations() -> dict[str, int]:
    """Turn the active alert configurations into alerts (every 5 minutes)."""
    return run_async(_evaluate())


async def _evaluate(now: datetime | None = None) -> dict[str, int]:
    """One run over every active configuration of an active user; a summary of what it did."""
    now = alert_rules.as_utc(now or datetime.now(UTC))
    summary = {"configurations": 0, "alerts": 0, "failed": 0}
    async with _session_maker()() as session:
        result = await session.execute(
            select(AlertConfiguration.id)
            .join(User, User.id == AlertConfiguration.user_id)
            .where(AlertConfiguration.is_active.is_(True), User.is_active.is_(True))
            .order_by(AlertConfiguration.created_at)
        )
        configuration_ids = list(result.scalars().all())

        for configuration_id in configuration_ids:
            summary["configurations"] += 1
            try:
                config = await session.get(AlertConfiguration, configuration_id)
                alert = await _evaluate_configuration(session, config, now) if config is not None else None
            except SoftTimeLimitExceeded:
                raise
            except Exception as exc:
                summary["failed"] += 1
                last_failure = exc
                logger.warning("Alert configuration %s not evaluated (%s)", configuration_id, type(exc).__name__)
                await session.rollback()
            else:
                if alert is not None:
                    summary["alerts"] += 1
            finally:
                session.expunge_all()

    logger.info("Alert configurations evaluated: %s", summary)
    if summary["failed"] and summary["failed"] == summary["configurations"]:
        raise last_failure  # it did nothing: a failed run, for workers/schedule_watch.py and Sentry
    return summary


async def _evaluate_configuration(session: AsyncSession, config: AlertConfiguration, now: datetime) -> Alert | None:
    """The alert `config` makes at `now`, if any (committed and queued for its channels)."""
    alert_type = alert_rules.alert_type_value(config.alert_type)
    if not config.is_active:
        return None
    if not config.channels:  # every channel switched off (the notification settings save none)
        return None
    if alert_type in alert_rules.SENTIMENT_ALERT_TYPES:
        if not SENTIMENT_ALERTS_ENABLED:
            return None
        if not alert_rules.sentiment_window_after_creation(config.created_at, now):  # no backfill
            return None
    producer = _PRODUCERS.get(alert_type)
    if producer is None:  # no detector for this type yet
        return None
    if _in_cooldown(config, now):
        return None
    product_ids = _product_filter(config.product_ids)
    if product_ids is not None and not product_ids:  # its products were deleted, or cannot exist
        return None

    since = alert_rules.window_start(now, config.cooldown_minutes, config.created_at, config.last_triggered_at)
    thresholds = alert_rules.parse_thresholds(alert_type, config.conditions)
    generator = AlertGenerator(session)
    reported = frozenset(await generator.reported_event_keys(config, now, since))
    events = await producer(session, config.user_id, since, now, thresholds, product_ids, reported)
    if not events:
        return None
    return await generator.create_digest(config, events, now=now)


def _in_cooldown(config: AlertConfiguration, now: datetime) -> bool:
    if not config.last_triggered_at:
        return False
    minutes = config.cooldown_minutes if isinstance(config.cooldown_minutes, int) else 0
    return now < alert_rules.as_utc(config.last_triggered_at) + timedelta(minutes=max(minutes, 0))


def _product_filter(values: Iterable[Any] | None) -> frozenset[UUID] | None:
    """The products a configuration is limited to; None for every product."""
    if values is None:
        return None
    products = set()
    for value in values:
        try:
            products.add(value if isinstance(value, UUID) else UUID(str(value)))
        except ValueError:
            continue
    return frozenset(products)


# =====================================================================
# Producers: the events of one merchant in [since, now]
# =====================================================================


def _sql_number(value: Decimal) -> Any:
    """`value` less _SQL_MARGIN, bound as an exact NUMERIC."""
    return literal(value - _SQL_MARGIN, Numeric())


def _change_can_qualify(old: Any, new: Any, thresholds: Thresholds) -> Any:
    """
    SQL: the price changes from `old` to `new` that can reach `thresholds`, so that the changes
    under them never take a place in the pages read. alert_rules.price_change_qualifies decides
    on each row this lets through.
    """
    change = func.abs(new - old, type_=Numeric())
    clauses = [old > Decimal(0), new >= Decimal(0), new != old]
    if thresholds.percent > 0:
        clauses.append(change >= old * _sql_number(Decimal(repr(thresholds.percent)) / 100))
    if thresholds.value is not None and thresholds.value > 0:
        clauses.append(change >= _sql_number(Decimal(repr(thresholds.value))))
    return and_(*clauses)


async def _collect(
    session: AsyncSession,
    stmt: Select,
    order: tuple[Any, Any],
    to_event: Callable[[Any], AlertEvent | None],
    reported: frozenset[str],
) -> list[AlertEvent]:
    """
    The events `to_event` makes of the rows of `stmt`, but those in `reported`. The rows are
    read oldest first by `order` (a time column and the row's own id), PAGE_ROWS at a time, each
    page after the last row of the one before (not at an offset: a row that leaves the window
    meanwhile, such as a recommendation the merchant approves, makes no other row skipped),
    until EVENTS_WANTED events, the end of the rows, or MAX_SCANNED_ROWS rows.
    """
    time_column, id_column = order
    stmt = stmt.add_columns(time_column.label("page_time"), id_column.label("page_id")).order_by(time_column, id_column)
    events: list[AlertEvent] = []
    scanned = 0
    after: tuple[Any, Any] | None = None
    while scanned < MAX_SCANNED_ROWS:
        page = min(PAGE_ROWS, MAX_SCANNED_ROWS - scanned)
        query = stmt
        if after is not None:
            last_time, last_id = after
            query = query.where(or_(time_column > last_time, and_(time_column == last_time, id_column > last_id)))
        rows = (await session.execute(query.limit(page))).all()
        for row in rows:
            *fields, _, _ = row  # without the two order columns
            event = to_event(fields)
            if event is not None and event.key not in reported:
                events.append(event)
                if len(events) >= EVENTS_WANTED:
                    return events
        scanned += len(rows)
        if len(rows) < page:
            return events
        after = (rows[-1][-2], rows[-1][-1])
    logger.info("Alert events: stopped reading a window after %s rows", MAX_SCANNED_ROWS)
    return events


async def _competitor_price_changes(
    session: AsyncSession,
    user_id: UUID,
    since: datetime,
    now: datetime,
    thresholds: Thresholds,
    product_ids: frozenset[UUID] | None,
    reported: frozenset[str],
) -> list[AlertEvent]:
    stmt = (
        select(
            CompetitorPriceHistory.id,
            CompetitorPriceHistory.old_price,
            CompetitorPriceHistory.new_price,
            CompetitorPriceHistory.currency,
            CompetitorPriceHistory.observed_at,
            CompetitorProduct.product_id,
            CompetitorProduct.competitor_id,
            Product.name,
            Competitor.name,
        )
        .join(CompetitorProduct, CompetitorProduct.id == CompetitorPriceHistory.competitor_product_id)
        .join(Product, Product.id == CompetitorProduct.product_id)
        .join(Competitor, Competitor.id == CompetitorProduct.competitor_id)
        .where(
            Product.user_id == user_id,
            Competitor.user_id == user_id,
            Product.is_active.is_(True),
            CompetitorProduct.is_active.is_(True),
            Competitor.is_active.is_(True),
            CompetitorPriceHistory.observed_at >= since,
            _change_can_qualify(CompetitorPriceHistory.old_price, CompetitorPriceHistory.new_price, thresholds),
        )
    )
    if product_ids is not None:
        stmt = stmt.where(CompetitorProduct.product_id.in_(product_ids))

    def to_event(row: Any) -> AlertEvent | None:
        row_id, old, new, currency, observed_at, product_id, competitor_id, product_name, competitor_name = row
        if not alert_rules.price_change_qualifies(old, new, thresholds):
            return None
        return AlertEvent(
            key=alert_rules.competitor_change_key(row_id),
            alert_type=alert_rules.COMPETITOR_PRICE_CHANGE,
            occurred_at=observed_at,
            product_id=product_id,
            product_name=product_name,
            competitor_id=competitor_id,
            competitor_name=competitor_name,
            old_value=alert_rules.to_float(old),
            new_value=alert_rules.to_float(new),
            change_percent=alert_rules.change_percent(old, new),
            currency=currency,
        )

    order = (CompetitorPriceHistory.observed_at, CompetitorPriceHistory.id)
    return await _collect(session, stmt, order, to_event, reported)


async def _price_recommendations(
    session: AsyncSession,
    user_id: UUID,
    since: datetime,
    now: datetime,
    thresholds: Thresholds,
    product_ids: frozenset[UUID] | None,
    reported: frozenset[str],
) -> list[AlertEvent]:
    stmt = (
        select(
            PriceRecommendation.id,
            PriceRecommendation.product_id,
            PriceRecommendation.current_price,
            PriceRecommendation.recommended_price,
            PriceRecommendation.confidence_score,
            PriceRecommendation.created_at,
            PriceRecommendation.factors["currency"].as_string(),
            Product.name,
        )
        .join(Product, Product.id == PriceRecommendation.product_id)
        .where(
            PriceRecommendation.user_id == user_id,
            Product.user_id == user_id,
            Product.is_active.is_(True),
            PriceRecommendation.status == RecommendationStatus.PENDING,
            PriceRecommendation.created_at >= since,
            _change_can_qualify(PriceRecommendation.current_price, PriceRecommendation.recommended_price, thresholds),
        )
    )
    if product_ids is not None:
        stmt = stmt.where(PriceRecommendation.product_id.in_(product_ids))

    def to_event(row: Any) -> AlertEvent | None:
        row_id, product_id, current, recommended, confidence, created_at, currency, product_name = row
        if not alert_rules.price_change_qualifies(current, recommended, thresholds):
            return None
        return AlertEvent(
            key=alert_rules.recommendation_key(row_id),
            alert_type=alert_rules.PRICE_RECOMMENDATION,
            occurred_at=created_at,
            product_id=product_id,
            product_name=product_name,
            recommendation_id=row_id,
            old_value=alert_rules.to_float(current),
            new_value=alert_rules.to_float(recommended),
            change_percent=alert_rules.change_percent(current, recommended),
            currency=currency,
            confidence=alert_rules.to_float(confidence),
        )

    order = (PriceRecommendation.created_at, PriceRecommendation.id)
    return await _collect(session, stmt, order, to_event, reported)


async def _prices_applied(
    session: AsyncSession,
    user_id: UUID,
    since: datetime,
    now: datetime,
    thresholds: Thresholds,
    product_ids: frozenset[UUID] | None,
    reported: frozenset[str],
) -> list[AlertEvent]:
    stmt = (
        select(
            PriceHistory.id,
            PriceHistory.product_id,
            PriceHistory.old_price,
            PriceHistory.new_price,
            PriceHistory.created_at,
            PriceHistory.recommendation_id,
            PriceRecommendation.id,
            PriceRecommendation.reviewed_by,
            PriceRecommendation.factors["currency"].as_string(),
            Product.name,
        )
        .join(Product, Product.id == PriceHistory.product_id)
        .outerjoin(PriceRecommendation, PriceRecommendation.id == PriceHistory.recommendation_id)
        .where(
            PriceHistory.user_id == user_id,
            Product.user_id == user_id,
            PriceHistory.change_reason == ChangeReason.RECOMMENDATION_APPLIED.value,
            PriceHistory.created_at >= since,
            _change_can_qualify(PriceHistory.old_price, PriceHistory.new_price, thresholds),
        )
    )
    if product_ids is not None:
        stmt = stmt.where(PriceHistory.product_id.in_(product_ids))

    def to_event(row: Any) -> AlertEvent | None:
        row_id, product_id, old, new, created_at, recommendation_id, found, reviewed_by, currency, product_name = row
        if not alert_rules.price_change_qualifies(old, new, thresholds):
            return None
        return AlertEvent(
            key=alert_rules.price_applied_key(row_id),
            alert_type=alert_rules.PRICE_APPLIED,
            occurred_at=created_at,
            product_id=product_id,
            product_name=product_name,
            recommendation_id=recommendation_id,
            old_value=alert_rules.to_float(old),
            new_value=alert_rules.to_float(new),
            change_percent=alert_rules.change_percent(old, new),
            currency=currency,
            # applied with no merchant review: automatically (approval_service)
            automatic=(reviewed_by is None) if found is not None else None,
        )

    order = (PriceHistory.created_at, PriceHistory.id)
    return await _collect(session, stmt, order, to_event, reported)


async def _sentiment_shifts(
    alert_type: str,
    session: AsyncSession,
    user_id: UUID,
    now: datetime,
    thresholds: Thresholds,
    product_ids: frozenset[UUID] | None,
) -> list[AlertEvent]:
    """sentiment_drop / sentiment_spike: the mean score of the last 24 h against the 24 h before."""
    window = alert_rules.SENTIMENT_WINDOW
    current = Sentiment.analyzed_at >= now - window
    previous = and_(Sentiment.analyzed_at >= now - 2 * window, Sentiment.analyzed_at < now - window)
    stmt = (
        select(
            Product.id,
            Product.name,
            func.avg(case((previous, Sentiment.compound_score))),
            func.count(case((previous, Sentiment.id))),
            func.avg(case((current, Sentiment.compound_score))),
            func.count(case((current, Sentiment.id))),
        )
        .join(Product, Product.id == Sentiment.product_id)
        .where(
            Product.user_id == user_id,
            Product.is_active.is_(True),
            Sentiment.analyzed_at >= now - 2 * window,
            Sentiment.analyzed_at <= now,
            or_(Sentiment.url.is_(None), not_(Sentiment.url.like(_MOCK_SENTIMENT_URL, escape="\\"))),
        )
        .group_by(Product.id, Product.name)
    )
    if product_ids is not None:
        stmt = stmt.where(Product.id.in_(product_ids))

    events = []
    for product_id, product_name, previous_mean, previous_count, current_mean, current_count in (
        await session.execute(stmt)
    ).all():
        if not alert_rules.sentiment_shift_qualifies(
            alert_type, previous_mean, current_mean, previous_count, current_count, thresholds
        ):
            continue
        old, new = alert_rules.to_float(previous_mean), alert_rules.to_float(current_mean)
        events.append(
            AlertEvent(
                key=alert_rules.sentiment_key(alert_type, product_id, now.date()),
                alert_type=alert_type,
                occurred_at=now,
                product_id=product_id,
                product_name=product_name,
                old_value=old,
                new_value=new,
                change_percent=(new - old) * 100,
                samples=current_count,
            )
        )
    return events


# The sentiment producers make one event a product a day; create_digest() drops those reported.
# _evaluate_configuration() runs them only for a configuration at least a day old (no backfill).
async def _sentiment_drops(session, user_id, since, now, thresholds, product_ids, reported):
    return await _sentiment_shifts(alert_rules.SENTIMENT_DROP, session, user_id, now, thresholds, product_ids)


async def _sentiment_spikes(session, user_id, since, now, thresholds, product_ids, reported):
    return await _sentiment_shifts(alert_rules.SENTIMENT_SPIKE, session, user_id, now, thresholds, product_ids)


async def _volume_surges(
    session: AsyncSession,
    user_id: UUID,
    since: datetime,
    now: datetime,
    thresholds: Thresholds,
    product_ids: frozenset[UUID] | None,
    reported: frozenset[str],
) -> list[AlertEvent]:
    """volume_surge: the mentions of the last 24 h against the 24 h before."""
    window = alert_rules.SENTIMENT_WINDOW
    moment = func.coalesce(SocialMention.published_at, SocialMention.collected_at)
    stmt = (
        select(
            Product.id,
            Product.name,
            func.count(case((moment < now - window, SocialMention.id))),
            func.count(case((moment >= now - window, SocialMention.id))),
        )
        .join(Product, Product.id == SocialMention.product_id)
        .where(
            SocialMention.user_id == user_id,
            Product.user_id == user_id,
            Product.is_active.is_(True),
            moment >= now - 2 * window,
            moment <= now,
            not_(SocialMention.source_id.like(_MOCK_MENTION_SOURCE_ID, escape="\\")),
        )
        .group_by(Product.id, Product.name)
    )
    if product_ids is not None:
        stmt = stmt.where(Product.id.in_(product_ids))

    events = []
    for product_id, product_name, previous_count, current_count in (await session.execute(stmt)).all():
        if not alert_rules.volume_surge_qualifies(previous_count, current_count, thresholds):
            continue
        events.append(
            AlertEvent(
                key=alert_rules.sentiment_key(alert_rules.VOLUME_SURGE, product_id, now.date()),
                alert_type=alert_rules.VOLUME_SURGE,
                occurred_at=now,
                product_id=product_id,
                product_name=product_name,
                old_value=float(previous_count),
                new_value=float(current_count),
                change_percent=(current_count - previous_count) / previous_count * 100,
            )
        )
    return events


_PRODUCERS: dict[str, Producer] = {
    alert_rules.COMPETITOR_PRICE_CHANGE: _competitor_price_changes,
    alert_rules.PRICE_RECOMMENDATION: _price_recommendations,
    alert_rules.PRICE_APPLIED: _prices_applied,
    alert_rules.SENTIMENT_DROP: _sentiment_drops,
    alert_rules.SENTIMENT_SPIKE: _sentiment_spikes,
    alert_rules.VOLUME_SURGE: _volume_surges,
}

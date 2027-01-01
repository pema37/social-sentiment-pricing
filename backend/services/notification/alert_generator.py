# backend/services/notification/alert_generator.py
"""
Alert Generator Service.

Creates alerts from system events (sentiment drops, price recommendations,
competitor changes, trend detection) and triggers notifications.

CHANGED (2026-12-16, BUG-390): alerts are opt-in and limited, and sent once.
  * An alert is made only for an active alert configuration of the merchant that matches
    it; without one, nothing is made (before, every event made an alert with no limit).
  * create_digest() turns the new events of a configuration into one alert; the scheduled
    evaluator (workers/tasks/alert_tasks.py) calls it. An event already reported by an alert
    of the configuration (its key in data["event_keys"]) is not reported again.
  * Limits: the configuration's cooldown (counted from every alert made: last_triggered_at
    is set in the commit that stores the alert) and daily maximum, at most
    MAX_ALERTS_PER_CONFIG_PER_DAY a configuration and MAX_ALERTS_PER_USER_PER_DAY a merchant
    whatever the configuration says.
  * deliver_alert() sends an alert to its configuration's channels, once (it claims the alert
    by setting sent_at first) and never changes its status: an alert stays PENDING until the
    merchant acknowledges or resolves it. E-mail goes only to the account's own address
    (never channel_settings["email"]), once that is confirmed (BUG-914: until then the account
    gets a reminder to confirm it), at most MAX_ALERT_EMAILS_PER_USER_PER_DAY a day; Slack
    and webhooks only to the merchant's own URLs (never the application's Slack webhook).
    Both the dispatch task (notifications.dispatch_alert) and the fallback without Celery use it.
  * create_digest() reports at most MAX_EVENTS_PER_ALERT events; given more new ones, the alert
    reports the oldest and says there are more (title "500+ ...", data["more"]).
"""

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import func, select

from core.websocket import broadcast_alert
from models.alert import (
    Alert,
    AlertChannel,
    AlertConfiguration,
    AlertSeverity,
    AlertStatus,
    AlertType,
)
from services.notification import alert_rules
from services.notification.notification_dispatcher import NotificationDispatcher

logger = logging.getLogger(__name__)

# The longest a new alert waits on its realtime event. A publish to Redis takes
# milliseconds; this bound keeps a hung or unreachable Redis from holding up the caller
# (core.websocket's helpers swallow Redis errors but set no timeout of their own).
_BROADCAST_TIMEOUT_SECONDS = 1.0

# Hard limits, whatever a configuration says (BUG-390, 2026-12-16). Days are UTC days.
MAX_ALERTS_PER_CONFIG_PER_DAY = 50
MAX_ALERTS_PER_USER_PER_DAY = 100
MAX_ALERT_EMAILS_PER_USER_PER_DAY = 20
# How far back reported_event_keys() looks at least: a sentiment event has one key a day.
REPORTED_EVENTS_WINDOW = timedelta(hours=24)
# The most events one alert reports (the evaluator reads one more for a configuration, so that
# the alert can say there are more).
MAX_EVENTS_PER_ALERT = 500
_DEFAULT_MAX_PER_DAY = 10

EMAIL_NOT_CONFIRMED = (
    "The e-mail address is not confirmed. Open the link in the confirmation e-mail; "
    "Settings, Notifications sends a new one."
)


def _value(member: object) -> str:
    """The value of an enum member (or a string as it is)."""
    return alert_rules.alert_type_value(member)


def _utc_day_start(now: datetime) -> datetime:
    return alert_rules.as_utc(now).replace(hour=0, minute=0, second=0, microsecond=0)


def _channels_of(config: AlertConfiguration | None) -> list[str]:
    """The channels of a configuration, as values, each once; in-app when it names none it knows."""
    known = {_value(channel) for channel in AlertChannel}
    channels: list[str] = []
    for channel in (config.channels if config is not None else None) or []:
        name = _value(channel)
        if name in known and name not in channels:
            channels.append(name)
    return channels or [_value(AlertChannel.IN_APP)]


def _setting(settings: dict[str, Any], name: str) -> str | None:
    value = settings.get(name)
    return value.strip() if isinstance(value, str) and value.strip() else None


async def _alert_emails_sent_today(session: AsyncSession, user_id: UUID, alert_id: UUID, now: datetime) -> int:
    """How many alerts of the user went out by e-mail since the start of the UTC day (this one aside)."""
    result = await session.execute(
        select(Alert.channels_sent).where(
            Alert.user_id == user_id,
            Alert.sent_at >= _utc_day_start(now),
            Alert.id != alert_id,
        )
    )
    email = _value(AlertChannel.EMAIL)
    return sum(1 for channels in result.scalars().all() if channels and email in channels)


async def deliver_alert(
    session: AsyncSession,
    alert: Alert,
    config: AlertConfiguration | None,
    user: Any,
    *,
    dispatcher: NotificationDispatcher | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """
    Send `alert` to the channels of its configuration, once.

    Claims the alert first (sets sent_at where it is still unset, and commits): an alert
    another dispatch has claimed is skipped. Records channels_sent and channels_failed;
    never changes the status. Never raises for a channel that fails: it is recorded, by its
    reason or the type of the error, never the error's text.
    """
    now = now or datetime.now(UTC)
    alert_id = alert.id
    claimed = await session.execute(
        update(Alert)
        .where(Alert.id == alert_id, Alert.sent_at.is_(None))
        .values(sent_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        await session.commit()
        logger.info("Alert %s already sent; not sent again", alert_id)
        return {"alert_id": str(alert_id), "skipped": True, "reason": "already sent"}
    await session.commit()
    alert.sent_at = now

    dispatcher = dispatcher or NotificationDispatcher()
    settings = config.channel_settings if config is not None and isinstance(config.channel_settings, dict) else {}
    severity = _value(alert.severity)
    sent: list[str] = []
    failed: list[str] = []
    errors: dict[str, str] = {}

    for channel in _channels_of(config):
        error: str | None = None
        try:
            if channel == _value(AlertChannel.IN_APP):
                pass  # the alert itself, in the database
            elif channel == _value(AlertChannel.EMAIL):
                address = getattr(user, "email", None) if user is not None else None
                if not address:
                    error = "No e-mail address on the account"
                elif getattr(user, "email_verified_at", None) is None:
                    error = EMAIL_NOT_CONFIRMED
                    # Imported here: core.rate_limit looks for Redis once, when it is imported.
                    from services.notification.email_confirmation import remind_to_confirm

                    await remind_to_confirm(alert.user_id, address)
                elif await _alert_emails_sent_today(session, alert.user_id, alert_id, now) >= (
                    MAX_ALERT_EMAILS_PER_USER_PER_DAY
                ):
                    error = "Daily alert e-mail limit reached"
                else:
                    # Ends the transaction of the count: while SendGrid answers, no connection is held.
                    await session.commit()
                    result = await dispatcher.email_service.send_alert_email(
                        to_email=address,
                        subject=alert_rules.email_subject(alert.title),
                        alert_title=alert.title,
                        alert_message=alert.message,
                        alert_data=alert_rules.channel_alert_data(alert.data),
                        severity=severity,
                    )
                    error = None if result.success else "E-mail not sent"
            elif channel == _value(AlertChannel.SLACK):
                slack_url = _setting(settings, "slack_webhook_url")
                if slack_url is None:  # never the application's own Slack webhook
                    error = "No Slack webhook URL configured"
                else:
                    result = await dispatcher.slack_service.send_alert(
                        alert_title=alert.title,
                        alert_message=alert.message,
                        severity=severity,
                        webhook_url=slack_url,
                        alert_data=alert_rules.channel_alert_data(alert.data),
                    )
                    error = None if result.success else "Slack message not sent"
            elif channel == _value(AlertChannel.WEBHOOK):
                webhook_url = _setting(settings, "webhook_url")
                if webhook_url is None:
                    error = "No webhook URL configured"
                else:
                    result = await dispatcher.webhook_service.send_alert(
                        webhook_url=webhook_url,
                        alert_title=alert.title,
                        alert_message=alert.message,
                        severity=severity,
                        alert_type=_value(alert.alert_type),
                        alert_id=str(alert_id),
                        webhook_secret=_setting(settings, "webhook_secret"),
                        alert_data=alert_rules.webhook_alert_data(alert.data),
                    )
                    error = None if result.success else "Webhook not delivered"
        except Exception as exc:  # one channel never stops the others
            error = type(exc).__name__
        if error is None:
            sent.append(channel)
        else:
            failed.append(channel)
            errors[channel] = error

    alert.channels_sent = sent
    alert.channels_failed = failed
    session.add(alert)
    await session.commit()
    logger.info("Alert %s sent: channels_sent=%s channels_failed=%s", alert_id, sent, failed)
    return {"alert_id": str(alert_id), "channels_sent": sent, "channels_failed": failed, "errors": errors}


async def _broadcast_new_alert(alert: Alert) -> None:
    """Send new_alert to the owner's open dashboards once the alert is committed.

    Best effort: never raises and gives up after _BROADCAST_TIMEOUT_SECONDS.
    """
    try:
        data = {
            "id": str(alert.id),
            "alert_type": str(alert.alert_type),
            "severity": str(alert.severity),
            "title": alert.title,
            "message": alert.message,
            "product_id": str(alert.product_id) if alert.product_id else None,
            "created_at": alert.created_at.isoformat() if alert.created_at else None,
        }
        async with asyncio.timeout(_BROADCAST_TIMEOUT_SECONDS):
            await broadcast_alert(data, str(alert.user_id))
    except Exception as e:
        logger.warning(f"new_alert event not sent for alert {alert.id}: {type(e).__name__}")


class AlertGenerator:
    """
    Generates alerts from system events and dispatches notifications.

    Usage:
        generator = AlertGenerator(session)
        alert = await generator.generate_sentiment_alert(
            user_id=user.id,
            product_id=product.id,
            sentiment_score=-0.45,
            previous_score=0.12,
            mention_count=847
        )
    """

    def __init__(self, session: AsyncSession, use_celery: bool = True):
        """
        Initialize AlertGenerator.

        Args:
            session: Database session
            use_celery: If True, dispatch via Celery task (async).
                       If False, dispatch synchronously.
        """
        self.session = session
        self.dispatcher = NotificationDispatcher()
        self.use_celery = use_celery

    async def generate_sentiment_alert(
        self,
        user_id: UUID,
        product_id: UUID,
        product_name: str,
        sentiment_score: float,
        previous_score: float,
        mention_count: int = 0,
    ) -> Alert | None:
        """
        Generate alert for significant sentiment change.

        Args:
            user_id: Owner of the product
            product_id: Product with sentiment change
            product_name: Product name for message
            sentiment_score: Current sentiment score
            previous_score: Previous sentiment score
            mention_count: Number of mentions in period

        Returns:
            Created Alert or None if suppressed
        """
        change = sentiment_score - previous_score
        change_pct = abs(change) * 100

        # Determine severity based on change magnitude
        if abs(change) >= 0.5:
            severity = AlertSeverity.CRITICAL
        elif abs(change) >= 0.3:
            severity = AlertSeverity.HIGH
        elif abs(change) >= 0.15:
            severity = AlertSeverity.MEDIUM
        else:
            severity = AlertSeverity.LOW

        direction = "dropped" if change < 0 else "improved"

        title = f"Sentiment {direction.title()} for {product_name}"
        message = (
            f"Sentiment {direction} from {previous_score:.2f} to {sentiment_score:.2f} "
            f"({change_pct:.1f}% change) based on {mention_count} mentions."
        )

        alert_data = {
            "product_name": product_name,
            "current_score": sentiment_score,
            "previous_score": previous_score,
            "change": change,
            "change_percent": change_pct,
            "mention_count": mention_count,
        }

        return await self._create_and_dispatch(
            user_id=user_id,
            alert_type=AlertType.SENTIMENT_DROP if change < 0 else AlertType.SENTIMENT_SPIKE,
            severity=severity,
            title=title,
            message=message,
            alert_data=alert_data,
            product_id=product_id,
        )

    async def generate_price_recommendation_alert(
        self,
        user_id: UUID,
        product_id: UUID,
        product_name: str,
        current_price: float,
        recommended_price: float,
        confidence: float,
        recommendation_id: UUID,
        reasoning: str,
    ) -> Alert | None:
        """
        Generate alert for new price recommendation.
        """
        change_pct = ((recommended_price - current_price) / current_price) * 100 if current_price else 0.0
        direction = "increase" if change_pct > 0 else "decrease"

        # Severity based on confidence and change size
        if confidence >= 0.8 and abs(change_pct) >= 10:
            severity = AlertSeverity.HIGH
        elif confidence >= 0.6:
            severity = AlertSeverity.MEDIUM
        else:
            severity = AlertSeverity.LOW

        title = f"Price {direction.title()} Recommended for {product_name}"
        message = (
            f"Recommended {direction} from ${current_price:.2f} to ${recommended_price:.2f} "
            f"({change_pct:+.1f}%) with {confidence:.0%} confidence.\n\n{reasoning}"
        )

        alert_data = {
            "product_name": product_name,
            "current_price": current_price,
            "recommended_price": recommended_price,
            "change_percent": change_pct,
            "confidence": confidence,
        }

        return await self._create_and_dispatch(
            user_id=user_id,
            alert_type=AlertType.PRICE_RECOMMENDATION,
            severity=severity,
            title=title,
            message=message,
            alert_data=alert_data,
            product_id=product_id,
            recommendation_id=recommendation_id,
        )

    async def generate_price_applied_alert(
        self,
        user_id: UUID,
        product_id: UUID,
        product_name: str,
        old_price: float,
        new_price: float,
        recommendation_id: UUID | None = None,
        auto_applied: bool = False,
    ) -> Alert | None:
        """
        Generate alert when a price change is applied.
        """
        change_pct = ((new_price - old_price) / old_price) * 100 if old_price else 0.0
        direction = "increased" if change_pct > 0 else "decreased"

        severity = AlertSeverity.MEDIUM if auto_applied else AlertSeverity.LOW

        applied_by = "automatically" if auto_applied else "manually"
        title = f"Price {direction.title()} for {product_name}"
        message = f"Price was {applied_by} {direction} from ${old_price:.2f} to ${new_price:.2f} ({change_pct:+.1f}%)."

        alert_data = {
            "product_name": product_name,
            "old_price": old_price,
            "new_price": new_price,
            "change_percent": change_pct,
            "auto_applied": auto_applied,
        }

        return await self._create_and_dispatch(
            user_id=user_id,
            alert_type=AlertType.PRICE_APPLIED,
            severity=severity,
            title=title,
            message=message,
            alert_data=alert_data,
            product_id=product_id,
            recommendation_id=recommendation_id,
        )

    async def generate_competitor_alert(
        self,
        user_id: UUID,
        competitor_id: UUID,
        competitor_name: str,
        product_id: UUID | None,
        product_name: str,
        old_price: float,
        new_price: float,
    ) -> Alert | None:
        """
        Generate alert for competitor price change.
        """
        change_pct = ((new_price - old_price) / old_price) * 100 if old_price else 0.0
        direction = "increased" if change_pct > 0 else "decreased"

        # Larger changes are more important
        if abs(change_pct) >= 20:
            severity = AlertSeverity.HIGH
        elif abs(change_pct) >= 10:
            severity = AlertSeverity.MEDIUM
        else:
            severity = AlertSeverity.LOW

        title = f"Competitor Price Change: {competitor_name}"
        message = (
            f"{competitor_name} {direction} price for {product_name} "
            f"from ${old_price:.2f} to ${new_price:.2f} ({change_pct:+.1f}%)."
        )

        alert_data = {
            "competitor_name": competitor_name,
            "product_name": product_name,
            "old_price": old_price,
            "new_price": new_price,
            "change_percent": change_pct,
        }

        return await self._create_and_dispatch(
            user_id=user_id,
            alert_type=AlertType.COMPETITOR_PRICE_CHANGE,
            severity=severity,
            title=title,
            message=message,
            alert_data=alert_data,
            product_id=product_id,
            competitor_id=competitor_id,
        )

    async def generate_volume_surge_alert(
        self,
        user_id: UUID,
        product_id: UUID,
        product_name: str,
        current_volume: int,
        average_volume: int,
        surge_multiplier: float,
    ) -> Alert | None:
        """
        Generate alert for unusual mention volume.
        """
        if surge_multiplier >= 5:
            severity = AlertSeverity.HIGH
        elif surge_multiplier >= 3:
            severity = AlertSeverity.MEDIUM
        else:
            severity = AlertSeverity.LOW

        title = f"Volume Surge for {product_name}"
        message = (
            f"Mention volume is {surge_multiplier:.1f}x higher than average. "
            f"Current: {current_volume} mentions vs average: {average_volume}."
        )

        alert_data = {
            "product_name": product_name,
            "current_volume": current_volume,
            "average_volume": average_volume,
            "surge_multiplier": surge_multiplier,
        }

        return await self._create_and_dispatch(
            user_id=user_id,
            alert_type=AlertType.VOLUME_SURGE,
            severity=severity,
            title=title,
            message=message,
            alert_data=alert_data,
            product_id=product_id,
        )

    async def generate_trend_alert(
        self,
        user_id: UUID,
        product_id: UUID | None,
        product_name: str,
        trend_type: str,
        description: str,
        impact_score: float,
    ) -> Alert | None:
        """
        Generate alert for detected trend (viral content, seasonal, etc).
        """
        if impact_score >= 0.7:
            severity = AlertSeverity.HIGH
        elif impact_score >= 0.4:
            severity = AlertSeverity.MEDIUM
        else:
            severity = AlertSeverity.LOW

        title = f"Trend Detected: {trend_type.replace('_', ' ').title()}"
        message = f"{description}\n\nImpact score: {impact_score:.2f}"

        alert_data = {
            "product_name": product_name,
            "trend_type": trend_type,
            "impact_score": impact_score,
        }

        return await self._create_and_dispatch(
            user_id=user_id,
            alert_type=AlertType.TREND_DETECTED,
            severity=severity,
            title=title,
            message=message,
            alert_data=alert_data,
            product_id=product_id,
        )

    async def _create_and_dispatch(
        self,
        user_id: UUID,
        alert_type: AlertType,
        severity: AlertSeverity,
        title: str,
        message: str,
        alert_data: dict[str, Any],
        product_id: UUID | None = None,
        competitor_id: UUID | None = None,
        recommendation_id: UUID | None = None,
    ) -> Alert | None:
        """
        Create alert in database and dispatch to configured channels.

        Opt-in (BUG-390): None, and nothing stored, unless an active configuration of the
        user matches the alert and its limits allow one more.
        """
        config = await self._find_matching_config(
            user_id=user_id,
            alert_type=alert_type,
            product_id=product_id,
        )
        if config is None:
            logger.debug("No active alert configuration matches; no %s alert made", _value(alert_type))
            return None

        now = datetime.now(UTC)
        if not await self._check_limits(config, now=now):
            logger.debug("Alert of configuration %s suppressed by its limits", config.id)
            return None

        alert = Alert(
            user_id=user_id,
            configuration_id=config.id,
            alert_type=alert_type,
            severity=severity,
            title=alert_rules.clip_title(title),
            message=alert_rules.clip_message(message),
            product_id=product_id,
            competitor_id=competitor_id,
            recommendation_id=recommendation_id,
            data=alert_data,
            status=AlertStatus.PENDING,
        )
        return await self._store_and_dispatch(alert, config, now)

    async def create_digest(
        self,
        config: AlertConfiguration,
        events: Sequence[alert_rules.AlertEvent],
        *,
        now: datetime | None = None,
    ) -> Alert | None:
        """
        One alert reporting the events of `config` that no alert of it has reported yet.

        None when there is none, or when the configuration's cooldown or a daily limit holds
        it back (its events are then reported by a later run, while they are still in the
        evaluator's window). The events are reported oldest first, at most
        MAX_EVENTS_PER_ALERT; with more new events than that, the alert says so ("500+ ...",
        data["more"]) and the newer ones are left to a later run. product_id, competitor_id
        and recommendation_id are set when the alert reports a single event.
        """
        now = now or datetime.now(UTC)
        if not events or not await self._check_limits(config, now=now):
            return None

        oldest = min(alert_rules.as_utc(event.occurred_at) for event in events)
        reported = await self.reported_event_keys(config, now, oldest)
        fresh: list[alert_rules.AlertEvent] = []
        for event in sorted(events, key=lambda event: alert_rules.as_utc(event.occurred_at)):
            if event.key not in reported:
                reported.add(event.key)
                fresh.append(event)
        if not fresh:
            return None
        # More new events than an alert reports: it reports the oldest and says there are more.
        more = len(fresh) > MAX_EVENTS_PER_ALERT
        fresh = fresh[:MAX_EVENTS_PER_ALERT]

        alert_type = _value(config.alert_type)
        single = fresh[0] if len(fresh) == 1 else None
        alert = Alert(
            user_id=config.user_id,
            configuration_id=config.id,
            alert_type=config.alert_type,
            severity=AlertSeverity(alert_rules.digest_severity(fresh)),
            title=alert_rules.digest_title(alert_type, fresh, more=more),
            message=alert_rules.digest_message(alert_type, fresh, more=more),
            product_id=single.product_id if single else None,
            competitor_id=single.competitor_id if single else None,
            recommendation_id=single.recommendation_id if single else None,
            data=alert_rules.digest_data(alert_type, fresh, more=more),
            status=AlertStatus.PENDING,
            created_at=now,
        )
        return await self._store_and_dispatch(alert, config, now)

    async def _store_and_dispatch(self, alert: Alert, config: AlertConfiguration, now: datetime) -> Alert:
        """Store the alert and stamp its configuration in one commit, then announce and dispatch it."""
        config.last_triggered_at = now
        self.session.add(alert)
        self.session.add(config)
        await self.session.commit()
        await self.session.refresh(alert)

        logger.info("Alert created: %s (%s)", alert.id, _value(alert.alert_type))

        await _broadcast_new_alert(alert)

        # Dispatch to external channels if configured
        if config.channels:
            await self._dispatch_alert(alert, config)

        return alert

    async def reported_event_keys(self, config: AlertConfiguration, now: datetime, since: datetime) -> set[str]:
        """
        The event keys the alerts of `config` reported since `since`, and in any case in the last
        REPORTED_EVENTS_WINDOW (the evaluator skips them when it reads events, and create_digest()
        drops them). For events after `since` no older alert counts: none reports what came after it.
        """
        result = await self.session.execute(
            select(Alert.data).where(
                Alert.user_id == config.user_id,
                Alert.configuration_id == config.id,
                Alert.created_at >= min(since, now - REPORTED_EVENTS_WINDOW),
            )
        )
        keys: set[str] = set()
        for data in result.scalars().all():
            event_keys = data.get("event_keys") if isinstance(data, dict) else None
            if isinstance(event_keys, list):
                keys.update(key for key in event_keys if isinstance(key, str))
        return keys

    async def _find_matching_config(
        self,
        user_id: UUID,
        alert_type: AlertType,
        product_id: UUID | None,
    ) -> AlertConfiguration | None:
        """
        The active alert configuration this alert belongs to: one that names the product
        first, else one for every product. A configuration limited to some products never
        matches another product or an alert about no product.
        """
        stmt = (
            select(AlertConfiguration)
            .where(
                AlertConfiguration.user_id == user_id,
                AlertConfiguration.alert_type == alert_type,
                AlertConfiguration.is_active,
            )
            .order_by(AlertConfiguration.created_at)
        )

        result = await self.session.execute(stmt)
        configs = result.scalars().all()

        wanted = str(product_id) if product_id else None
        for_every_product = None
        for config in configs:
            if config.product_ids is None:
                for_every_product = for_every_product or config
            elif wanted is not None and wanted in [str(p) for p in config.product_ids]:
                return config
        return for_every_product

    async def _check_limits(self, config: AlertConfiguration, now: datetime | None = None) -> bool:
        """
        Whether `config` may make one more alert at `now`: past its cooldown, under its daily
        maximum (at most MAX_ALERTS_PER_CONFIG_PER_DAY) and its user under
        MAX_ALERTS_PER_USER_PER_DAY alerts today (UTC).
        """
        now = now or datetime.now(UTC)

        # Check cooldown
        if config.last_triggered_at:
            cooldown_end = alert_rules.as_utc(config.last_triggered_at) + timedelta(
                minutes=config.cooldown_minutes or 0
            )
            if now < cooldown_end:
                logger.debug("Config %s in cooldown until %s", config.id, cooldown_end)
                return False

        # Check daily limits
        today_start = _utc_day_start(now)
        per_day = config.max_per_day
        if isinstance(per_day, bool) or not isinstance(per_day, int):
            per_day = _DEFAULT_MAX_PER_DAY
        limit = min(per_day, MAX_ALERTS_PER_CONFIG_PER_DAY)

        stmt = select(func.count(Alert.id)).where(
            Alert.configuration_id == config.id,
            Alert.created_at >= today_start,
        )
        result = await self.session.execute(stmt)
        today_count = result.scalar_one()
        if today_count >= limit:
            logger.debug("Config %s hit its daily limit: %s/%s", config.id, today_count, limit)
            return False

        stmt = select(func.count(Alert.id)).where(
            Alert.user_id == config.user_id,
            Alert.created_at >= today_start,
        )
        result = await self.session.execute(stmt)
        user_count = result.scalar_one()
        if user_count >= MAX_ALERTS_PER_USER_PER_DAY:
            logger.debug("The user of config %s hit the daily alert limit", config.id)
            return False

        return True

    async def _dispatch_alert(
        self,
        alert: Alert,
        config: AlertConfiguration,
    ) -> None:
        """Dispatch alert to configured channels."""

        # Use Celery task for async dispatch (recommended)
        if self.use_celery:
            try:
                from workers.tasks.notification_tasks import dispatch_alert_task

                dispatch_alert_task.delay(str(alert.id))
                logger.info("Alert %s queued for dispatch", alert.id)
                return
            except Exception as e:
                logger.warning("Alert %s: dispatch not queued (%s); sending it now", alert.id, type(e).__name__)

        # Fallback: synchronous dispatch
        await self._dispatch_alert_sync(alert, config)

    async def _dispatch_alert_sync(
        self,
        alert: Alert,
        config: AlertConfiguration,
    ) -> None:
        """Send the alert now (fallback if Celery unavailable), by the rules of the dispatch task."""
        from models.user import User

        user = await self.session.get(User, alert.user_id)
        await deliver_alert(self.session, alert, config, user, dispatcher=self.dispatcher)

# backend/workers/tasks/notification_tasks.py
"""
Celery tasks for async notification dispatch.

Handles sending alerts via email, Slack, webhook without blocking API requests.

CHANGED (2026-12-10): the dispatch runs on the worker process's persistent event loop
(workers/event_loop.run_async, shared by every task module) instead of a new loop for
each task, which was closed without cancelling what was left on it.

CHANGED (2026-12-16, BUG-390): the dispatch is services.notification.alert_generator's
deliver_alert(), which the fallback without Celery uses too. An alert is sent once and keeps
its status (PENDING until the merchant acknowledges it; before, a sent alert became SENT and
left the merchant's unread list and bell); e-mail goes only to the account's own address,
with the subject "[ActualPrice] ...".
"""

import contextlib
import logging
from typing import Any
from uuid import UUID

from workers.celery_app import celery_app
from workers.event_loop import run_async
from workers.task_database import get_task_session_maker as _get_task_session_maker

logger = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def _get_task_session():
    """Async context manager for a NullPool session in Celery tasks."""
    session_maker = _get_task_session_maker()
    async with session_maker() as session:
        yield session


@celery_app.task(
    bind=True,
    name="notifications.dispatch_alert",
    max_retries=3,
    default_retry_delay=60,
    autoretry_for=(Exception,),
    retry_backoff=True,
)
def dispatch_alert_task(
    self,
    alert_id: str,
) -> dict[str, Any]:
    """
    Dispatch an alert to all configured channels.

    This task:
    1. Loads the alert from database (skips it once sent: sent_at is set)
    2. Gets the channels and their settings from the alert's configuration
    3. Sends to each channel (in_app, email to the account's own address, slack, webhook)
    4. Records channels_sent and channels_failed; the status stays as it is

    Args:
        alert_id: UUID of the alert to dispatch

    Returns:
        Dict with channels_sent, channels_failed, errors
    """
    return run_async(_dispatch_alert_async(alert_id))


async def _dispatch_alert_async(alert_id: str | UUID) -> dict[str, Any]:
    """
    Async implementation of alert dispatch: AlertGenerator's deliver_alert() on a session of
    the task's own (BUG-390, 2026-12-16).

    An alert is sent once (one whose sent_at is set is skipped) and keeps its status. One the
    merchant has acknowledged or resolved already is not sent, nor one of a closed account.
    """
    from models.alert import Alert, AlertConfiguration, AlertStatus
    from models.user import User
    from services.notification.alert_generator import deliver_alert

    try:
        alert_uuid = alert_id if isinstance(alert_id, UUID) else UUID(str(alert_id))
    except ValueError:
        logger.error("Alert not found: not an alert id")
        return {"error": "Alert not found"}

    async with _get_task_session() as session:
        alert = await session.get(Alert, alert_uuid)
        if alert is None:
            logger.error(f"Alert not found: {alert_uuid}")
            return {"error": "Alert not found"}

        if alert.sent_at is not None:
            logger.info(f"Alert {alert_uuid} already sent")
            return {"alert_id": str(alert_uuid), "skipped": True, "reason": "already sent"}
        if alert.status in (AlertStatus.ACKNOWLEDGED, AlertStatus.RESOLVED):
            logger.info(f"Alert {alert_uuid} not sent: the merchant has seen it")
            return {"alert_id": str(alert_uuid), "skipped": True, "reason": f"Status is {alert.status.value}"}

        user = await session.get(User, alert.user_id)
        if user is None:
            logger.error(f"User not found for alert: {alert_uuid}")
            return {"error": "User not found"}
        if not user.is_active:  # closed since the alert was made
            logger.info(f"Alert {alert_uuid} not sent: the account is closed")
            return {"alert_id": str(alert_uuid), "skipped": True, "reason": "The account is closed"}

        config = None
        if alert.configuration_id:
            config = await session.get(AlertConfiguration, alert.configuration_id)

        return await deliver_alert(session, alert, config, user)


@celery_app.task(
    name="notifications.dispatch_bulk",
    max_retries=2,
)
def dispatch_bulk_alerts_task(alert_ids: list[str]) -> dict[str, Any]:
    """
    Dispatch multiple alerts.

    Args:
        alert_ids: List of alert UUIDs to dispatch

    Returns:
        Summary of dispatch results
    """
    results = {
        "total": len(alert_ids),
        "dispatched": 0,
        "failed": 0,
        "errors": [],
    }

    for alert_id in alert_ids:
        try:
            dispatch_alert_task.delay(alert_id)
            results["dispatched"] += 1
        except Exception as e:
            results["failed"] += 1
            results["errors"].append({"alert_id": alert_id, "error": type(e).__name__})

    return results

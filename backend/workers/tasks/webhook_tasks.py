# backend/workers/tasks/webhook_tasks.py

"""
The daily renewal of the stores' webhooks (BUG-645, 2026-12-23).

A store gives up on a webhook whose deliveries keep failing. Shopify tries a delivery eight times
within about four hours and then deletes the subscription; WooCommerce disables a webhook after
more than five failed deliveries in a row. So one longer outage of the backend ended the webhooks
of every store for good: product changes, and for a Shopify shop also the uninstall and the changes
of its plan. Only a new connection, a resume or new keys registered them again, and nothing said
that they were gone.

  webhooks.renew_all          once a day (celery_app.py): queues one job per store in use, so
                              that a store that does not answer costs its own job only
  webhooks.renew_integration  registers one store's webhooks again

Registering is safe to repeat (WebhookRegistrationService): a store keeps one webhook per topic.
What changed in a store while its webhooks were gone is not fetched here: a product sync does that.
"""

import logging
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from sqlmodel import select

from models.integration import Integration, IntegrationStatus
from models.user import User
from services.integration.webhook_registration import IntegrationNotActiveError, WebhookRegistrationService
from workers.celery_app import celery_app
from workers.event_loop import run_async
from workers.tasks.sync_verification_tasks import get_task_session_maker

logger = logging.getLogger(__name__)

# A store's job that no worker took within a day, less an hour, is dropped: the next run queues it
# again, and they do not pile up while no worker runs.
RENEWAL_EXPIRES_SECONDS = 82800


async def _renew_all() -> dict:
    async with get_task_session_maker()() as db:
        # The join leaves out a store without an owner too
        rows = await db.execute(
            select(Integration.id)
            .join(User, User.id == Integration.user_id)
            .where(Integration.status == IntegrationStatus.ACTIVE, User.is_active.is_(True))
        )
        integration_ids = [str(integration_id) for integration_id in rows.scalars()]
    for integration_id in integration_ids:
        renew_webhooks_of_integration.apply_async(args=[integration_id], expires=RENEWAL_EXPIRES_SECONDS)
    logger.info("Webhook renewal: %d stores queued", len(integration_ids))
    return {"queued": len(integration_ids)}


async def _renew(integration_id: str) -> dict:
    """
    A store that does not answer, or refuses the credentials, is no failed job: the health poll
    reports it, and the next day's run tries again.
    """
    async with get_task_session_maker()() as db:
        try:
            results = await WebhookRegistrationService(db).register_webhooks(UUID(integration_id))
            # The service has logged each topic that failed.
            outcome = "renewed" if all(result.success for result in results) else "partial"
        except SoftTimeLimitExceeded:
            raise  # an Exception, but this job's own end
        except IntegrationNotActiveError:
            outcome = "skipped"  # paused, disconnected or deleted since it was queued
        except Exception as exc:
            # The type only: a store client's error can quote the store's addresses and answers.
            logger.warning("Webhooks of integration %s not renewed: %s", integration_id, type(exc).__name__)
            outcome = "failed"
    return {"integration_id": integration_id, "status": outcome}


@celery_app.task(name="webhooks.renew_all")
def renew_all_webhooks() -> dict:
    """Queue the renewal of every store in use (daily, Celery Beat)."""
    return run_async(_renew_all())


@celery_app.task(name="webhooks.renew_integration")
def renew_webhooks_of_integration(integration_id: str) -> dict:
    """Register one store's webhooks again."""
    return run_async(_renew(integration_id))

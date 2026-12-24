# backend/workers/tasks/payment_tasks.py

"""
The payments that still wait for their transaction (BUG-549, 2026-12-23).

A merchant pays an MNEE plan with a transfer on Ethereum, and the payments page confirms the payment
with the transaction's hash. As long as the transfer is not final, or Etherscan cannot be asked, the
payment stays "processing" and somebody has to ask again. The page does so while it is open. A
merchant who closed it too early had paid, and got no plan until they confirmed the payment again.

  payments.confirm_waiting   every ten minutes (celery_app.py): confirms each waiting payment again
                             with the transaction it waits for

SubscriptionService.confirm_payment decides, as it does for the page: the plan is activated, the
payment has failed, or it goes on waiting.
"""

import logging
import time
from collections import Counter

from celery.exceptions import SoftTimeLimitExceeded

from models.user import User
from services.payment import SubscriptionService, ethereum_payment_service
from workers.celery_app import celery_app
from workers.event_loop import run_async
from workers.tasks.sync_verification_tasks import get_task_session_maker

logger = logging.getLogger(__name__)

# No further payment is asked for after this many seconds of a run (soft time limit: 270 s, and one
# payment can take three requests of up to 30 s). The next run asks for the rest.
STOP_ASKING_AFTER_SECONDS = 150


async def _confirm_waiting() -> dict:
    """How many payments ended how: {"confirmed": 1, "processing": 2}, "error" for one that raised."""
    sessions, started, ended = get_task_session_maker(), time.monotonic(), Counter()
    async with sessions() as db:
        waiting = await SubscriptionService(db).waiting_payments()
    try:
        for payment in waiting:
            if time.monotonic() - started > STOP_ASKING_AFTER_SECONDS:
                logger.warning(
                    "Waiting payments: %d of %d left for the next run", len(waiting) - ended.total(), len(waiting)
                )
                break
            try:
                async with sessions() as db:
                    user = await db.get(User, payment.user_id)
                    answer = await SubscriptionService(db).confirm_payment(payment.id, user, payment.transaction_hash)
                ended[answer.payment_status or "gone"] += 1
            except SoftTimeLimitExceeded:
                raise  # an Exception, but this job's own end
            except Exception as exc:
                # The type only: a database error's text holds the row it could not write.
                logger.error("Payment %s could not be confirmed again: %s", payment.id, type(exc).__name__)
                ended["error"] += 1
    finally:
        # Its HTTP client belongs to this run's event loop, which the worker may replace.
        await ethereum_payment_service.close()
    if ended:
        logger.info("Waiting payments: %s", ", ".join(f"{count} {status}" for status, count in ended.items()))
    return dict(ended)


@celery_app.task(name="payments.confirm_waiting")
def confirm_waiting_payments() -> dict:
    """Confirm the payments again that wait for their transaction (every ten minutes, Celery Beat)."""
    return run_async(_confirm_waiting())

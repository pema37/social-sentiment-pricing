# backend/api/v1/routes/sentiment/tasks.py
"""
Background task endpoints (Celery).

FIXED (2026-12-21, round 3b): GET /tasks/{task_id} answered the status and the result of any
task id to any signed-in user (a fetch's result names the product and what was stored), and
for a failed task put str(result.result), the exception's text, into the answer. Now the two
routes that queue a task record who queued it first, in Redis under
OWNER_KEY_PREFIX + task id, for as long as Celery keeps the task's result (celery_app's
result_expires); when that cannot be recorded nothing is queued (503). GET /tasks/{task_id}
answers only the user who queued the task (an ADMIN: any task these routes queued) and 404 for
any other id; when the owner cannot be read it answers 503, never the result. A failed task
answers "Task failed": the task id and the exception's type are logged, never its text.
"""

import asyncio
import logging
import re
from datetime import timedelta
from uuid import UUID, uuid4

from celery.result import AsyncResult
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core import ws_tickets
from core.deps import get_current_user
from core.rate_limit import BULK_RATE_LIMIT, limiter
from db.session import get_session
from models import Product, User
from workers.celery_app import celery_app
from workers.tasks.ingestion_tasks import fetch_for_product, process_pending_mentions

logger = logging.getLogger(__name__)

router = APIRouter()

# Who queued a task: the user's id, under this prefix and the task id.
OWNER_KEY_PREFIX = "sentiment-task-owner:"
# How long one question to Redis may take in all (a connection, a command, one retry).
OWNER_STORE_TIMEOUT_SECONDS = 2.0
# What these routes make a task id: str(uuid4()). Anything else was never recorded.
_TASK_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# When celery_app's result_expires cannot be read: its value since 2026-11 (one day).
_DEFAULT_RESULT_LIFETIME_SECONDS = 86400

_NOT_FOUND = "Task not found"
_CANNOT_QUEUE = "The task cannot be queued right now. Please try again in a moment."
_CANNOT_READ = "The task's status cannot be read right now. Please try again in a moment."


class _OwnerStoreError(Exception):
    """Redis could not be asked, or answered something that is not a user id. Its text: the failure's type only."""


def _owner_store():
    """The Redis client of core/ws_tickets.py (settings.REDIS_URL, short timeouts, one client per event loop)."""
    return ws_tickets._get_client()


def _result_lifetime_seconds() -> int:
    """How long Celery keeps a task's result (celery_app's result_expires), in whole seconds."""
    lifetime = celery_app.conf.result_expires
    if isinstance(lifetime, timedelta):
        lifetime = lifetime.total_seconds()
    if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or not 0 < lifetime < 10**9:
        return _DEFAULT_RESULT_LIFETIME_SECONDS
    return int(lifetime)


async def _record_owner(task_id: str, user_id: UUID) -> None:
    """Record `user_id` as the owner of `task_id`, before it is queued. HTTP 503 when it cannot be."""
    try:
        async with asyncio.timeout(OWNER_STORE_TIMEOUT_SECONDS):
            await _owner_store().set(OWNER_KEY_PREFIX + task_id, str(user_id), ex=_result_lifetime_seconds())
    except Exception as exc:
        # The type only: a Redis error's text may name the Redis host.
        logger.warning("Sentiment task not queued: its owner could not be recorded (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail=_CANNOT_QUEUE) from None


async def _owner_of(task_id: str) -> str | None:
    """The id of the user who queued `task_id`; None when it was never recorded (or has expired)."""
    try:
        async with asyncio.timeout(OWNER_STORE_TIMEOUT_SECONDS):
            owner = await _owner_store().get(OWNER_KEY_PREFIX + task_id)
    except Exception as exc:
        raise _OwnerStoreError(type(exc).__name__) from None
    if owner is None:
        return None
    if isinstance(owner, bytes):
        try:
            owner = owner.decode()
        except UnicodeDecodeError:
            raise _OwnerStoreError("UnicodeDecodeError") from None
    if not isinstance(owner, str):
        raise _OwnerStoreError(type(owner).__name__)
    return owner


@router.post("/fetch/{product_id}")
@limiter.limit(BULK_RATE_LIMIT)
async def fetch_product_mentions(
    request: Request,
    product_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """
    Queue a background task to fetch social mentions for a product.
    Returns a task_id to check status.
    """
    result = await session.execute(select(Product).where(Product.id == product_id, Product.user_id == current_user.id))
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    # Its owner first: a task whose owner was not recorded is not queued (no one could read it).
    task_id = str(uuid4())
    await _record_owner(task_id, current_user.id)
    task = fetch_for_product.apply_async(args=[str(product_id)], task_id=task_id)

    return {
        "status": "queued",
        "task_id": task.id,
        "product_id": str(product_id),
        "message": "Fetch task has been queued. Use task_id to check status.",
        "check_status_url": f"/api/v1/sentiment/tasks/{task.id}",
    }


@router.post("/process")
@limiter.limit(BULK_RATE_LIMIT)
async def process_mentions(
    request: Request,
    batch_size: int = Query(default=100, ge=1, le=1000),
    current_user: User = Depends(get_current_user),
):
    """
    Queue a background task to process pending mentions through sentiment analysis.
    Returns a task_id to check status. Restricted to admin users.
    """
    if current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Admin access required")

    task_id = str(uuid4())
    await _record_owner(task_id, current_user.id)
    task = process_pending_mentions.apply_async(
        args=[batch_size], kwargs={"user_id": str(current_user.id)}, task_id=task_id
    )

    return {
        "status": "queued",
        "task_id": task.id,
        "batch_size": batch_size,
        "message": "Process task has been queued. Use task_id to check status.",
        "check_status_url": f"/api/v1/sentiment/tasks/{task.id}",
    }


@router.get("/tasks/{task_id}")
async def get_task_status(
    request: Request,
    task_id: str,
    current_user: User = Depends(get_current_user),
):
    """
    Check the status of a background task queued by the routes above.

    Answered to the user who queued it (an ADMIN: any of them); 404 for any other task id, 503
    when who queued it cannot be read (see the module docstring).

    States:
    - PENDING: Task is waiting to be picked up
    - STARTED: Task has started
    - LOADING_PRODUCT, FETCHING, SAVING, PROCESSING: Custom progress states
    - SUCCESS: Task completed successfully
    - FAILURE: Task failed
    """
    if not _TASK_ID.fullmatch(task_id):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    try:
        owner = await _owner_of(task_id)
    except _OwnerStoreError as exc:
        logger.warning("Sentiment task %s: its owner could not be read (%s)", task_id, exc)
        raise HTTPException(status_code=503, detail=_CANNOT_READ) from None
    if owner is None or (owner != str(current_user.id) and current_user.role != "ADMIN"):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)

    result = AsyncResult(task_id)

    response = {
        "task_id": task_id,
        "status": result.status,
    }

    if result.status == "PENDING":
        response["message"] = "Task is waiting to be picked up by a worker"

    elif result.status == "STARTED":
        response["message"] = "Task has started"
        if result.info:
            response["progress"] = result.info

    elif result.status in ["LOADING_PRODUCT", "FETCHING", "SAVING", "PROCESSING", "LOADING"]:
        response["message"] = f"Task is {result.status.lower()}"
        if result.info:
            response["progress"] = result.info

    elif result.status == "SUCCESS":
        response["message"] = "Task completed successfully"
        response["result"] = result.result

    elif result.status == "FAILURE":
        # A fixed text: the exception's own (result.result) can name hosts, queries or posts.
        logger.warning("Sentiment task %s failed: %s", task_id, type(result.result).__name__)
        response["message"] = "Task failed"
        response["error"] = "Task failed"

    return response

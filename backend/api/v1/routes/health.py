# backend/api/v1/routes/health.py
"""
Health check endpoints for monitoring and orchestration.

FIX (2026-12-21, round 3b small-b): /health/ready and /health/detailed need no sign-in, and a
failed check put the error's own text in the answer ("error": str(e)). The text of a connection
error can name the database's or Redis's host, port, user and database. The answer keeps its keys
("status", and "latency_ms" or "error") with a fixed text, and the log names the error's type only.

ADDED (2026-12-23, BUG-939): /health/detailed shows whether the Celery worker takes jobs and beat
sends them. For 42 days staging's worker took none, and every check here stayed green.

ADDED (2026-12-29, BUG-940): /health/detailed lists the scheduled tasks that no longer succeed.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.deps import require_admin
from core.logging import get_logger
from core.rate_limit import limiter
from db.session import get_session
from workers import heartbeat, schedule_watch

logger = get_logger(__name__)

router = APIRouter(prefix="/health", tags=["Health"])

START_TIME = datetime.now(UTC)

# The "error" of a failed check: fixed texts (see the module docstring).
DATABASE_CHECK_FAILED = "Database check failed"
REDIS_CHECK_FAILED = "Redis check failed"
REDIS_NOT_RUNNING = "Redis not running"

# Seconds. Beat sends jobs every 5 minutes, so that an older mark (workers/heartbeat.py) means that
# the worker takes no jobs, or that beat sends none.
STALE_AFTER = 15 * 60


async def check_database(session: AsyncSession) -> dict[str, Any]:
    """Check database connectivity."""
    try:
        start = datetime.now(UTC)
        await session.execute(text("SELECT 1"))
        latency_ms = (datetime.now(UTC) - start).total_seconds() * 1000
        return {
            "status": "healthy",
            "latency_ms": round(latency_ms, 2),
        }
    except Exception as e:
        logger.error("Database health check failed", error_type=type(e).__name__)
        return {
            "status": "unhealthy",
            "error": DATABASE_CHECK_FAILED,
        }


async def check_redis() -> dict[str, Any]:
    """Check Redis connectivity (non-blocking)."""
    try:
        import redis.asyncio as aioredis

        start = datetime.now(UTC)
        r = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=1, socket_timeout=1)
        await r.ping()
        await r.aclose()
        latency_ms = (datetime.now(UTC) - start).total_seconds() * 1000
        return {
            "status": "healthy",
            "latency_ms": round(latency_ms, 2),
        }
    except Exception as e:
        logger.warning("Redis health check failed", error_type=type(e).__name__)
        # The error's text is read only to tell a refused connection from other failures.
        if "Connection refused" in str(e):
            return {"status": "unavailable", "error": REDIS_NOT_RUNNING}
        return {"status": "unhealthy", "error": REDIS_CHECK_FAILED}


async def read_celery_marks() -> list[str | None] | None:
    """What the worker and beat leave in Redis, their marks first, or None when it did not answer."""
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=1, socket_timeout=1, decode_responses=True)
        try:
            return await r.mget(heartbeat.WORKER_MARK, heartbeat.BEAT_MARK, schedule_watch.FOUND)
        finally:
            await r.aclose()
    except Exception as e:
        logger.warning("The Celery marks could not be read", error_type=type(e).__name__)
        return None


def mark_status(age: int | None) -> str:
    """
    An old mark, or none, is "unknown" at first: the worker and beat start together with the API, and
    what they left before says nothing. Not for ever: the mark of a worker that takes no jobs expires
    after 7 days, and Redis can lose its data.
    """
    if age is not None and age <= STALE_AFTER:
        return "healthy"
    up = (datetime.now(UTC) - START_TIME).total_seconds()
    return "stale" if up > STALE_AFTER else "unknown"


async def check_celery(redis_healthy: bool) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """
    How long ago the Celery worker took a job, how long ago beat sent one, and which tasks of its
    schedule are overdue. Beat judges that: while it sends no jobs, nobody knows.
    """
    marks = await read_celery_marks() if redis_healthy else None  # nobody waits twice for a Redis that is away
    if marks is None:
        return (
            {"status": "unknown", "last_job_seconds_ago": None},
            {"status": "unknown", "last_sent_seconds_ago": None},
            {"status": "unknown", "overdue": []},
        )
    *ages, found = marks
    job, sent = (heartbeat.seconds_since(mark) for mark in ages)
    overdue = schedule_watch.overdue_tasks(found) if mark_status(sent) == "healthy" else None
    return (
        {"status": mark_status(job), "last_job_seconds_ago": job},
        {"status": mark_status(sent), "last_sent_seconds_ago": sent},
        {"status": "unknown" if overdue is None else "overdue" if overdue else "healthy", "overdue": overdue or []},
    )


@router.get("")
@router.get("/")
@limiter.exempt  # Railway and uptime checks call it
async def health_check(session: AsyncSession = Depends(get_session)):
    """Basic health check."""
    try:
        await session.execute(text("SELECT 1"))
        db_status = "ok"
    except Exception:
        db_status = "error"

    uptime_seconds = (datetime.now(UTC) - START_TIME).total_seconds()

    return {
        "status": "healthy",
        "timestamp": datetime.now(UTC).isoformat(),
        "version": settings.APP_VERSION,
        "environment": settings.ENVIRONMENT,
        "database": db_status,
        "uptime_seconds": round(uptime_seconds, 2),
    }


@router.get("/live")
@limiter.exempt  # Railway and uptime checks call it
async def liveness_probe():
    """Kubernetes liveness probe."""
    return {"status": "alive"}


@router.get("/ready")
@limiter.exempt  # Railway and uptime checks call it
async def readiness_probe(session: AsyncSession = Depends(get_session)):
    """Kubernetes readiness probe."""
    db_check = await check_database(session)
    redis_check = await check_redis()

    db_healthy = db_check.get("status") == "healthy"

    response_data = {
        "status": "ready" if db_healthy else "not_ready",
        "timestamp": datetime.now(UTC).isoformat(),
        "checks": {
            "database": db_check,
            "redis": redis_check,
        },
    }

    if not db_healthy:
        return JSONResponse(content=response_data, status_code=503)

    return response_data


@router.get("/detailed")
async def detailed_health_check(session: AsyncSession = Depends(get_session)):
    """Detailed health check."""
    db_check = await check_database(session)
    redis_check = await check_redis()

    db_healthy = db_check.get("status") == "healthy"
    redis_healthy = redis_check.get("status") == "healthy"
    worker_check, beat_check, schedule_check = await check_celery(redis_healthy)
    celery_stale = "stale" in (worker_check["status"], beat_check["status"])

    if db_healthy and redis_healthy and not celery_stale and not schedule_check["overdue"]:
        overall = "healthy"
    elif db_healthy:
        overall = "degraded"
    else:
        overall = "unhealthy"

    uptime_seconds = (datetime.now(UTC) - START_TIME).total_seconds()

    return {
        "status": overall,
        "timestamp": datetime.now(UTC).isoformat(),
        "version": settings.APP_VERSION,
        "environment": settings.ENVIRONMENT,
        "uptime_seconds": round(uptime_seconds, 2),
        "checks": {
            "database": db_check,
            "redis": redis_check,
            "worker": worker_check,
            "beat": beat_check,
            "scheduled_tasks": schedule_check,
        },
        "config": {
            "debug": settings.DEBUG,
            "sentry_enabled": bool(settings.SENTRY_DSN),
            "log_level": settings.LOG_LEVEL,
        },
    }


@router.post("/test-alert")
async def test_alert(severity: str = "info", current_user=Depends(require_admin)):
    """Test alerting system (dev only, admin only). Requires admin role."""
    if settings.ENVIRONMENT == "production":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not available in production",
        )

    from core.alerting import AlertSeverity, send_alert

    sev_map = {
        "info": AlertSeverity.INFO,
        "warning": AlertSeverity.WARNING,
        "error": AlertSeverity.ERROR,
        "critical": AlertSeverity.CRITICAL,
    }

    sev = sev_map.get(severity, AlertSeverity.INFO)

    results = await send_alert(
        title="Test Alert",
        message="This is a test alert from SSP health check endpoint.",
        severity=sev,
        fields={
            "Environment": settings.ENVIRONMENT,
            "Severity": severity,
        },
    )

    return {
        "status": "sent",
        "results": results,
        "note": "Check Slack/email if configured",
    }

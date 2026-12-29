# backend/main.py
"""
ActualPrice API - Main Application Entry Point

PATCHED (2025-01-28): Fixed Bug #3 - Rate limit now returns HTTP 429
- Moved RateLimitExceeded handler BEFORE generic Exception handler
- Using custom handler that explicitly returns 429 with Retry-After header

NEW (2025-01-29): Added Visual Pricing Intelligence demo for Gemini 3 Hackathon
NEW (2025-01-30): Added Crisis Detection, Launch Detection, Market Trends Visual demos
FIXED (2025-01-30): Added products_import router - CSV import was returning 404
NEW (2026-02-18): Phase 5 — Intelligence Environment dashboard routes
FIXED (2026-02-19): Made autonomous pipeline imports conditional
FIXED (2026-03-29): AP-032 — WebSocket heartbeat started in lifespan to prune
                    stale connections every 30s.
NEW (2026-05-17): WS event bridge subscriber added to lifespan. Allows
                  Celery workers (and any out-of-process producers) to
                  reach in-process WS connections via Redis pub/sub.
                  See backend/core/ws_bridge.py.
REMOVED (2026-05-17): x402 payment middleware and /api/v1/agent endpoints
                      (SF Agentic Commerce hackathon dead code). Drops
                      fastapi_x402 dependency and PAY_TO_ADDRESS setting.
RESTORED (2026-11-30): Two fixes that merge ee00eac (2026-03-26) dropped when it
                       took an older copy of this file: the BUG-137 guard that
                       refuses CORS_ORIGINS='*' in production, and the BUG-177
                       shutdown close() of the ETH/BSV payment HTTP clients.
"""

import asyncio
import contextlib
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy.exc import SQLAlchemyError

from core.config import settings
from core.logging import configure_logging, get_logger
from core.sentry import configure_sentry
from core.rate_limit import limiter, rate_limit_exceeded_handler
from core.middleware import RequestLoggingMiddleware
from core.request_body import BodyLimitMiddleware
from core.exception_handlers import (
    http_exception_handler,
    unhandled_exception_handler,
    database_exception_handler,
    validation_exception_handler,
)

# Configure logging first
configure_logging()
logger = get_logger(__name__)

# Configure Sentry
configure_sentry()

# Import routers after logging is configured
from api.v1.routes import (
    auth_router,
    users_router,
    products_router,
    pricing_router,
    sentiment_router,
    competitors_router,
    alerts_router,
    integrations_router,
    analytics_router,
    webhooks_router,
    websocket_router,
    health_router,
    payments_router,
    trust_scoring_router,
)
from api.v1.routes.support import router as support_router
from api.v1.routes.market_trends import router as market_trends_router
from api.v1.routes.trend_analysis import router as trend_analysis_router
from api.v1.routes.diagnostic import router as diagnostic_router
from api.v1.routes.product_sync import router as product_sync_router, import_router as product_sync_import_router

# Intelligence Environment — standalone at /api/v1/outcomes
from api.v1.routes.pricing.outcomes import router as outcomes_router

# Intelligence Environment — Phase 5 dashboard at /api/v1/intelligence
from api.v1.routes.intelligence import router as intelligence_router

# Gemini 3 Hackathon Demo Routes
from api.v1.routes.visual_pricing import router as visual_pricing_router
from api.v1.routes.crisis_detection import router as crisis_detection_router
from api.v1.routes.launch_detection import router as launch_detection_router
from api.v1.routes.market_trends_visual import router as market_trends_visual_router
from api.v1.routes.market_intelligence import router as market_intelligence_router
from api.v1.routes.prospect_audit import router as prospect_audit_router
from api.v1.routes.prospect_analytics import router as prospect_analytics_router
from api.v1.routes.retrospective_audit import router as retrospective_audit_router
from api.v1.routes.audit_email import router as audit_email_router
from api.v1.routes.price_check import router as price_check_router

# ── Optional: Autonomous pipeline ─────────────────────────
try:
    from api.v1.routes.autonomous_pipeline import router as autonomous_pipeline_router

    HAS_AUTONOMOUS = True
except ImportError:
    HAS_AUTONOMOUS = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events."""
    logger.info(
        "Application starting",
        version=settings.APP_VERSION,
        environment=settings.ENVIRONMENT,
    )

    # AP-032: Start WebSocket heartbeat as a background task.
    # Pings all active connections every 30s and removes stale ones
    # (dead browser tabs, network drops, mobile sleep) so they don't
    # accumulate unboundedly in active_connections.
    from core.websocket import start_heartbeat

    heartbeat_task = asyncio.create_task(start_heartbeat())

    # WS event bridge: subscribes to Redis pub/sub and dispatches
    # broadcast envelopes to the in-process ConnectionManager. Required
    # so producers in Celery workers can reach connected WS clients.
    from core.ws_bridge import subscribe_loop

    ws_bridge_task = asyncio.create_task(subscribe_loop())

    yield

    # Clean shutdown: cancel all background tasks first, then await them.
    # Two-pass pattern (cancel all, then await all) so one slow task
    # doesn't delay cancellation of the others.
    for task in (heartbeat_task, ws_bridge_task):
        task.cancel()
    for task in (heartbeat_task, ws_bridge_task):
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # BUG-177: close payment service HTTP clients to prevent connection leaks.
    from services.payment.bsv_service import bsv_payment_service
    from services.payment.eth_service import ethereum_payment_service

    await ethereum_payment_service.close()
    await bsv_payment_service.close()

    logger.info("Application shutting down")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    redirect_slashes=False,
)

# ───────────────────── Exception Handlers ───────────────────── #
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(SQLAlchemyError, database_exception_handler)
app.add_exception_handler(Exception, unhandled_exception_handler)

# ───────────────────── Middleware ───────────────────── #
# BUG-362: a body larger than its route takes is refused (413). Added first: it has to run inside
# all the others (core/request_body.py), and its refusal is counted and logged as any answer.
app.add_middleware(BodyLimitMiddleware)
# BUG-708: applies the limiter's default limit (core/rate_limit.py) to every HTTP route without a
# limit of its own; @limiter.exempt leaves out the routes whose timing Shopify or the platform
# decides, and the sync status the app polls. Added before the two below, so it runs inside them: a
# 429 is logged and keeps its CORS headers. Not SlowAPIASGIMiddleware: slowapi 0.1.9's sends
# the start of the response again before every chunk, which breaks the event streams.
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(RequestLoggingMiddleware)

cors_origins = settings.cors_origins_list
if "*" in cors_origins:
    # BUG-137: a wildcard origin must never reach production.
    if settings.ENVIRONMENT == "production":
        raise RuntimeError(
            "CORS_ORIGINS='*' is not allowed in production. "
            "Set explicit origins to prevent unrestricted cross-origin access."
        )
    logger.warning("CORS wildcard enabled — acceptable only in development/staging")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Correlation-ID"],
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Correlation-ID"],
    )

# ───────────────────── Routes ───────────────────── #
app.include_router(health_router)
app.include_router(auth_router, prefix="/api/v1")
app.include_router(users_router, prefix="/api/v1")
app.include_router(products_router, prefix="/api/v1")
app.include_router(product_sync_router, prefix="/api/v1")
app.include_router(product_sync_import_router, prefix="/api/v1")
app.include_router(pricing_router, prefix="/api/v1")
app.include_router(sentiment_router, prefix="/api/v1")
app.include_router(competitors_router, prefix="/api/v1")
app.include_router(alerts_router, prefix="/api/v1")
app.include_router(integrations_router, prefix="/api/v1")
app.include_router(analytics_router, prefix="/api/v1")
app.include_router(webhooks_router, prefix="/api/v1")
app.include_router(websocket_router, prefix="/api/v1")
app.include_router(payments_router, prefix="/api/v1")
app.include_router(support_router, prefix="/api/v1")
app.include_router(market_trends_router, prefix="/api/v1")
app.include_router(trend_analysis_router, prefix="/api/v1")
app.include_router(trust_scoring_router, prefix="/api/v1")
app.include_router(diagnostic_router, prefix="/api/v1")

# Intelligence Environment — outcomes served at /api/v1/outcomes/*
app.include_router(outcomes_router, prefix="/api/v1/outcomes", tags=["outcomes"])

# Intelligence Environment — Phase 5 dashboard at /api/v1/intelligence/*
app.include_router(intelligence_router, prefix="/api/v1")

# Gemini 3 Hackathon Demo Routes
# Marketing funnel (public, rate-limited) + retrospective audit feature
app.include_router(prospect_audit_router, prefix="/api/v1")
app.include_router(prospect_analytics_router, prefix="/api/v1")
app.include_router(retrospective_audit_router, prefix="/api/v1")
app.include_router(audit_email_router, prefix="/api/v1")
app.include_router(price_check_router, prefix="/api/v1")
app.include_router(visual_pricing_router, prefix="/api/v1")
app.include_router(crisis_detection_router, prefix="/api/v1")
app.include_router(launch_detection_router, prefix="/api/v1")
app.include_router(market_trends_visual_router, prefix="/api/v1")
app.include_router(market_intelligence_router, prefix="/api/v1")

# ── Optional: Autonomous pipeline Routes ──────────────────
if HAS_AUTONOMOUS:
    app.include_router(autonomous_pipeline_router, prefix="/api/v1")


@app.get("/")
async def root():
    """Root endpoint."""
    return {
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "status": "running",
        "docs": "/docs",
    }

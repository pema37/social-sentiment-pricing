"""
Retrospective Loss Audit API Routes (Authenticated)

Endpoints:
  POST /api/v1/audit/retrospective            — Generate + persist a new audit
  GET  /api/v1/audit/retrospective/latest      — Get cached or generate fresh
  GET  /api/v1/audit/retrospective/{audit_id}  — Retrieve a specific past audit
  GET  /api/v1/audit/retrospective/history      — List past audits
  POST /api/v1/audit/retrospective/pdf         — Generate & download as PDF

FIXED (2026-12-11, BUG-366): POST /retrospective and POST /retrospective/pdf had no rate limit,
and each runs the full audit queries (the PDF route renders a PDF too): now the analysis tier
(20 a minute) and the export tier (5 a minute). slowapi finds the request by the name `request`,
so their body is `payload`; the JSON they accept is the same. GET /retrospective/latest is on
the analysis tier too: with force_refresh=true, and on every cache miss (the cache is per
lookback, 7 to 365 days), it runs the same queries and saves a new audit, so it was a way around
the limit on POST /retrospective. Its query is the same.
"""

import uuid
from datetime import UTC

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from core.deps import get_current_user
from core.rate_limit import ANALYSIS_RATE_LIMIT, EXPORT_RATE_LIMIT, limiter
from db.session import get_session
from models.user import User
from schemas.retrospective_audit import (
    AuditListResponse,
    AuditRequest,
    RetrospectiveAuditResponse,
)
from services.audit_pdf_generator import generate_audit_pdf
from services.audit_persistence_service import AuditPersistenceService
from services.retrospective_audit_service import RetrospectiveAuditService

router = APIRouter(prefix="/audit", tags=["Retrospective Audit"])


@router.post("/retrospective", response_model=RetrospectiveAuditResponse)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def generate_retrospective_audit(
    request: Request,
    payload: AuditRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Generate a new retrospective loss audit and persist it.
    """
    service = RetrospectiveAuditService(session, str(current_user.id))
    audit = await service.generate_audit(payload)

    # Persist for future retrieval
    if audit.summary.total_products_analyzed > 0:
        persistence = AuditPersistenceService(session, str(current_user.id))
        await persistence.save_audit(audit)
        await session.commit()

    return audit


@router.get("/retrospective/latest", response_model=RetrospectiveAuditResponse)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def get_latest_audit(
    request: Request,
    lookback_days: int = Query(default=90, ge=7, le=365),
    force_refresh: bool = Query(default=False, description="Skip cache and regenerate"),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Get the latest audit for this user.

    Returns cached version if available (< 24h old).
    Pass force_refresh=true to regenerate.

    Rate limited like POST /retrospective: with force_refresh, and on every cache miss (the
    cache is per lookback), it runs the full audit queries and saves a new audit.
    """
    persistence = AuditPersistenceService(session, str(current_user.id))

    # Try cached version first (unless force refresh)
    if not force_refresh:
        cached = await persistence.get_latest(lookback_days=lookback_days)
        if cached:
            from datetime import datetime, timedelta

            age = datetime.now(UTC) - cached.created_at
            if age < timedelta(hours=24):
                return cached

    # Generate fresh
    audit_request = AuditRequest(lookback_days=lookback_days)
    service = RetrospectiveAuditService(session, str(current_user.id))
    audit = await service.generate_audit(audit_request)

    # Persist
    if audit.summary.total_products_analyzed > 0:
        await persistence.save_audit(audit)
        await session.commit()

    return audit


@router.get("/retrospective/history", response_model=AuditListResponse)
async def list_past_audits(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """List past audits for this user."""
    persistence = AuditPersistenceService(session, str(current_user.id))
    items, total = await persistence.list_audits(limit=limit, offset=offset)
    return AuditListResponse(items=items, total=total)


@router.get("/retrospective/{audit_id}", response_model=RetrospectiveAuditResponse)
async def get_audit_by_id(
    audit_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Retrieve a specific past audit by ID."""
    persistence = AuditPersistenceService(session, str(current_user.id))
    audit = await persistence.get_by_id(audit_id)

    if not audit:
        raise HTTPException(status_code=404, detail="Audit not found")

    return audit


@router.post("/retrospective/pdf")
@limiter.limit(EXPORT_RATE_LIMIT)
async def generate_retrospective_pdf(
    request: Request,
    payload: AuditRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Generate a retrospective loss audit and return it as a downloadable PDF.
    """
    service = RetrospectiveAuditService(session, str(current_user.id))
    audit = await service.generate_audit(payload)

    # CPU-bound: on a worker thread, not on the event loop
    pdf_bytes = await run_in_threadpool(generate_audit_pdf, audit)

    filename = f"pricing-audit-{audit.summary.lookback_days}d-{audit.created_at.strftime('%Y%m%d')}.pdf"

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )

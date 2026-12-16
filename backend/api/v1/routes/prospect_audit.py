"""
Prospect Audit API Routes (PUBLIC — No Authentication)

These endpoints are unauthenticated. They power the
"Free Pricing Audit" lead magnet on the marketing site.

Rate limited to prevent abuse of the Shopify scraper.

Endpoints:
  POST /api/v1/prospect/audit           — Teaser results (free, no email)
  POST /api/v1/prospect/audit/pdf       — Full PDF (requires email capture)
"""

import re
import unicodedata
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from core.logging import get_logger
from core.rate_limit import limiter
from schemas.prospect_audit import (
    ProspectAuditRequest,
    ProspectAuditTeaser,
    ProspectPDFRequest,
)
from schemas.retrospective_audit import (
    AuditSummary,
    RetrospectiveAuditResponse,
    SKUAuditResult,
)
from services.audit_pdf_generator import generate_audit_pdf
from services.prospect_audit_service import ProspectAuditService
from services.prospect_lead_capture import capture_lead

logger = get_logger(__name__)

# These endpoints are public, and FastAPI reads and validates the body before the rate
# limiter is reached. Its stock 422 also sends every rejected value back: megabytes of
# it, built on the event loop, and a 500 instead whenever the body held something JSON
# cannot carry (NaN, Infinity, a lone surrogate, bytes that are not UTF-8).
# The largest body the schemas describe (1000 rows with 500-character names and
# 100-character SKUs) is about 2.5 MB as UTF-8.
MAX_PROSPECT_BODY_BYTES = 4 * 1024 * 1024
MAX_VALIDATION_ERRORS_REPORTED = 25
BODY_TOO_LARGE = "Request body too large."


class _BoundedBodyRequest(Request):
    """A request whose body is read up to MAX_PROSPECT_BODY_BYTES and no further."""

    async def body(self) -> bytes:
        if not hasattr(self, "_body"):
            received = bytearray()
            async for chunk in self.stream():
                received += chunk
                if len(received) > MAX_PROSPECT_BODY_BYTES:
                    raise HTTPException(status_code=413, detail=BODY_TOO_LARGE)
            self._body = bytes(received)
        return self._body


def _plain_text(value: object) -> str:
    """Short and encodable: an error message can quote a few characters of the input."""
    return str(value)[:200].encode("utf-8", "replace").decode("utf-8")


def _reported_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    """What a 422 says about a rejected body: where and why, never the rejected input."""
    return [
        {
            "type": _plain_text(error.get("type")),
            "loc": [part if isinstance(part, int) else _plain_text(part) for part in error.get("loc", ())],
            "msg": _plain_text(error.get("msg")),
        }
        for error in exc.errors()[:MAX_VALIDATION_ERRORS_REPORTED]
    ]


class _PublicBodyRoute(APIRoute):
    """Bounds the request body and keeps rejected input out of the response."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def bounded_handler(request: Request) -> Response:
            try:
                declared = int(request.headers.get("content-length", "0"))
            except ValueError:
                declared = 0  # not a number: the cap on what is actually read still applies
            if declared > MAX_PROSPECT_BODY_BYTES:
                raise HTTPException(status_code=413, detail=BODY_TOO_LARGE)
            try:
                return await handler(_BoundedBodyRequest(request.scope, request.receive))
            except RequestValidationError as exc:
                return JSONResponse(status_code=422, content={"detail": _reported_errors(exc)})

        return bounded_handler


router = APIRouter(prefix="/prospect", tags=["Prospect Audit (Public)"], route_class=_PublicBodyRoute)


def _filename_slug(value: str | None, fallback: str = "store", max_length: int = 30) -> str:
    """
    Lower-case ASCII slug for use inside a Content-Disposition header.

    HTTP header values are Latin-1 and must not contain quotes or line breaks.
    A raw company name with, say, a curly apostrophe made Starlette raise
    UnicodeEncodeError while building the response: a 500 after the lead had
    already been captured.
    """
    ascii_text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")[:max_length].strip("-")
    return slug or fallback


@router.post("/audit", response_model=ProspectAuditTeaser)
@limiter.limit("10/minute")
async def generate_prospect_audit(payload: ProspectAuditRequest, request: Request):
    """
    Generate a free pricing audit teaser.

    No authentication required. Rate limited to 10 requests/minute per IP.

    Prospect provides either:
    - A Shopify store URL (we fetch /products.json)
    - A list of products with names and prices

    Returns headline impact numbers + top 5 worst offenders.
    Full report + PDF requires email (see /prospect/audit/pdf).
    """
    if not payload.store_url and not payload.products:
        raise HTTPException(status_code=422, detail="Provide either a store_url or a list of products.")

    service = ProspectAuditService()
    teaser = await service.generate_teaser(payload)
    return teaser


@router.post("/audit/pdf")
@limiter.limit("5/minute")
async def generate_prospect_pdf(payload: ProspectPDFRequest, request: Request):
    """
    Generate the full pricing audit PDF.

    Requires email capture. Rate limited to 5 requests/minute per IP.
    The email gets pushed to HubSpot CRM for follow-up outreach.
    """
    if not payload.store_url and not payload.products:
        raise HTTPException(status_code=422, detail="Provide either a store_url or a list of products.")

    # Capture the lead (logs + pushes to CRM)
    await capture_lead(
        email=payload.email,
        company_name=payload.company_name,
        store_url=payload.store_url,
        source="free_pricing_audit_pdf",
    )

    # Rebuild the full audit
    service = ProspectAuditService()

    products = payload.products or []

    if payload.store_url:
        _store_name, products = await service._fetch_shopify_products(payload.store_url)

    if not products:
        raise HTTPException(status_code=422, detail="Could not fetch products from the provided store URL.")

    # Get full results (ungated)
    all_results = service.get_all_results(products)
    if not all_results:
        # Every submitted price was zero, so there is nothing to compare.
        raise HTTPException(status_code=422, detail="None of the products has a price above zero.")

    # Convert to RetrospectiveAuditResponse format for PDF generator
    now = datetime.now(UTC)
    overpriced = [r for r in all_results if r.gap_type == "overpriced"]
    underpriced = [r for r in all_results if r.gap_type == "underpriced"]

    total_impact = service._estimate_monthly_impact(all_results)

    sku_results = []
    for r in all_results:
        gap_pct = float(r.gap_percent or 0)
        lost_rev = (
            Decimal(str(abs(gap_pct) * 0.015 * 3 * float(r.your_price) * 30)).quantize(Decimal("0.01"))
            if r.gap_type == "overpriced"
            else Decimal("0")
        )
        missed_margin = (
            Decimal(str(abs(float(r.your_price) - float(r.market_avg_price or 0)) * 3 * 30)).quantize(Decimal("0.01"))
            if r.gap_type == "underpriced" and r.market_avg_price
            else Decimal("0")
        )

        sku_results.append(
            SKUAuditResult(
                product_id=uuid.uuid4(),
                product_name=r.name,
                sku=r.sku,
                category=None,
                current_price=r.your_price,
                current_competitor_avg=r.market_avg_price,
                current_gap_percent=r.gap_percent,
                competitor_count=r.competitor_count,
                competitor_names=[],
                days_overpriced=30 if r.gap_type == "overpriced" else 0,
                avg_overpriced_gap_percent=r.gap_percent if r.gap_type == "overpriced" else None,
                estimated_lost_revenue=lost_rev,
                days_underpriced=30 if r.gap_type == "underpriced" else 0,
                avg_underpriced_gap_percent=r.gap_percent if r.gap_type == "underpriced" else None,
                estimated_missed_margin=missed_margin,
                days_aligned=30 if r.gap_type == "aligned" else 0,
                total_estimated_impact=lost_rev + missed_margin,
                daily_gaps=[],
            )
        )

    sku_results.sort(key=lambda s: s.total_estimated_impact, reverse=True)
    top_names = [s.product_name for s in sku_results[:5] if s.total_estimated_impact > 0]

    audit = RetrospectiveAuditResponse(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        created_at=now,
        summary=AuditSummary(
            total_products_analyzed=len(all_results),
            lookback_days=30,
            analysis_period_start=now,
            analysis_period_end=now,
            total_estimated_impact=total_impact.quantize(Decimal("0.01")),
            total_lost_revenue=sum((s.estimated_lost_revenue for s in sku_results), Decimal("0")).quantize(
                Decimal("0.01")
            ),
            total_missed_margin=sum((s.estimated_missed_margin for s in sku_results), Decimal("0")).quantize(
                Decimal("0.01")
            ),
            avg_days_overpriced=Decimal("30") if overpriced else Decimal("0"),
            avg_days_underpriced=Decimal("30") if underpriced else Decimal("0"),
            avg_overpriced_gap_percent=None,
            top_loss_products=top_names,
            monthly_projected_loss=total_impact.quantize(Decimal("0.01")),
            annual_projected_loss=(total_impact * Decimal("12")).quantize(Decimal("0.01")),
        ),
        sku_results=sku_results,
        methodology=(
            "This audit compares your product prices against catalog-wide averages "
            "by product category. Estimates use conservative price elasticity assumptions "
            "(1.5% unit loss per 1% overpricing, 3 units/day baseline). "
            "For a more detailed analysis using real competitor data, sign up for ActualPrice."
        ),
    )

    # fpdf2 is synchronous and CPU-bound; the API runs a single worker, so render
    # in the threadpool instead of stalling every other request on the event loop.
    pdf_bytes = await run_in_threadpool(generate_audit_pdf, audit)

    filename = f"pricing-audit-{_filename_slug(payload.company_name)}.pdf"

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )

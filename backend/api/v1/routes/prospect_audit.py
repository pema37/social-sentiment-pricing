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
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from core.logging import get_logger
from core.rate_limit import limiter
from core.request_body import MIB, body_limit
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
from services.prospect_audit_service import DEFAULT_DAILY_UNITS, ProspectAuditService, lost_revenue_a_month
from services.prospect_lead_capture import capture_lead

logger = get_logger(__name__)

# The largest body the schemas describe (1000 rows with 500-character names and 100-character SKUs) is about
# 2.5 MB as UTF-8. Until 2026-12-24 these two routes had a route class of their own that bounded the body and kept
# the rejected input out of the 422; the application does both for every route now (BUG-362).
MAX_PROSPECT_BODY_BYTES = 4 * MIB

router = APIRouter(prefix="/prospect", tags=["Prospect Audit (Public)"])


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
@body_limit(MAX_PROSPECT_BODY_BYTES)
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
@body_limit(MAX_PROSPECT_BODY_BYTES)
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

    products, currency = payload.products or [], None

    if payload.store_url:
        _store_name, products, currency = await service._fetch_shopify_products(payload.store_url)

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
        lost_rev = lost_revenue_a_month(r).quantize(Decimal("0.01"))
        missed_margin = (
            Decimal(str(abs(float(r.your_price) - float(r.market_avg_price or 0)) * DEFAULT_DAILY_UNITS * 30)).quantize(
                Decimal("0.01")
            )
            if r.gap_type == "underpriced" and r.market_avg_price
            else Decimal("0")
        )

        sku_results.append(
            SKUAuditResult(
                product_id=uuid.uuid4(),
                product_name=r.name,
                sku=r.sku,
                category=None,
                currency=currency,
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
            assumed_daily_units=DEFAULT_DAILY_UNITS,
            currency=currency,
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
            "by product category. It does not know the store's sales: every amount assumes "
            f"{DEFAULT_DAILY_UNITS} sales a day of each product. 'Lost revenue' assumes 1.5% fewer for every 1% "
            "that a price is above the average, at most all of them. 'Missed margin' is how much more each sale "
            "would bring at the average price, for a price below it; the big number leaves it out. A difference "
            "of up to 2% counts as none. "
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

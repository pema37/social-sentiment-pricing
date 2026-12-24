# backend/api/v1/routes/integrations/shopify_gdpr.py
"""
Shopify GDPR Compliance Webhooks.

Shopify REQUIRES these 3 endpoints for App Store submission:
1. customers/data_request - Customer requests their data
2. customers/redact - Customer requests data deletion
3. shop/redact - Store uninstalls, delete all store data

See: https://shopify.dev/docs/apps/build/privacy-law-compliance

FIX (2026-11-30): shop/redact answered "Shop data redacted" and deleted nothing.
`db` is an AsyncSession, AsyncSession.delete() is a coroutine function, and the three
calls below were made without `await`: no row was ever marked for deletion.
tests/integration_security/test_async_deletes.py runs the webhook against a real
AsyncSession.

FIX (2026-12-16, architecture review C5): shop/redact deleted the sync logs, the product
links and the integration, and kept the products that came from the shop with their
sentiment, recommendations, outcomes and the rest; deleting the links first also lost the
record of which products those were. The erasure now lives in
services/integration/shop_erasure.py (ShopErasureService), which erases the shop's products
and what derives from them in one transaction (see its docstring for what it keeps).
tests/integration_security/test_shop_redact_erasure.py.
"""

import base64
import hashlib
import hmac as hmac_lib
import json
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.rate_limit import limiter
from db.session import get_session
from services.integration.shop_erasure import ShopErasureService

logger = logging.getLogger(__name__)

# Answered when the erasure fails: Shopify delivers the webhook again (it retries until a 2xx).
SHOP_REDACT_FAILED = "Shop data could not be redacted"

router = APIRouter(prefix="/shopify/gdpr", tags=["Shopify GDPR"])


def verify_shopify_hmac(payload: bytes, hmac_header: str, secret: str) -> bool:
    """Verify Shopify webhook HMAC-SHA256 signature."""
    if not hmac_header or not secret:
        return False
    computed = base64.b64encode(hmac_lib.new(secret.encode("utf-8"), payload, hashlib.sha256).digest())
    # Compared as bytes: compare_digest() raises TypeError for a str with non-ASCII
    # characters, and a header can carry any byte (that was a 500 instead of a 401).
    return hmac_lib.compare_digest(computed, hmac_header.encode("utf-8", "surrogatepass"))


async def _verify_webhook(request: Request, hmac_sha256: str | None) -> bytes:
    """Common HMAC verification for all GDPR webhooks."""
    body = await request.body()

    secret = settings.SHOPIFY_CLIENT_SECRET
    if not secret:
        logger.error("SHOPIFY_CLIENT_SECRET not configured")
        raise HTTPException(status_code=500, detail="Webhook verification not configured")

    if not hmac_sha256:
        logger.warning(f"Missing HMAC header on GDPR webhook from {request.client.host}")
        raise HTTPException(status_code=401, detail="Missing HMAC signature")

    if not verify_shopify_hmac(body, hmac_sha256, secret):
        logger.warning(f"Invalid HMAC on GDPR webhook from {request.client.host}")
        raise HTTPException(status_code=401, detail="Invalid HMAC signature")

    return body


@router.post("/customers/data_request", status_code=200)
@limiter.exempt  # Shopify decides when and how often it calls
async def customers_data_request(
    request: Request,
    x_shopify_hmac_sha256: str | None = Header(None, alias="X-Shopify-Hmac-Sha256"),
):
    """Handle customer data request (GDPR)."""
    body = await _verify_webhook(request, x_shopify_hmac_sha256)

    try:
        payload = json.loads(body)
        logger.info(f"GDPR data request: shop={payload.get('shop_domain', 'unknown')}")
    except Exception:
        logger.info("GDPR data request received")

    return {"status": "acknowledged", "message": "No customer PII stored by ActualPrice"}


@router.post("/customers/redact", status_code=200)
@limiter.exempt  # Shopify decides when and how often it calls
async def customers_redact(
    request: Request,
    x_shopify_hmac_sha256: str | None = Header(None, alias="X-Shopify-Hmac-Sha256"),
):
    """Handle customer data deletion request (GDPR)."""
    body = await _verify_webhook(request, x_shopify_hmac_sha256)

    try:
        payload = json.loads(body)
        logger.info(f"GDPR customer redact: shop={payload.get('shop_domain', 'unknown')}")
    except Exception:
        logger.info("GDPR customer redact received")

    return {"status": "acknowledged", "message": "No customer PII to redact"}


@router.post("/shop/redact", status_code=200)
@limiter.exempt  # Shopify decides when and how often it calls
async def shop_redact(
    request: Request,
    x_shopify_hmac_sha256: str | None = Header(None, alias="X-Shopify-Hmac-Sha256"),
    db: AsyncSession = Depends(get_session),
):
    """
    Handle shop data deletion (48 hours after uninstall).

    The signature is checked first. Then ShopErasureService erases the shop's data in one
    transaction (services/integration/shop_erasure.py): its integrations with their sync
    logs and product links, the products that came from the shop alone and what derives
    from them. The account, its other stores and the audit rows stay.

    Answers 200 when there is nothing (left) to erase, so a second delivery is harmless,
    and 500 with a fixed text when the erasure fails: nothing is changed then and Shopify
    delivers the webhook again. Logs carry counts and integration ids only.
    """
    body = await _verify_webhook(request, x_shopify_hmac_sha256)

    try:
        payload = json.loads(body)
    except ValueError:  # not JSON, or not UTF-8 (UnicodeDecodeError is a ValueError)
        logger.warning("GDPR shop redact: payload is not JSON; nothing erased")
        return {"status": "acknowledged", "message": "Payload could not be read"}

    shop_domain = payload.get("shop_domain") if isinstance(payload, dict) else None
    if not shop_domain or not isinstance(shop_domain, str):
        logger.warning("GDPR shop redact: missing shop_domain in payload")
        return {"status": "acknowledged", "message": "No shop_domain provided"}

    try:
        result = await ShopErasureService(db).erase_shop(shop_domain)
    except Exception as exc:
        logger.error("GDPR shop redact: erasure failed and was rolled back (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail=SHOP_REDACT_FAILED) from exc

    if result is None:
        logger.info("GDPR shop redact: no integration of this shop; nothing erased")
        return {"status": "acknowledged", "message": "No data found for shop"}

    logger.info(
        "GDPR shop redact complete: integrations=%s deleted=%s products_kept_for_audit=%d "
        "products_unlinked_only=%d rules_unscoped=%d",
        [str(integration_id) for integration_id in result.integration_ids],
        dict(sorted(result.counts.items())),
        result.products_kept_for_audit,
        result.products_unlinked_only,
        result.rules_unscoped,
    )

    return {"status": "acknowledged", "message": "Shop data redacted"}

# backend/api/v1/routes/webhooks.py

"""
Webhook Routes

Handles incoming webhooks from Shopify and WooCommerce
for real-time product updates.

Updated to use modular integration services with circuit breaker support.

FIXED (2026-12-01): POST /webhooks/shopify/{integration_id} handles product topics only.
Registration used to send every topic here, app/uninstalled and app_subscriptions/update
included, and this route decided by "create"/"delete" in the topic name: app/uninstalled
became a product "update" for the shop's id, and the billing handlers never ran. Those topics
are now registered at the billing routes (services/integration/shopify_webhooks.py); a
delivery of any topic other than products/create, products/update or products/delete that
still arrives here (a subscription registered before the change) is verified, answered 200
and logged, and changes nothing.

FIXED (2026-12-11, auth-rv-2): a webhook that failed to process answered 500 with the
exception's text (SQL from the database, the store API's message). It is logged with its
traceback, and the answer is a fixed text.
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.deps import get_current_user
from core.encryption import decrypt_token
from core.rate_limit import WEBHOOK_RATE_LIMIT, WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.integration import EcommercePlatform, Integration, IntegrationStatus
from models.user import User
from services.integration import (
    CircuitOpenError,
    ShopifyService,
    SyncService,
    SyncTemporarilyUnavailable,
    WooCommerceService,
)
from services.integration.token_manager import get_access_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


# ==================== Shopify Webhooks ====================

# The topics this route handles, and what each one does to the product.
_SHOPIFY_PRODUCT_TOPICS = {
    "products/create": "create",
    "products/update": "update",
    "products/delete": "delete",
}


@router.post("/shopify/{integration_id}")
@limiter.limit(WEBHOOK_RATE_LIMIT)
async def shopify_webhook(
    request: Request,
    integration_id: str,
    db: AsyncSession = Depends(get_session),
    x_shopify_topic: str | None = Header(None),
    x_shopify_hmac_sha256: str | None = Header(None),
    x_shopify_shop_domain: str | None = Header(None),
):
    """
    Handle incoming Shopify product webhooks.

    Headers:
    - X-Shopify-Topic: "products/create", "products/update" or "products/delete"; any other
      topic is answered 200 and changes nothing (after the signature is checked)
    - X-Shopify-Hmac-Sha256: HMAC signature for verification
    - X-Shopify-Shop-Domain: The shop domain
    """
    body = await request.body()

    try:
        integration_uuid = UUID(integration_id)
    except ValueError:
        integration_uuid = None
    integration = None
    if integration_uuid is not None:
        stmt = select(Integration).where(
            Integration.id == integration_uuid,
            Integration.platform == EcommercePlatform.SHOPIFY,
        )
        result = await db.execute(stmt)
        integration = result.scalars().first()

    if not integration:
        logger.warning(f"Shopify webhook for unknown integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    if not x_shopify_hmac_sha256:
        logger.warning(f"Missing HMAC header on Shopify webhook for integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing webhook signature")

    webhook_secret = _get_shopify_webhook_secret(integration)
    if not webhook_secret:
        logger.error(f"No webhook secret configured for integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Webhook secret not configured")

    service = ShopifyService()
    if not service.verify_webhook_signature(body, x_shopify_hmac_sha256, webhook_secret):
        logger.warning(f"Invalid Shopify webhook signature for integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    # Verified; now the topic, before the integration's status: a topic that is not about a
    # product (app/uninstalled, app_subscriptions/update from a registration made before
    # these topics went to the billing routes) is acknowledged, or Shopify sends it again.
    action = _SHOPIFY_PRODUCT_TOPICS.get(x_shopify_topic or "")
    if action is None:
        logger.info(
            "Shopify webhook for integration %s: topic %r is not a product topic; acknowledged, nothing done",
            integration_id,
            (x_shopify_topic or "")[:64],
        )
        return {"status": "ignored", "reason": "Not a product topic"}

    if integration.status != IntegrationStatus.ACTIVE:
        logger.warning(f"Shopify webhook for inactive integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Integration is not active")

    try:
        payload = await request.json()
    except Exception as e:
        logger.error(f"Failed to parse Shopify webhook payload: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload") from e

    product_id = str(payload.get("id", ""))
    if not product_id:
        return {"status": "ignored", "reason": "No product ID"}

    try:
        sync_service = SyncService(db)
        link = await sync_service.sync_single_product(
            integration_id=integration.id,
            external_product_id=product_id,
            action=action,
        )

        logger.info(f"Shopify webhook processed: {x_shopify_topic} for product {product_id}")

        return {
            "status": "success",
            "action": action,
            "product_id": product_id,
            "link_id": str(link.id) if link else None,
        }

    except (CircuitOpenError, SyncTemporarilyUnavailable) as exc:
        logger.warning(f"Shopify webhook deferred (circuit open): {product_id}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service temporarily unavailable, please retry"
        ) from exc
    except Exception as e:
        logger.exception("Failed to process Shopify webhook %s for product %s", x_shopify_topic, product_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process the webhook."
        ) from e


def _get_shopify_webhook_secret(integration: Integration) -> str | None:
    """Get webhook secret for Shopify signature verification."""
    if integration.webhook_secret_encrypted:
        return decrypt_token(integration.webhook_secret_encrypted)
    return getattr(settings, "SHOPIFY_CLIENT_SECRET", None)


# ==================== WooCommerce Webhooks ====================


@router.post("/woocommerce/{integration_id}")
@limiter.limit(WEBHOOK_RATE_LIMIT)
async def woocommerce_webhook(
    request: Request,
    integration_id: str,
    db: AsyncSession = Depends(get_session),
    x_wc_webhook_topic: str | None = Header(None),
    x_wc_webhook_signature: str | None = Header(None),
    x_wc_webhook_source: str | None = Header(None),
):
    """
    Handle incoming WooCommerce webhooks.

    Headers:
    - X-WC-Webhook-Topic: e.g., "product.created", "product.updated"
    - X-WC-Webhook-Signature: HMAC signature for verification
    - X-WC-Webhook-Source: The store URL
    """
    body = await request.body()

    stmt = select(Integration).where(
        Integration.id == integration_id,
        Integration.platform == EcommercePlatform.WOOCOMMERCE,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        logger.warning(f"WooCommerce webhook for unknown integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    if integration.status != IntegrationStatus.ACTIVE:
        logger.warning(f"WooCommerce webhook for inactive integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Integration is not active")

    if not x_wc_webhook_signature:
        logger.warning(f"Missing HMAC header on WooCommerce webhook for integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing webhook signature")

    webhook_secret = _get_woocommerce_webhook_secret(integration)
    if not webhook_secret:
        logger.error(f"No webhook secret configured for WooCommerce integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Webhook secret not configured")

    service = WooCommerceService()
    if not service.verify_webhook_signature(body, x_wc_webhook_signature, webhook_secret):
        logger.warning(f"Invalid WooCommerce webhook signature for integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    try:
        payload = await request.json()
    except Exception as e:
        logger.error(f"Failed to parse WooCommerce webhook payload: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload") from e

    product_id = str(payload.get("id", ""))
    if not product_id:
        return {"status": "ignored", "reason": "No product ID"}

    action = "update"
    if x_wc_webhook_topic:
        if "created" in x_wc_webhook_topic:
            action = "create"
        elif "deleted" in x_wc_webhook_topic:
            action = "delete"

    try:
        sync_service = SyncService(db)
        link = await sync_service.sync_single_product(
            integration_id=integration.id,
            external_product_id=product_id,
            action=action,
        )

        logger.info(f"WooCommerce webhook processed: {x_wc_webhook_topic} for product {product_id}")

        return {
            "status": "success",
            "action": action,
            "product_id": product_id,
            "link_id": str(link.id) if link else None,
        }

    except (CircuitOpenError, SyncTemporarilyUnavailable) as exc:
        logger.warning(f"WooCommerce webhook deferred (circuit open): {product_id}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service temporarily unavailable, please retry"
        ) from exc
    except Exception as e:
        logger.exception("Failed to process WooCommerce webhook %s for product %s", x_wc_webhook_topic, product_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process the webhook."
        ) from e


def _get_woocommerce_webhook_secret(integration: Integration) -> str | None:
    """Get webhook secret for WooCommerce signature verification."""
    if integration.webhook_secret_encrypted:
        return decrypt_token(integration.webhook_secret_encrypted)
    try:
        access_token = decrypt_token(integration.access_token_encrypted)
        if ":" in access_token:
            return access_token.split(":", 1)[1]
    except Exception:
        pass
    return None


# ==================== Webhook Registration ====================


@router.post("/{integration_id}/register")
@limiter.limit(WRITE_RATE_LIMIT)
async def register_webhooks(
    request: Request,
    integration_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    Register webhooks with the e-commerce platform.
    Called after OAuth is complete to set up automatic product sync.
    """
    stmt = select(Integration).where(
        Integration.id == integration_id,
        Integration.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    if integration.status != IntegrationStatus.ACTIVE:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Integration is not active")

    if integration.platform == EcommercePlatform.SHOPIFY:
        service = ShopifyService()
        callback_url = f"{settings.BACKEND_URL}/api/v1/webhooks/shopify/{integration_id}"
    elif integration.platform == EcommercePlatform.WOOCOMMERCE:
        service = WooCommerceService()
        callback_url = f"{settings.BACKEND_URL}/api/v1/webhooks/woocommerce/{integration_id}"
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported platform")

    access_token = await get_access_token(db, integration, decrypt=decrypt_token)

    try:
        results = await service.register_webhooks(
            store_url=integration.store_url,
            access_token=access_token,
            callback_url=callback_url,
        )
    except CircuitOpenError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Platform temporarily unavailable"
        ) from exc

    webhook_ids = [r.webhook_id for r in results if r.success and r.webhook_id]
    if webhook_ids and hasattr(integration, "webhook_ids"):
        integration.webhook_ids = webhook_ids
        db.add(integration)
        await db.commit()

    successes = [r for r in results if r.success]
    failures = [r for r in results if not r.success]

    logger.info(f"Registered {len(successes)}/{len(results)} webhooks for integration {integration_id}")

    return {
        "status": "completed",
        "registered": len(successes),
        "failed": len(failures),
        "callback_url": callback_url,
        "details": [
            {"topic": r.topic, "success": r.success, "webhook_id": r.webhook_id, "error": r.error} for r in results
        ],
    }


@router.delete("/{integration_id}/unregister")
@limiter.limit(WRITE_RATE_LIMIT)
async def unregister_webhooks(
    request: Request,
    integration_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    Unregister all webhooks for an integration.
    Called when disconnecting an integration.
    """
    stmt = select(Integration).where(
        Integration.id == integration_id,
        Integration.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    webhook_ids = getattr(integration, "webhook_ids", None) or []
    if not webhook_ids:
        return {"status": "ok", "message": "No webhooks to unregister"}

    if integration.platform == EcommercePlatform.SHOPIFY:
        service = ShopifyService()
    elif integration.platform == EcommercePlatform.WOOCOMMERCE:
        service = WooCommerceService()
    else:
        return {"status": "error", "message": "Unsupported platform"}

    try:
        access_token = await get_access_token(db, integration, decrypt=decrypt_token)
        success = await service.unregister_webhooks(
            store_url=integration.store_url,
            access_token=access_token,
            webhook_ids=webhook_ids,
        )
    except Exception as e:
        logger.warning(f"Failed to unregister webhooks: {e}")
        success = False

    if hasattr(integration, "webhook_ids"):
        integration.webhook_ids = []
        db.add(integration)
        await db.commit()

    return {
        "status": "ok" if success else "partial",
        "message": "Webhooks unregistered" if success else "Some webhooks may not have been unregistered",
    }


# ==================== Health Check ====================


@router.get("/status")
async def webhook_status(request: Request):
    """Webhook endpoint health check."""
    return {
        "status": "active",
        "endpoints": {
            "shopify": "/api/v1/webhooks/shopify/{integration_id}",
            "woocommerce": "/api/v1/webhooks/woocommerce/{integration_id}",
        },
    }

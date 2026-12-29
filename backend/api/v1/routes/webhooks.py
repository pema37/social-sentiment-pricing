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
and logged, and changes nothing. But for app/uninstalled, since 2026-12-23 (BUG-815, below).

FIXED (2026-12-11, auth-rv-2): a webhook that failed to process answered 500 with the
exception's text (SQL from the database, the store API's message). The answer is a fixed
text, and the log line names the exception's type (2026-12-23: it was logged with its
traceback, which ends with that text).

FIXED (2026-12-16): POST /webhooks/woocommerce/{integration_id} with an id that is not a UUID
answered 503 through the database error handler (a critical log line, Sentry, and in
production an alert). It is answered as an unknown integration: 404, before the signature
and the payload are looked at.

FIXED (2026-12-23): BUG-640.
- POST /webhooks/{integration_id}/register goes through WebhookRegistrationService, as a new
  connection does: it gives a WooCommerce store's webhooks the secret their deliveries are
  verified with. Before, no delivery of any WooCommerce webhook could be verified.
- A verified delivery for an integration that is paused is answered 200 and changes nothing. It
  got 400, and repeated failures end the store's side: WooCommerce disables the webhook, Shopify
  deletes the subscription, and once the integration was active again no product change arrived
  any more. A disconnected integration is still answered 400: its webhooks are to end.
- One for an integration in error, which got 400 too, is processed as for an active one. The
  health poll sets that status for one throttled or lost answer and ends it half an hour later,
  without a sync: what was refused or dropped meanwhile stayed unknown here.
- WooCommerce deliveries, which this route had never accepted before: the product is taken from
  the delivery (the store is not asked for it again); one that is in the store's trash loses its
  link, as in a full sync; a change of a variation, sent under the variation's own id, updates
  its product; a topic that is not about products changes nothing; and one that needed the store
  while it did not answer is answered 200, as WooCommerce never sends a delivery again and counts
  every failure.
- A payload that is JSON but not an object is a 400. It was a 500.

FIXED (2026-12-23): BUG-012. POST /webhooks/{integration_id}/register answered 500 for a store
whose saved token cannot be read or was refused (now 400, reconnect the store), and for an
expired Shopify token that could not be renewed just then (now 503).
2026-12-24: such a store is set to ERROR, here and by DELETE /webhooks/{integration_id}/unregister,
so that its merchant can reconnect it. And POST /webhooks/shopify/{integration_id} verifies with the
app's client secret alone, which Shopify signs an app's webhooks with. It used to prefer a secret
stored with the integration, and answered 500 when that could not be read. Nothing stores one for a
Shopify store (webhook_registration.py), and with one no delivery could be verified.

FIXED (2026-12-23): BUG-815. An app/uninstalled that arrives here, from a shop whose webhooks
were registered before 2026-12-01, is recorded as at the billing route
(services/integration/shopify_uninstall.py). It was acknowledged and changed nothing: the shop's
tokens and plan stayed, and when the app was installed again, the new token went into the old
connection, whoever installed it.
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
from core.request_body import MIB, body_limit
from db.session import get_session
from models.integration import EcommercePlatform, Integration, IntegrationStatus
from models.user import User
from services.integration import (
    CircuitOpenError,
    ShopifyService,
    SyncService,
    SyncTemporarilyUnavailable,
    WebhookRegistrationService,
    WooCommerceService,
)
from services.integration.exceptions import CredentialsInvalidError
from services.integration.shopify_uninstall import parse_triggered_at, record_uninstall, shop_host_of
from services.integration.stored_credentials import credential_reader, record_reconnect_required
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token
from services.integration.webhook_registration import IntegrationNotActiveError
from services.integration.woocommerce_service import is_in_trash

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])

# A Shopify product with all the 2,048 variants it can have makes 1.3 MB without its description. Generous,
# because a store stops sending when its deliveries are refused.
MAX_WEBHOOK_BODY_BYTES = 10 * MIB


def _refuse_a_disconnected(integration: Integration) -> None:
    """400: the store is to stop sending, and both platforms end a webhook that keeps failing."""
    if integration.status == IntegrationStatus.DISCONNECTED:
        logger.warning(f"{integration.platform.name} webhook for a disconnected integration: {integration.id}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Integration is not active")


def _acknowledge_if_paused(integration: Integration) -> dict | None:
    """
    The answer to a verified delivery for an integration its merchant paused: 200, nothing done.
    Refusals would end the store's webhook. None for any other integration, one in error
    included: that is often one lost answer to the health poll, and nothing fetches later what
    changed meanwhile.
    """
    if integration.status != IntegrationStatus.PAUSED:
        return None
    logger.info("Webhook for integration %s, which is paused: acknowledged, nothing done", integration.id)
    return {"status": "ignored", "reason": "Integration is not active"}


async def _read_payload(request: Request, platform: str) -> dict:
    """The delivery's JSON object. 400 for anything else."""
    try:
        payload = await request.json()
    except Exception as e:
        # The type only (2026-12-21): the parser's message is not for the log.
        logger.error("Failed to parse %s webhook payload: %s", platform, type(e).__name__)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload") from e
    if not isinstance(payload, dict):
        logger.error("%s webhook payload is not an object: %s", platform, type(payload).__name__)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload")
    return payload


# ==================== Shopify Webhooks ====================

# The topics this route handles, and what each one does to the product.
_SHOPIFY_PRODUCT_TOPICS = {
    "products/create": "create",
    "products/update": "update",
    "products/delete": "delete",
}


@router.post("/shopify/{integration_id}")
@body_limit(MAX_WEBHOOK_BODY_BYTES)
@limiter.limit(WEBHOOK_RATE_LIMIT)
async def shopify_webhook(
    request: Request,
    integration_id: str,
    db: AsyncSession = Depends(get_session),
    x_shopify_topic: str | None = Header(None),
    x_shopify_hmac_sha256: str | None = Header(None),
    x_shopify_shop_domain: str | None = Header(None),
    x_shopify_triggered_at: str | None = Header(None),
):
    """
    Handle incoming Shopify product webhooks, and an app/uninstalled registered here before
    2026-12-01.

    Headers:
    - X-Shopify-Topic: "products/create", "products/update", "products/delete" or
      "app/uninstalled"; any other topic is answered 200 and changes nothing (after the
      signature is checked)
    - X-Shopify-Hmac-Sha256: HMAC signature for verification
    - X-Shopify-Shop-Domain: The shop domain
    - X-Shopify-Triggered-At: When the event happened (read for app/uninstalled)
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
        # The path text is the caller's (no sign-in): log the parsed id, never the text.
        logger.warning("Shopify webhook for unknown integration: %s", integration_uuid or "(not a UUID)")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    if not x_shopify_hmac_sha256:
        logger.warning(f"Missing HMAC header on Shopify webhook for integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing webhook signature")

    webhook_secret = settings.SHOPIFY_CLIENT_SECRET
    if not webhook_secret:
        logger.error("SHOPIFY_CLIENT_SECRET is not set: no Shopify webhook can be verified")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Webhook secret not configured")

    service = ShopifyService()
    if not service.verify_webhook_signature(body, x_shopify_hmac_sha256, webhook_secret):
        logger.warning(f"Invalid Shopify webhook signature for integration: {integration_id}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    # Verified; now the topic, before the integration's status. A registration made before the
    # app topics went to the billing routes still sends them here: app/uninstalled is recorded,
    # and app_subscriptions/update is acknowledged, as any topic that is not about a product, or
    # Shopify sends it again.
    if x_shopify_topic == "app/uninstalled":
        return await _record_shopify_uninstall(request, db, x_shopify_triggered_at)
    action = _SHOPIFY_PRODUCT_TOPICS.get(x_shopify_topic or "")
    if action is None:
        logger.info(
            "Shopify webhook for integration %s: topic %r is not a product topic; acknowledged, nothing done",
            integration_id,
            (x_shopify_topic or "")[:64],
        )
        return {"status": "ignored", "reason": "Not a product topic"}

    _refuse_a_disconnected(integration)
    if (acknowledged := _acknowledge_if_paused(integration)) is not None:
        return acknowledged

    payload = await _read_payload(request, "Shopify")
    product_id = str(payload.get("id") or "")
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
        # Shopify sends it again, for up to four hours.
        logger.warning(f"Shopify webhook deferred (the store could not be asked): {product_id}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service temporarily unavailable, please retry"
        ) from exc
    except Exception as e:
        # The type only: a traceback ends with the exception's text (SQL with its values, a store's answer).
        logger.error(
            "Failed to process Shopify webhook %s for product %s: %s", x_shopify_topic, product_id, type(e).__name__
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process the webhook."
        ) from e


async def _record_shopify_uninstall(request: Request, db: AsyncSession, triggered_at: str | None) -> dict:
    """
    A verified app/uninstalled (BUG-815). The signature is the app's, whichever integration the
    address names, and it covers the body only. So the shop is the one the body names, and
    nothing changes for a body that names none: a product's, sent again under this topic, does not.
    """
    payload = await _read_payload(request, "Shopify")
    shop = shop_host_of(payload.get("myshopify_domain"))
    if shop is None:
        logger.warning("Shopify app/uninstalled webhook: the body names no shop; acknowledged, nothing done")
        return {"status": "acknowledged"}
    try:
        await record_uninstall(db, shop, triggered_at=parse_triggered_at(triggered_at))
    except Exception as e:
        # Shopify sends it again, for up to four hours. The type only, as above.
        logger.error("Failed to record the Shopify app/uninstalled webhook of %s: %s", shop, type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process the webhook."
        ) from e
    return {"status": "acknowledged"}


# ==================== WooCommerce Webhooks ====================

# The topics this route handles, and what each one does to the product. The registration asks for
# the first four; the last is for a webhook made by hand.
_WOOCOMMERCE_PRODUCT_TOPICS = {
    "product.created": "create",
    "product.updated": "update",
    "product.deleted": "delete",
    "product.restored": "update",
    "product.published": "update",
}


@router.post("/woocommerce/{integration_id}")
@body_limit(MAX_WEBHOOK_BODY_BYTES)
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
    - X-WC-Webhook-Topic: "product.created", "product.updated", "product.deleted", ...; one that
      is not about products is answered 200 and changes nothing (after the signature is checked)
    - X-WC-Webhook-Signature: HMAC signature for verification
    - X-WC-Webhook-Source: The store URL
    """
    body = await request.body()

    # An id that is not a UUID is an unknown integration, answered as one (the Shopify route
    # reads its id the same way). It was bound to the UUID column as text: the database
    # driver refused it, and the database error handler answered 503, logged it at critical
    # level and, in production, sent an alert, for any request to this public route.
    try:
        integration_uuid = UUID(integration_id)
    except ValueError:
        integration_uuid = None
    integration = None
    if integration_uuid is not None:
        stmt = select(Integration).where(
            Integration.id == integration_uuid,
            Integration.platform == EcommercePlatform.WOOCOMMERCE,
        )
        result = await db.execute(stmt)
        integration = result.scalars().first()

    if not integration:
        # The path text is the caller's (no sign-in): log the parsed id, never the text.
        logger.warning("WooCommerce webhook for unknown integration: %s", integration_uuid or "(not a UUID)")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    _refuse_a_disconnected(integration)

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

    action = _WOOCOMMERCE_PRODUCT_TOPICS.get(x_wc_webhook_topic or "")
    if action is None:
        logger.info(
            "WooCommerce webhook for integration %s: topic %r is not a product topic; acknowledged, nothing done",
            integration_id,
            (x_wc_webhook_topic or "")[:64],
        )
        return {"status": "ignored", "reason": "Not a product topic"}

    if (acknowledged := _acknowledge_if_paused(integration)) is not None:
        return acknowledged

    payload = await _read_payload(request, "WooCommerce")
    product_id = str(payload.get("id") or "")
    product = None
    if payload.get("type") == "variation":
        # Sent under the variation's own id. The app keeps a product with variations as one
        # product, as the full sync does, so it is that one's price that may be another now.
        product_id = str(payload.get("parent_id") or "")
        action = "update"
    elif is_in_trash(payload):
        action = "delete"
    elif action != "delete":
        product = service.product_in_webhook(payload)
    if not product_id:
        return {"status": "ignored", "reason": "No product ID"}

    try:
        sync_service = SyncService(db)
        link = await sync_service.sync_single_product(
            integration_id=integration.id,
            external_product_id=product_id,
            action=action,
            product=product,
        )

        logger.info(f"WooCommerce webhook processed: {x_wc_webhook_topic} for product {product_id}")

        return {
            "status": "success",
            "action": action,
            "product_id": product_id,
            "link_id": str(link.id) if link else None,
        }

    except (CircuitOpenError, SyncTemporarilyUnavailable):
        # Not an error: WooCommerce does not send it again, and a few errors in a row end the webhook.
        logger.warning(
            "WooCommerce webhook %s of integration %s: the store could not be asked for product %s, nothing done",
            x_wc_webhook_topic,
            integration_id,
            product_id,
        )
        return {"status": "ignored", "reason": "The store could not be asked for the product"}
    except Exception as e:
        # The type only: a traceback ends with the exception's text (SQL with its values, a store's answer).
        logger.error(
            "Failed to process WooCommerce webhook %s for product %s: %s",
            x_wc_webhook_topic,
            product_id,
            type(e).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process the webhook."
        ) from e


def _get_woocommerce_webhook_secret(integration: Integration) -> str | None:
    """
    The secret the store signs with: the one the registration gave its webhooks
    (WebhookRegistrationService). None when it cannot be read (saved under another
    ENCRYPTION_KEY): registering the webhooks again replaces it.

    Without a stored one, the store's consumer secret: what the merchant can have set as the
    secret of a webhook made by hand.
    """
    if integration.webhook_secret_encrypted:
        try:
            return decrypt_token(integration.webhook_secret_encrypted)
        except ValueError:
            return None
    try:
        access_token = decrypt_token(integration.access_token_encrypted)
        if ":" in access_token:
            return access_token.split(":", 1)[1]
    except Exception:
        pass
    return None


# ==================== Webhook Registration ====================


def _owned_integration_id(integration_id: str) -> UUID:
    """The path's integration id. One that is not a UUID names no integration: 404, as for an
    unknown id. Compared as text with the UUID column, it made the database driver refuse the
    parameter, and the database error handler answered 503, logged it at critical level and,
    in production, sent an alert (2026-12-16, follow-up of the WooCommerce webhook fix)."""
    try:
        return UUID(integration_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found") from None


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
        Integration.id == _owned_integration_id(integration_id),
        Integration.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    if integration.status != IntegrationStatus.ACTIVE:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Integration is not active")

    try:
        results = await WebhookRegistrationService(db).register_webhooks(integration.id)
    except IntegrationNotActiveError as exc:  # disconnected while the store was being asked
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Integration is not active") from exc
    except CredentialsInvalidError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Stored credentials are invalid. Please reconnect your integration.",
        ) from exc
    except (CircuitOpenError, TokenRefreshUnavailableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Platform temporarily unavailable"
        ) from exc

    registered = sum(1 for r in results if r.success)

    return {
        "status": "completed",
        "registered": registered,
        "failed": len(results) - registered,
        "callback_url": (
            f"{settings.BACKEND_URL.rstrip('/')}/api/v1/webhooks/{integration.platform.value}/{integration.id}"
        ),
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
        Integration.id == _owned_integration_id(integration_id),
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

    await db.commit()  # the connection goes back to the pool while the store answers (BUG-726)
    try:
        access_token = await get_access_token(db, integration, decrypt=credential_reader(integration, decrypt_token))
        success = await service.unregister_webhooks(
            store_url=integration.store_url,
            access_token=access_token,
            webhook_ids=webhook_ids,
        )
    except Exception as e:
        # The type only (2026-12-21): a store client's error can quote the store's addresses and answers.
        logger.warning("Failed to unregister webhooks: %s", type(e).__name__)
        success = False
        if isinstance(e, CredentialsInvalidError):
            await record_reconnect_required(db, integration)  # saved below, with the ids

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

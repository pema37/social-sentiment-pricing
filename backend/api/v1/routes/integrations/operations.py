# backend/api/v1/routes/integrations/operations.py
"""Price push and health check endpoints.

FIXED (2026-03-13): check_integration_health now persists status changes
back to the integrations table.

Previously: health_check() detected UNAUTHORIZED but only returned the
result to the caller — the DB record stayed ACTIVE forever, which caused
init_oauth to block reconnects with "already connected".

Now:
- UNHEALTHY / UNAUTHORIZED  → writes IntegrationStatus.ERROR + error_message
- HEALTHY                   → writes IntegrationStatus.ACTIVE, clears error_message
- decrypt failure           → writes IntegrationStatus.ERROR immediately

This is the single source of truth for integration health state.

FIXED (2026-12-11, audit-r2-5): push_price changed the store's price and recorded only the
link's store price: the product's current_price stayed stale and no PriceHistory row recorded
the change. It now sets the price of the link's product, through EcommercePushService.push_price
(every active link of the product, refused when their store prices differ), and commits it with
its MANUAL PriceHistory row; a price outside the product's min/max bounds is refused (422).
Neither route logs an exception's text when a token cannot be decrypted, only its type.
When one store took the price and another did not, nothing changes in ActualPrice (AP-003) and
the answer names the stores that already have the new price.
"""

import logging
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.encryption import decrypt_token
from core.rate_limit import WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    ProductIntegrationLink,
)
from models.price_history import ChangeReason
from models.product import Product
from models.user import User
from schemas.integration import (
    IntegrationHealthResponse,
    PricePushRequest,
    PricePushResponse,
)
from services.integration import (
    EcommerceService,
    ShopifyService,
    WooCommerceService,
)
from services.integration.schemas import ConnectionStatus
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token
from services.pricing.ecommerce_push_service import (
    VARIANT_PRICES_DIFFER,
    VARIANT_PRICES_DIFFER_MESSAGE,
    EcommercePushService,
)
from services.pricing.price_audit import record_price_change
from services.pricing.price_events import emit_price_changed

logger = logging.getLogger(__name__)

router = APIRouter()

# What push_price answers when the push failed: fixed texts, never a store's or an exception's own.
_SYNC_OFF = "Price sync is turned off for this product link. Turn it on to push prices to it."
_PUSH_FAILED = "The price could not be updated in every linked store. Check your store and try again."
_PUSH_FAILURE_TEXT = {
    "CREDENTIALS_INVALID_RECONNECT_REQUIRED": (
        "Your store refused ActualPrice's credentials. Reconnect your store in Settings → Integrations."
    ),
    "METADATA_FLUSH_FAILED": "The store took the new price, but ActualPrice could not record the push. Try again.",
}


async def _stores_that_took_the_price(db: AsyncSession, push: dict) -> list[str]:
    """
    The stores (their URLs) of the links that took the new price in a push that failed at
    another link, in the order of the pushes; [] when none did, or when they cannot be read.
    """
    took = [detail.get("link_id") for detail in push.get("details") or [] if detail.get("success")]
    took = [link_id for link_id in took if link_id]
    if not took:
        return []
    try:
        rows = await db.execute(
            select(ProductIntegrationLink.id, Integration.store_url)
            .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
            .where(ProductIntegrationLink.id.in_([UUID(link_id) for link_id in took]))
        )
        store_of = {str(link_id): store_url for link_id, store_url in rows.all()}
    except Exception as exc:
        logger.warning(f"Could not read the stores that took the new price: {type(exc).__name__}")
        return []
    return list(dict.fromkeys(store_of[link_id] for link_id in took if link_id in store_of))


def get_ecommerce_service(platform: EcommercePlatform) -> EcommerceService:
    """Factory to get the right service for the platform."""
    if platform == EcommercePlatform.SHOPIFY:
        return ShopifyService()
    elif platform == EcommercePlatform.WOOCOMMERCE:
        return WooCommerceService()
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported platform: {platform}",
        )


@router.post("/{integration_id}/push-price", response_model=PricePushResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def push_price(
    request: Request,
    integration_id: UUID,
    price_request: PricePushRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Set the price of the link's product and push it to the store.

    audit-r2-5 (2026-12-11): the product has one price, so the new price goes to every active
    link of the product (its variants, in every connected store) through
    EcommercePushService.push_price, as an applied recommendation's does; when their store
    prices differ, nothing is pushed (409). When every store took the price, the product's
    current_price is the new price, committed with its MANUAL PriceHistory row. Refused first:
    a price outside the product's min/max bounds (422) and a link whose price sync is off (422).
    A failed push changes nothing in ActualPrice and answers success false with a fixed text,
    which names the stores that already took the new price (they keep it; AP-003).
    """
    user_id = current_user.id  # read now: a rollback below expires the instance
    stmt = select(Integration).where(
        Integration.id == integration_id,
        Integration.user_id == user_id,
    )
    db_result = await db.execute(stmt)
    integration = db_result.scalars().first()

    if not integration:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Integration not found",
        )

    if integration.status != IntegrationStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Integration is not active",
        )

    stmt = select(ProductIntegrationLink).where(
        ProductIntegrationLink.id == price_request.product_link_id,
        ProductIntegrationLink.integration_id == integration_id,
    )
    link_result = await db.execute(stmt)
    link = link_result.scalars().first()

    if not link:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product link not found",
        )

    product = await db.get(Product, link.product_id)
    if product is None or product.user_id != user_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product link not found",
        )

    # EcommercePushService.push_price pushes to the links whose price sync is on only.
    if not link.sync_enabled:
        # 422 as a number: Starlette deprecates the name HTTP_422_UNPROCESSABLE_ENTITY.
        raise HTTPException(status_code=422, detail=_SYNC_OFF)

    new_price = price_request.new_price
    min_price, max_price = product.min_price, product.max_price
    if (min_price is not None and new_price < min_price) or (max_price is not None and new_price > max_price):
        raise HTTPException(
            status_code=422,
            detail=(
                f"The new price {new_price} is outside this product's price bounds "
                f"(min {min_price if min_price is not None else 'none'}, "
                f"max {max_price if max_price is not None else 'none'}). Change the price, or the bounds."
            ),
        )

    # No store is called when this store's credentials cannot be read.
    try:
        decrypt_token(integration.access_token_encrypted)
    except Exception as exc:
        # The exception's type only: never a token, nor text that could hold one.
        logger.warning(f"Failed to decrypt token for integration {integration_id}: {type(exc).__name__}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Stored credentials are invalid. Please reconnect your integration.",
        ) from exc

    link_id, product_id, old_price = link.id, product.id, product.current_price
    compare_at_price = price_request.compare_at_price
    product.current_price = new_price
    push = await EcommercePushService(db).push_price(
        product,
        compare_at_price=None if compare_at_price is None else float(compare_at_price),
    )

    if not push.get("success"):
        error_code = push.get("error_code")
        # Nothing of the push is kept: the product's price and the links' store prices.
        await db.rollback()
        logger.warning(
            f"Price push failed for product link {link_id} (product {product_id}): {error_code}; "
            f"{push.get('platforms_pushed') or 0} store link(s) took the new price"
        )
        if error_code == VARIANT_PRICES_DIFFER:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=VARIANT_PRICES_DIFFER_MESSAGE)
        text = _PUSH_FAILURE_TEXT.get(error_code, _PUSH_FAILED)
        # A store that took the price keeps it (AP-003 keeps the old one in ActualPrice): say which.
        stores = await _stores_that_took_the_price(db, push)
        if stores:
            text = (
                f"{text} Stores that already have the new price: {', '.join(stores)}. ActualPrice kept the old price."
            )
        return PricePushResponse(
            success=False,
            product_link_id=link_id,
            old_price=None,
            new_price=new_price,
            error=text,
        )

    product.updated_at = datetime.now(UTC)
    db.add(product)
    record_price_change(
        db,
        product_id=product_id,
        user_id=user_id,
        old_price=old_price,
        new_price=new_price,
        reason=ChangeReason.MANUAL,
    )
    await db.commit()
    await emit_price_changed(product_id, user_id, old_price, new_price)

    # The store's price of the requested link before the push, as the store reported it.
    store_old_price = next(
        (detail.get("old_price") for detail in push.get("details", []) if detail.get("link_id") == str(link_id)),
        None,
    )
    logger.info(
        f"Price pushed for product link {link_id} (product {product_id}): {old_price} -> {new_price}, "
        f"{push.get('platforms_pushed')} store link(s)"
    )
    return PricePushResponse(
        success=True,
        product_link_id=link_id,
        old_price=None if store_old_price is None else Decimal(str(store_old_price)),
        new_price=new_price,
        error=None,
    )


@router.get("/{integration_id}/health", response_model=IntegrationHealthResponse)
async def check_integration_health(
    request: Request,
    integration_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Check if an integration connection is healthy.

    FIXED (2026-03-13): Persists the result back to the integrations table
    so that:
    - A failed token is immediately visible in the DB (status = ERROR)
    - init_oauth can detect the ERROR state and allow reconnect
    - The Celery health-poll task and this endpoint share the same write path
    """
    stmt = select(Integration).where(
        Integration.id == integration_id,
        Integration.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Integration not found",
        )

    # ── Decrypt token ──────────────────────────────────────────────────────
    # Guard: if the stored blob is corrupt / placeholder, fail fast and
    # write ERROR immediately so the frontend shows the reconnect CTA.
    try:
        access_token = await get_access_token(db, integration, decrypt=decrypt_token)
    except TokenRefreshUnavailableError:
        # FIXED (2026-12-15): the Shopify token expired and could not be refreshed just
        # now. Transient, not a reconnect: answered as unhealthy, the status left as it is.
        logger.warning("Integration %s: the Shopify token could not be refreshed yet", integration_id)
        return IntegrationHealthResponse(
            integration_id=integration.id,
            platform=integration.platform,
            store_url=integration.store_url,
            status=ConnectionStatus.UNHEALTHY.value,
            checked_at=datetime.now(UTC),
        )
    except Exception as exc:
        # The exception's type only: never a token, nor text that could hold one.
        logger.warning(f"Failed to decrypt token for integration {integration_id}: {type(exc).__name__}")
        integration.status = IntegrationStatus.ERROR
        integration.error_message = "Stored credentials are invalid. Please reconnect."
        integration.updated_at = datetime.now(UTC)
        db.add(integration)
        await db.commit()

        return IntegrationHealthResponse(
            integration_id=integration.id,
            platform=integration.platform,
            store_url=integration.store_url,
            status=ConnectionStatus.UNHEALTHY.value,
            checked_at=datetime.now(UTC),
        )

    # ── Run health check ───────────────────────────────────────────────────
    service = get_ecommerce_service(integration.platform)
    connection_status = await service.health_check(
        store_url=integration.store_url,
        access_token=access_token,
    )

    # ── Persist result back to DB ──────────────────────────────────────────
    # This is the fix: previously the status was returned to the caller
    # but never written to the DB, leaving a revoked token as ACTIVE forever.
    now = datetime.now(UTC)

    if connection_status == ConnectionStatus.HEALTHY:
        if integration.status != IntegrationStatus.ACTIVE:
            logger.info(f"Integration {integration_id} recovered → setting ACTIVE")
        integration.status = IntegrationStatus.ACTIVE
        integration.error_message = None

    else:
        # UNAUTHORIZED, RATE_LIMITED, UNHEALTHY all become ERROR in our model.
        # RATE_LIMITED is transient but we still surface it — the next
        # successful health check (manual or scheduled) will clear it.
        error_map = {
            ConnectionStatus.UNAUTHORIZED: ("Shopify access token was revoked. Reconnect your store."),
            ConnectionStatus.RATE_LIMITED: ("Shopify API rate limit hit. Will retry automatically."),
            ConnectionStatus.UNHEALTHY: ("Could not reach the store. Check the store URL."),
        }
        error_message = error_map.get(
            connection_status,
            f"Integration check failed: {connection_status.value}",
        )

        if integration.status != IntegrationStatus.ERROR:
            logger.warning(
                f"Integration {integration_id} health check failed ({connection_status.value}) → setting ERROR"
            )

        integration.status = IntegrationStatus.ERROR
        integration.error_message = error_message

    integration.updated_at = now
    db.add(integration)
    await db.commit()

    return IntegrationHealthResponse(
        integration_id=integration.id,
        platform=integration.platform,
        store_url=integration.store_url,
        status=connection_status.value,
        checked_at=now,
    )

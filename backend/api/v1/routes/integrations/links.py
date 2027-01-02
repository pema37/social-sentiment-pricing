# backend/api/v1/routes/integrations/links.py
"""Product link endpoints.

PATCHED (2026-02-21):
- create_product_link: Variant-aware duplicate check — no longer rejects
  variant B's link because variant A already exists for the same product
"""

from datetime import UTC, datetime
from uuid import UUID
from zlib import crc32

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import or_, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.integration import Integration, ProductIntegrationLink
from models.product import Product
from models.user import User
from schemas.integration import (
    ProductLinkCreate,
    ProductLinkListResponse,
    ProductLinkResponse,
)
from services.integration.sync_service import StoreItemGoneError, SyncService
from services.integration.unlinked_items import StoreItem, forget_items, store_item, unlink

router = APIRouter()


async def _store_to_link(
    db: AsyncSession, user_id: UUID, integration_id: UUID, product_id: UUID, item: StoreItem, *, lock: bool = False
) -> Integration:
    """
    The store of `item`, when the user may link it to this product: both are theirs, and nothing is linked
    to the item yet, not by a link that is off either.

    lock: until the commit, another such request for the item waits, and product and store cannot be deleted. It is
    no lock on a row that a sync waits for: a sync links the store's items first, and changes the store's row then.
    """
    store = select(Integration).where(Integration.id == integration_id, Integration.user_id == user_id)
    product = select(Product.id).where(Product.id == product_id, Product.user_id == user_id)
    if lock:
        key = crc32(f"link:{integration_id}:{item[0]}".encode())
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        store, product = (row.with_for_update(read=True, key_share=True) for row in (store, product))
    has_product = (await db.execute(product)).scalars().first() is not None
    integration = (await db.execute(store)).scalars().first()

    if not integration:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Integration not found",
        )
    if not has_product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    # FIX: Variant-aware duplicate check.
    # Old code only checked external_product_id, so creating variant B's
    # link was rejected because variant A's link already existed.
    external_product_id, external_variant_id = item
    variant = ProductIntegrationLink.external_variant_id
    if external_variant_id:
        same_variant = variant == external_variant_id
    else:  # a product without variants: its link can have the older form too (store_item)
        same_variant = or_(variant.is_(None), variant == external_product_id)
    stmt = select(ProductIntegrationLink.id).where(
        ProductIntegrationLink.integration_id == integration_id,
        ProductIntegrationLink.external_product_id == external_product_id,
        same_variant,
    )
    if (await db.execute(stmt)).scalars().first() is not None:
        raise _already_linked()
    return integration


def _already_linked() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="This external product variant is already linked",
    )


@router.post("/{integration_id}/links", response_model=ProductLinkResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def create_product_link(
    request: Request,
    integration_id: UUID,
    data: ProductLinkCreate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Link an SSP product to an external platform product/variant.

    The link gets the item's price in the store at once (BUG-674): until it has one, no new price is
    pushed to a product with several links. When the store cannot be asked now, the next sync gives it.
    404 for an item the store does not have.

    When the store has made all the sizes again that the merchant unlinked from the product, its new ones are
    linked, as a sync would link them all (BUG-1173). The answer is the first of them.
    """
    user_id = current_user.id
    item = store_item(data.external_product_id, data.external_variant_id or None)
    integration = await _store_to_link(db, user_id, integration_id, data.product_id, item)
    try:
        prices = await SyncService(db).read_item_prices(integration, *item, data.product_id)
    except StoreItemGoneError as gone:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Your store does not have this item any more, so it can't be linked.",
        ) from gone

    # Once more: while the store answered, a sync can have linked the item, or the product be deleted
    await _store_to_link(db, user_id, integration_id, data.product_id, item, lock=True)

    read_at = datetime.now(UTC) if prices else None
    links = [
        ProductIntegrationLink(
            product_id=data.product_id,
            integration_id=integration_id,
            external_product_id=item[0],
            external_variant_id=variant_id,
            external_price=price,
            external_compare_at_price=compare_at_price,
            last_price_pull_at=read_at,
        )
        for variant_id, (price, compare_at_price) in (prices or {item[1]: (None, None)}).items()
    ]

    db.add_all(links)
    try:
        if prices and item[1] not in prices:  # the store has none of the sizes any more that the notes name
            await db.flush()
            await forget_items(db, integration_id, lambda noted: noted.external_product_id == item[0])
        await db.commit()  # and no refresh: a deletion of the product that waited for this takes the link with it
    except DBAPIError as exc:
        # A sync links the very item just now: the unique key refuses this link, or the two wait for each other
        # and PostgreSQL ends this one (40P01)
        if not isinstance(exc, IntegrityError) and getattr(exc.orig, "sqlstate", None) != "40P01":
            raise
        raise _already_linked() from exc

    return ProductLinkResponse.model_validate(links[0])


@router.get("/{integration_id}/links", response_model=ProductLinkListResponse)
async def list_product_links(
    request: Request,
    integration_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """List all product links for an integration."""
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

    stmt = select(ProductIntegrationLink).where(
        ProductIntegrationLink.integration_id == integration_id,
    )
    result = await db.execute(stmt)
    links = list(result.scalars().all())

    return ProductLinkListResponse(
        links=[ProductLinkResponse.model_validate(link) for link in links],
        total=len(links),
    )


@router.delete("/{integration_id}/links/{link_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(WRITE_RATE_LIMIT)
async def delete_product_link(
    request: Request,
    integration_id: UUID,
    link_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Remove a product link. A sync leaves the store item unlinked from then on (BUG-575)."""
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

    stmt = select(ProductIntegrationLink).where(
        ProductIntegrationLink.id == link_id,
        ProductIntegrationLink.integration_id == integration_id,
    )
    result = await db.execute(stmt)
    link = result.scalars().first()

    if not link:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product link not found",
        )

    await unlink(db, link)
    await db.commit()

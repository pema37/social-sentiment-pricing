# backend/api/v1/routes/product_sync.py
"""
Product Sync API - Endpoints for bi-directional product synchronization.

Note: API returns snake_case, frontend API client transforms to camelCase.

Endpoints:
- POST /products/{id}/sync - Push single product to store(s)
- POST /products/sync/bulk - Push multiple products to store(s)
- POST /products/{id}/link - Manually link product to store product
- GET /products/{id}/sync-status - Check sync status for a product
- DELETE /products/{id}/link/{integration_id} - Unlink a product from a store (?link_id= names the link)
- POST /product-sync/sync/bulk - Relink a store's products: a full sync of one store (integration_id) that links its items to the merchant's products by SKU
"""

from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from db.session import get_session
from models.integration import Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from models.user import User
from schemas.integration import IntegrationStatus as ConnectionStatus  # the one the API document has already
from services.integration.exceptions import ItemNotLinkedError
from services.integration.product_sync_service import STORE_NOT_CONNECTED, ProductSyncService
from services.integration.store_currency import store_currency
from services.integration.sync_service import (
    SYNC_ALREADY_RUNNING_MESSAGE,
    SYNC_NOT_QUEUED_MESSAGE,
    SyncAlreadyRunningError,
    SyncNotQueuedError,
    start_integration_sync,
)
from services.integration.unlinked_items import read_unlinked_items, store_item, unlink

router = APIRouter(prefix="/products", tags=["product-sync"])
import_router = APIRouter(prefix="/product-sync", tags=["product-sync-import"])


# ─────────────────────────────────────────────────────────────────────────────
# Request/Response Schemas (snake_case per backend conventions)
# API client transforms to camelCase for frontend
# ─────────────────────────────────────────────────────────────────────────────


class SyncProductRequest(BaseModel):
    """Request to sync a product to e-commerce store(s)."""

    integration_id: UUID | None = Field(
        None, description="Specific integration to sync to. If None, syncs to all active integrations."
    )


class LinkProductRequest(BaseModel):
    """Request to manually link a product to an existing e-commerce product."""

    integration_id: UUID = Field(..., description="Integration to link to")
    external_product_id: str = Field(..., description="Product ID in the e-commerce store")
    external_variant_id: str | None = Field(None, description="Variant ID (for Shopify)")


class BulkSyncRequest(BaseModel):
    """Request to sync multiple products."""

    product_ids: list[UUID] | None = Field(
        None,
        fail_fast=True,
        description="Specific product IDs to sync. If None, syncs all products without an enabled link to the store(s).",
    )
    integration_id: UUID | None = Field(
        None, description="Specific integration to sync to. If None, syncs to all active integrations."
    )


class BulkImportRequest(BaseModel):
    """Which store POST /product-sync/sync/bulk relinks the products of."""

    integration_id: UUID | None = Field(
        None,
        description=(
            "The store to sync: one of the caller's integrations, active or in error. "
            "Leave out when the caller has one active store; with several, it is required."
        ),
    )


# What a link is to its store. Only a full sync that did not see the product
# (LinkRepository.disable_missing, SyncService._handle_deletions) and the products/delete
# webhook disable a link, so a disabled link is one the store did not have at the last look.
SyncLinkStatus = Literal["active", "not_found"]


class SyncLinkResponse(BaseModel):
    """Response for a single sync link."""

    link_id: str
    integration_id: str
    platform: str
    store_url: str
    integration_status: ConnectionStatus = Field(
        ..., description="The store's connection. Prices are pushed only to an active store."
    )
    external_product_id: str
    external_variant_id: str | None = None
    sync_enabled: bool
    status: SyncLinkStatus = Field(
        ...,
        description=(
            '"active" (sync_enabled): the link links the product to the store. "not_found": the link '
            "was disabled because the store did not have the product (a full sync did not see it, or "
            "the store reported it deleted); no price goes through it."
        ),
    )
    last_synced_at: str | None = None
    external_price: float | None = None
    currency: str | None = Field(None, description="Of external_price, ISO 4217; null while the store has not said it")


class AvailableIntegrationResponse(BaseModel):
    """Response for an available integration."""

    integration_id: str
    platform: str
    store_url: str


class UnlinkedItemResponse(BaseModel):
    """A store item the merchant unlinked from the product; POST /integrations/{id}/links links it again."""

    integration_id: str
    platform: str
    store_url: str
    external_product_id: str
    external_variant_id: str | None = None


class ProductSyncStatusResponse(BaseModel):
    """Response showing sync status for a product."""

    product_id: str
    product_name: str
    has_links: bool = Field(..., description="Whether the product has any link, active or not_found.")
    has_active_links: bool = Field(..., description='Whether at least one link is "active".')
    links: list[SyncLinkResponse]
    available_integrations: list[AvailableIntegrationResponse] = Field(
        ...,
        description=(
            "The active stores without an active link for the product, which POST /products/{id}/sync "
            "can push it to. A store whose links to it are all not_found is one: a push there relinks "
            "the product the store still has, or pushes it again when the store says it is gone."
        ),
    )
    unlinked_items: list[UnlinkedItemResponse] = Field(
        default_factory=list,
        description=(
            "The items of active stores the merchant unlinked from this product and nothing is linked to "
            "since. A sync leaves them alone."
        ),
    )


class SyncResultItemResponse(BaseModel):
    """Response for a single sync result."""

    integration_id: str
    platform: str
    store_url: str
    success: bool
    external_product_id: str | None = None
    link_id: str | None = None
    error: str | None = None
    error_code: str | None = None


# ─────────────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────────────


@router.post("/{product_id}/sync", response_model=dict)
async def sync_product_to_store(
    product_id: UUID,
    request: SyncProductRequest | None = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Push a product to e-commerce store(s).

    Creates the product in WooCommerce/Shopify and establishes
    the ProductIntegrationLink for future price syncing.
    """
    # Get the product
    stmt = select(Product).where(Product.id == product_id, Product.user_id == current_user.id)
    result = await db.execute(stmt)
    product = result.scalars().first()

    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    sync_service = ProductSyncService(db)

    # If specific integration requested
    if request and request.integration_id:
        stmt = select(Integration).where(
            Integration.id == request.integration_id,
            Integration.user_id == current_user.id,
            Integration.status == IntegrationStatus.ACTIVE,
        )
        result = await db.execute(stmt)
        integration = result.scalars().first()

        if not integration:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found or not active")

        sync_result = await sync_service.push_product_to_store(product, integration)
        return {
            "product_id": str(product_id),
            "product_name": product.name,
            "results": [
                {
                    "integration_id": str(integration.id),
                    "platform": integration.platform.value,
                    "store_url": integration.store_url,
                    **sync_result,
                }
            ],
        }

    # Sync to all active integrations
    sync_result = await sync_service.sync_product_on_create(product=product, user_id=current_user.id, auto_push=True)

    return {"product_id": str(product_id), "product_name": product.name, **sync_result}


@router.post("/{product_id}/link", response_model=dict)
async def link_product_to_store(
    product_id: UUID,
    request: LinkProductRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Manually link an SSP product to an existing e-commerce product.

    Use this when:
    - The product already exists in both systems
    - Auto-sync failed and you want to manually specify the mapping
    - You imported products separately and need to connect them

    The store is asked for the item first: 404 when it has none with this ID, 503 when it gives
    no answer, 400 when it is not connected. No link is made or changed then.
    """
    # Verify product ownership
    stmt = select(Product).where(Product.id == product_id, Product.user_id == current_user.id)
    result = await db.execute(stmt)
    product = result.scalars().first()

    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    # Verify integration ownership
    stmt = select(Integration).where(Integration.id == request.integration_id, Integration.user_id == current_user.id)
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    sync_service = ProductSyncService(db)
    try:
        link_result = await sync_service.link_existing_product(
            product_id=product_id,
            integration_id=request.integration_id,
            external_product_id=request.external_product_id,
            external_variant_id=request.external_variant_id,
        )
    except ItemNotLinkedError as refused:
        raise HTTPException(status_code=refused.status_code, detail=refused.detail) from None

    if not link_result["success"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=link_result.get("error", "Failed to create link")
        )

    return {
        "product_id": str(product_id),
        "product_name": product.name,
        "integration_id": str(request.integration_id),
        "platform": integration.platform.value,
        **link_result,
    }


@router.get("/{product_id}/sync-status", response_model=ProductSyncStatusResponse)
async def get_product_sync_status(
    product_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Get the sync status for a product.

    Shows:
    - Which stores the product is linked to: every link, with its status ("active", or
      "not_found" for a link disabled because the store did not have the product) and its store's
      (integration_status: the links of a paused or disconnected store stay)
    - Which integrations are available for syncing: the active stores without an active
      link, a store whose links are all not_found included (a push relinks or recreates)
    - Which store items the merchant unlinked from it (BUG-575)
    - Last sync timestamps
    """
    # Get the product
    stmt = select(Product).where(Product.id == product_id, Product.user_id == current_user.id)
    result = await db.execute(stmt)
    product = result.scalars().first()

    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    # Get existing links
    stmt = (
        select(ProductIntegrationLink, Integration)
        .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
        .where(ProductIntegrationLink.product_id == product_id)
        .order_by(ProductIntegrationLink.created_at, ProductIntegrationLink.id)  # the card's rows keep their places
    )
    result = await db.execute(stmt)
    links_with_integrations = result.all()

    links = []
    # Stores with an enabled link: the product is linked there, nothing to push. A disabled
    # link does not count (BUG-473): it used to keep its store out of the available ones.
    linked_integration_ids = set()
    for link, integration in links_with_integrations:
        if link.sync_enabled:
            linked_integration_ids.add(integration.id)
        links.append(
            SyncLinkResponse(
                link_id=str(link.id),
                integration_id=str(integration.id),
                platform=integration.platform.value,
                store_url=integration.store_url,
                integration_status=ConnectionStatus(integration.status),
                external_product_id=link.external_product_id,
                external_variant_id=link.external_variant_id,
                sync_enabled=link.sync_enabled,
                status="active" if link.sync_enabled else "not_found",
                # When the store was last read for this link. ProductIntegrationLink has no
                # last_synced_at: reading it raised AttributeError, a 500 for every linked product.
                last_synced_at=link.last_price_pull_at.isoformat() if link.last_price_pull_at else None,
                external_price=float(link.external_price) if link.external_price else None,
                currency=store_currency(integration.settings),
            )
        )

    # Get available integrations: the active ones without an enabled link for the product.
    # One whose links are all disabled is offered too: push_product_to_store asks the store
    # first, relinks what it still has, and creates the product only when it says it is gone.
    stmt = select(Integration).where(
        Integration.user_id == current_user.id, Integration.status == IntegrationStatus.ACTIVE
    )
    result = await db.execute(stmt)
    all_integrations = result.scalars().all()

    available_integrations = []
    for integration in all_integrations:
        if integration.id not in linked_integration_ids:
            available_integrations.append(
                AvailableIntegrationResponse(
                    integration_id=str(integration.id),
                    platform=integration.platform.value,
                    store_url=integration.store_url,
                )
            )

    return ProductSyncStatusResponse(
        product_id=str(product_id),
        product_name=product.name,
        has_links=len(links) > 0,
        has_active_links=bool(linked_integration_ids),
        links=links,
        available_integrations=available_integrations,
        unlinked_items=await _unlinked_items_of(db, product_id, all_integrations),
    )


async def _unlinked_items_of(
    db: AsyncSession, product_id: UUID, integrations: Sequence[Integration]
) -> list[UnlinkedItemResponse]:
    """The items of these stores the merchant unlinked from the product and nothing is linked to since."""
    found = [
        (integration, item)
        for integration in integrations
        for item in read_unlinked_items(integration.settings)
        if item.product_id == str(product_id)
    ]
    if not found:
        return []
    stmt = select(ProductIntegrationLink).where(
        ProductIntegrationLink.integration_id.in_({integration.id for integration, _ in found}),
        ProductIntegrationLink.external_product_id.in_({item.external_product_id for _, item in found}),
    )
    linked = {
        (link.integration_id, *store_item(link.external_product_id, link.external_variant_id))
        for link in (await db.execute(stmt)).scalars()
    }
    return [
        UnlinkedItemResponse(
            integration_id=str(integration.id),
            platform=integration.platform.value,
            store_url=integration.store_url,
            external_product_id=item.external_product_id,
            external_variant_id=item.external_variant_id,
        )
        for integration, item in found
        if (integration.id, item.external_product_id, item.external_variant_id) not in linked
    ]


# What bulk_push_products refuses before pushing anything, as the caller's HTTP error.
# Another user's integration gets the same 404 as an id that does not exist.
_BULK_SYNC_REFUSALS = {
    "INTEGRATION_NOT_FOUND": (status.HTTP_404_NOT_FOUND, "Integration not found"),
    "INTEGRATION_NOT_ACTIVE": (status.HTTP_400_BAD_REQUEST, STORE_NOT_CONNECTED),
}


@router.post("/sync/bulk", response_model=dict)
async def bulk_sync_products(
    request: BulkSyncRequest | None = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Push multiple products to e-commerce store(s).

    To the store integration_id names (404 unless it is one of the caller's integrations,
    400 unless it is active), or to every active one. If product_ids is not specified,
    syncs all products a target store has no enabled link for. A product whose link was
    disabled is relinked when the store still has it, and pushed again only when the
    store says it does not. Useful for initial setup or recovering from sync issues.
    """
    sync_service = ProductSyncService(db)

    result = await sync_service.bulk_push_products(
        user_id=current_user.id,
        product_ids=request.product_ids if request else None,
        integration_id=request.integration_id if request else None,
    )

    refusal = _BULK_SYNC_REFUSALS.get(result.get("error_code"))
    if refusal:
        raise HTTPException(status_code=refusal[0], detail=refusal[1])

    return result


@router.delete("/{product_id}/link/{integration_id}", response_model=dict)
async def unlink_product_from_store(
    product_id: UUID,
    integration_id: UUID,
    link_id: UUID | None = Query(
        None,
        description=(
            "The link to delete, one of the product's links to this store (it has one per variant). "
            "Without it, the product's only link to this store is deleted: 409 when it has several."
        ),
    ),
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Remove the link between an SSP product and an e-commerce product.

    This does NOT delete the product from either system - it just
    removes the sync relationship. Price changes will no longer be pushed.

    A sync leaves the store item unlinked from then on (BUG-575). GET /products/{id}/sync-status
    lists it, and it can be linked again.

    link_id names the one link to delete: 404 unless it is this product's link to this
    store. The Store Sync card sends the link of the row clicked (BUG-473): a store can
    have an active link to the product next to a not-found one. Without link_id, a product
    with several links to the store gets a 409 and nothing is deleted: the route used to
    delete whichever of them the database returned first, which could be the active one.
    """
    # Verify product ownership
    stmt = select(Product).where(Product.id == product_id, Product.user_id == current_user.id)
    result = await db.execute(stmt)
    product = result.scalars().first()

    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    # Find and delete the link: the one link_id names, or the product's only link to the store
    stmt = select(ProductIntegrationLink).where(
        ProductIntegrationLink.product_id == product_id, ProductIntegrationLink.integration_id == integration_id
    )
    if link_id is not None:
        stmt = stmt.where(ProductIntegrationLink.id == link_id)
    result = await db.execute(stmt.limit(2))
    links = result.scalars().all()

    if not links:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Link not found")
    if len(links) > 1:  # only without link_id: the primary key names one link
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The product has several links to this store: name one with link_id",
        )

    [link] = links
    deleted_link_id = str(link.id)
    await unlink(db, link)
    await db.commit()

    return {
        "success": True,
        "message": "Product unlinked from store",
        "product_id": str(product_id),
        "integration_id": str(integration_id),
        "link_id": deleted_link_id,
    }


# ─────────────────────────────────────────────────────────────────────────────
# import_router — /product-sync prefix
# ─────────────────────────────────────────────────────────────────────────────


# What bulk_import_from_store answers when it cannot tell which store to sync.
SEVERAL_STORES_MESSAGE = "Several stores are connected: choose the store to sync (integration_id)."
# ...and when it has started the store's relink (the sync links by SKU only: see the route).
RELINK_QUEUED_MESSAGE = (
    "Sync queued. The store's items will be linked to your products with the same SKU in the background."
)


@import_router.post("/sync/bulk", response_model=dict)
async def bulk_import_from_store(
    request: BulkImportRequest | None = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Relink a store's products: a full sync of one store, started as the merchant's relink.

    Starts a full sync of one store in the sync worker with adopt_by_sku (start_integration_sync).
    The sync imports the store's products, re-enables the links of the items it sees again, and
    links each item of the store to the merchant's existing product with the same SKU, products
    the merchant unlinked included. Of the products the BULK_PRODUCTS_UNLINKED diagnostic counts
    (no link at all; the diagnostic panel's "Fix Now" calls this route), it links those whose
    SKU an item of the store has, except a further variant's: all variants of an item go to one
    product. A Shopify item without a SKU is linked to the product an earlier sync made for it
    (BUG-573), whose SKU is "SHOPIFY-<variant id>" or, from an older sync, "SHOPIFY-<product id>".
    An item whose further variant has the SKU of the product the merchant unlinked it from goes back to that
    product (BUG-678).
    An item without a SKU goes back to the product the merchant unlinked it from (BUG-575), except in a
    Shopify store of more than 100 products when that one has a SKU of its own (_create_or_link). It never
    links through a SKU made from a WooCommerce store's id (post ids repeat between sites), nor a
    product actively linked to another store (ProductSyncHandler._refuse_adoption); the sync's log
    counts the items it skipped, by reason.
    A routine sync (POST /integrations/{id}/sync) never links by SKU (round 2b): this route's
    sync was a routine one until 2026-12-14, and linked none of those products while it
    answered that they would be linked.

    The store: the one integration_id names (404 "Integration not found" unless it is one of
    the caller's, 400 "Integration is not active" unless it is active or in error), or else
    the caller's only active store (404 when there is none, 400 when there are several: the
    caller names one). A body-less POST works as before for a caller with one store.

    The sync starts as POST /integrations/{id}/sync starts one (start_integration_sync, BUG-489):
    400 "Sync already in progress" while a sync of that store runs, otherwise "syncing", an
    IntegrationSyncLog (its id is the answer's sync_log_id) and the task on the "sync" queue.
    503 when the queue does not take the task: nothing runs, and the store is not left
    "syncing". It used to send the task for the first active store the database returned,
    with no log and no check.
    """
    integration_id = request.integration_id if request else None

    if integration_id is not None:
        stmt = select(Integration).where(Integration.id == integration_id, Integration.user_id == current_user.id)
        integration = (await db.execute(stmt)).scalars().first()
        if not integration:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
        if integration.status not in (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Integration is not active")
    else:
        stmt = (
            select(Integration)
            .where(Integration.user_id == current_user.id, Integration.status == IntegrationStatus.ACTIVE)
            .limit(2)
        )
        active = (await db.execute(stmt)).scalars().all()
        if not active:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No active integration found. Connect a store first.",
            )
        if len(active) > 1:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=SEVERAL_STORES_MESSAGE)
        [integration] = active

    try:
        sync_log_id = await start_integration_sync(db, integration, current_user.id, adopt_by_sku=True)
    # from None: Sentry's FastAPI integration captures a 5xx HTTPException with its cause chain,
    # and nothing of the broker's error (its text can carry the broker URL) belongs there; the
    # helper has logged its type (R8-G, 2026-12-16).
    except SyncAlreadyRunningError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=SYNC_ALREADY_RUNNING_MESSAGE) from None
    except SyncNotQueuedError:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=SYNC_NOT_QUEUED_MESSAGE) from None

    return {
        "queued": True,
        "integration_id": str(integration.id),
        "platform": integration.platform.value,
        "sync_log_id": sync_log_id,
        "message": RELINK_QUEUED_MESSAGE,
    }

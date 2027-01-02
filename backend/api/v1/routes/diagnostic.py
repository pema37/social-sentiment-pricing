# backend/api/v1/routes/diagnostic.py
"""
Diagnostic Endpoint - For debugging multi-platform integration issues.

Endpoints:
  - GET /api/v1/diagnostic/integration-health
  - GET /api/v1/diagnostic/product/{product_id}/push-status
"""

import logging
from collections.abc import Collection, Iterable
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.encryption import decrypt_token
from db.session import get_session
from models.integration import Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from models.user import User
from services.integration.exceptions import CredentialsInvalidError
from services.integration.shopify_service import ShopifyService
from services.integration.store_currency import StoreOfOwner, currency_of_product, store_currency
from services.integration.stored_credentials import credential_reader, record_reconnect_required
from services.integration.token_manager import get_access_token
from services.integration.unlinked_items import items_left_out, store_item
from services.integration.woocommerce_service import WooCommerceService
from services.pricing.ecommerce_push_service import (
    VARIANT_PRICE_UNKNOWN,
    VARIANT_PRICES_DIFFER,
    one_price_refusal,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/diagnostic", tags=["diagnostic"])

# What the diagnostic advises for products with no link to any store (BUG-502, 2026-12-16).
# Only the relink links them: "Fix Now" in the Integration Diagnostic panel (POST
# /product-sync/sync/bulk, a sync with adopt_by_sku). A routine sync ("Sync Now") never links an
# existing product by SKU (ProductSyncHandler._refuse_adoption). Since BUG-573 the relink also links a
# Shopify item without a SKU to the product an earlier sync made for it, whose SKU is
# "SHOPIFY-<variant id>" or, from an older sync, "SHOPIFY-<product id>".
# A product can stay unlinked although the store has it (its item has no SKU, a further variant's
# SKU: a sibling's link comes first, a store not relinked yet), so the advice never concludes that
# it is missing. The panel shows "Fix Now" on BULK_PRODUCTS_UNLINKED, or else on the first
# PRODUCT_NOT_LINKED issue. No page creates a product in a store (the card on the product's page
# leaves that out): a product the store does not have is added to the store with its SKU, then
# relinked.
_WHAT_FIX_NOW_DOES = (
    "it links the items of your store to your products with the same SKU, and a Shopify item without a SKU "
    "to the product an earlier sync made for it"
)
UNLINKED_STORE_ACTIVE_SUGGESTION = (
    "This product has no link to your store. If it is in your store, use Fix Now in this Integration "
    f"Diagnostic: {_WHAT_FIX_NOW_DOES}. If the product is not in your store yet, add it to your store with "
    "this SKU first, then use Fix Now."
)
UNLINKED_STORE_NOT_CONNECTED_SUGGESTION = (
    "Your store is not connected, or its connection has to be renewed: reconnect it first on the "
    f"Integrations page. Then use Fix Now in this Integration Diagnostic: {_WHAT_FIX_NOW_DOES}."
)
BULK_UNLINKED_SUGGESTION = (
    f"Many products have no link to your store. Use Fix Now below: {_WHAT_FIX_NOW_DOES}. Products you "
    "unlinked are linked again too. With several stores, use Fix Now for each of them. If products stay "
    "unlinked when the sync has finished, look for them in your stores before you add anything: a product "
    "can also stay unlinked when its item has no SKU, or when its SKU is on another variant of an item that "
    "is already linked. Only a product that is in none of your stores has to be added: add it to your store "
    "with the same SKU, then use Fix Now again."
)
BULK_UNLINKED_STORE_NOT_CONNECTED_SUGGESTION = (
    "Many products have no link to your store, and a store is not connected or its connection has to be "
    f"renewed. Reconnect it first on the Integrations page, then use Fix Now below: {_WHAT_FIX_NOW_DOES}."
)
STORE_IN_ERROR_SUGGESTION = (
    "The connection to a store this product is linked to has a problem, so a new price goes to none of its "
    "stores. Reconnect the store on the Integrations page, or disconnect it if you no longer use it."
)
NO_TOKEN_NOW_SUGGESTION = (
    "The access to a store this product is linked to cannot be renewed just now, so a new price goes to none "
    "of its stores. Try again in a few minutes."
)
PRICES_DIFFER_SUGGESTION = (
    "The stores or variants this product is linked to have different prices, so a new price goes to none of "
    "them: it would overwrite the others. Change these prices in your store."
)
PRICE_UNKNOWN_SUGGESTION = (
    "The price of one of the store items this product is linked to is not known yet, so a new price goes to none "
    "of them. Sync the store on the Integrations page. If the item has no price in the store, set one there first."
)

# What keeps a price from every store of a product (_what_stops_a_push), and the advice for each.
_STORE_IN_ERROR = "STORE_IN_ERROR"
_NO_TOKEN_NOW = "NO_TOKEN_NOW"
_SUGGESTIONS = {
    _STORE_IN_ERROR: STORE_IN_ERROR_SUGGESTION,
    _NO_TOKEN_NOW: NO_TOKEN_NOW_SUGGESTION,
    VARIANT_PRICES_DIFFER: PRICES_DIFFER_SUGGESTION,
    VARIANT_PRICE_UNKNOWN: PRICE_UNKNOWN_SUGGESTION,
}


@router.get("/integration-health")
async def check_integration_health(
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Returns complete integration health status for current user.

    Use this to identify:
    - Which integrations are active/inactive
    - Which products are linked to which platforms
    - Missing or disabled links

    Returns:
        - summary: Quick stats
        - integrations: All integrations with status
        - products: Product-to-platform mapping
        - issues: Identified problems
    """

    # 1. Get all user's integrations
    int_stmt = select(Integration).where(Integration.user_id == current_user.id)
    int_result = await db.execute(int_stmt)
    integrations = list(int_result.scalars().all())
    # Before anything is reported: the report below says "reconnect" for a store in ERROR.
    await db.commit()  # the connection goes back to the pool while a token is renewed (BUG-726)
    without_token: set[UUID] = set()
    for integration in integrations:
        if integration.status == IntegrationStatus.ACTIVE and not await _check_saved_credentials(db, integration):
            without_token.add(integration.id)

    integration_summary = []
    integration_map = {i.id: i for i in integrations}

    # Live price fetch helpers (manual diagnostic endpoint, safe to call per link)
    shopify_service = ShopifyService()
    woo_service = WooCommerceService()
    product_price_cache: dict[tuple[str, str], Any] = {}
    for integration in integrations:
        integration_summary.append(
            {
                "id": str(integration.id),
                "platform": integration.platform.value
                if hasattr(integration.platform, "value")
                else str(integration.platform),
                "store_url": integration.store_url,
                "status": integration.status.value if hasattr(integration.status, "value") else str(integration.status),
                "is_active": integration.status == IntegrationStatus.ACTIVE,
                "created_at": integration.created_at.isoformat() if integration.created_at else None,
                "last_sync_at": integration.last_sync_at.isoformat()
                if hasattr(integration, "last_sync_at") and integration.last_sync_at
                else None,
            }
        )

    # 2. Get all user's products
    prod_stmt = select(Product).where(Product.user_id == current_user.id)
    prod_result = await db.execute(prod_stmt)
    products = list(prod_result.scalars().all())

    # 3. Get all product integration links for user's integrations
    if integrations:
        link_stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id.in_([i.id for i in integrations])
        )
        link_result = await db.execute(link_stmt)
        links = list(link_result.scalars().all())
    else:
        links = []
    await db.commit()  # the connection goes back to the pool while the stores are asked (BUG-726)

    # Build product-to-platform mapping
    product_platform_map = {}
    stopped_by: dict[str, str] = {}
    for product in products:
        product_links = [link for link in links if link.product_id == product.id]
        obstacle = _what_stops_a_push(product_links, integrations, without_token)

        platforms_linked = []
        for link in product_links:
            integration = integration_map.get(link.integration_id)
            if integration:
                platform_name = (
                    integration.platform.value if hasattr(integration.platform, "value") else str(integration.platform)
                )
                int_status = (
                    integration.status.value if hasattr(integration.status, "value") else str(integration.status)
                )

                live_external_price = await _get_live_external_price_for_link(
                    link=link,
                    integration=integration,
                    shopify_service=shopify_service,
                    woo_service=woo_service,
                    product_price_cache=product_price_cache,
                    db=db,
                )

                platforms_linked.append(
                    {
                        "platform": platform_name,
                        "integration_id": str(integration.id),
                        "integration_status": int_status,
                        "sync_enabled": link.sync_enabled,
                        "external_product_id": link.external_product_id,
                        "external_price": live_external_price
                        if live_external_price is not None
                        else (float(link.external_price) if link.external_price is not None else None),
                        "currency": store_currency(integration.settings),
                        "last_price_push_at": link.last_price_push_at.isoformat() if link.last_price_push_at else None,
                        "would_push": link.sync_enabled
                        and integration.status == IntegrationStatus.ACTIVE
                        and obstacle is None,
                    }
                )

        product_platform_map[str(product.id)] = {
            "product_name": product.name,
            "sku": getattr(product, "sku", None),
            "current_price": float(product.current_price) if product.current_price else None,
            "currency": _currency_of_product(integrations, product_links),
            "platforms_linked": platforms_linked,
            "total_platforms": len(platforms_linked),
            "active_push_targets": sum(1 for p in platforms_linked if p["would_push"]),
        }
        if obstacle:
            stopped_by[str(product.id)] = obstacle

    # 4. Identify issues
    issues = []
    unlinked_products: list[str] = []

    # Check for disconnected integrations
    for integration in integrations:
        if integration.status != IntegrationStatus.ACTIVE:
            platform_name = (
                integration.platform.value if hasattr(integration.platform, "value") else str(integration.platform)
            )
            int_status = integration.status.value if hasattr(integration.status, "value") else str(integration.status)
            issues.append(
                {
                    "type": "INTEGRATION_INACTIVE",
                    "severity": "HIGH",
                    "message": f"{platform_name} integration is {int_status}",
                    "integration_id": str(integration.id),
                    "suggestion": "Reconnect your store in the Integrations page",
                }
            )

    # Check for products with no active push targets
    for product_id, data in product_platform_map.items():
        if data["active_push_targets"] == 0 and data["total_platforms"] > 0:
            issues.append(
                {
                    "type": "NO_ACTIVE_PUSH_TARGET",
                    "severity": "HIGH",
                    "message": f"Product '{data['product_name']}' is linked but has no active push targets",
                    "product_id": product_id,
                    "suggestion": _SUGGESTIONS[stopped_by[product_id]]
                    if product_id in stopped_by
                    else "Check sync_enabled and integration status",
                }
            )
        elif data["total_platforms"] == 0:
            unlinked_products.append(product_id)
            # Build actionable context: check if there are any active integrations
            has_active = any(i.status == IntegrationStatus.ACTIVE for i in integrations)
            has_disconnected = any(i.status != IntegrationStatus.ACTIVE for i in integrations)
            if not integrations:
                suggestion = "No store connected yet. Go to Integrations > Connect Store to link your Shopify or WooCommerce store, then sync products."
            elif has_disconnected and not has_active:
                suggestion = UNLINKED_STORE_NOT_CONNECTED_SUGGESTION
            elif has_active:
                suggestion = UNLINKED_STORE_ACTIVE_SUGGESTION
            else:
                suggestion = "Sync products from your store in Integrations."
            issues.append(
                {
                    "type": "PRODUCT_NOT_LINKED",
                    "severity": "MEDIUM",
                    "message": f"Product '{data['product_name']}' is not linked to any platform",
                    "product_id": product_id,
                    "suggestion": suggestion,
                    "unlinked_count": None,  # populated below
                }
            )
        elif data["active_push_targets"] < data["total_platforms"]:
            issues.append(
                {
                    "type": "PARTIAL_PUSH_COVERAGE",
                    "severity": "MEDIUM",
                    "message": f"Product '{data['product_name']}' won't push to all linked platforms",
                    "product_id": product_id,
                    "platforms_linked": data["total_platforms"],
                    "active_targets": data["active_push_targets"],
                    "suggestion": "Check sync_enabled and integration status for all platforms",
                }
            )

    # Check for price mismatches
    for product_id, data in product_platform_map.items():
        for platform in data["platforms_linked"]:
            if platform["external_price"] is not None and data["current_price"] is not None:
                diff = abs(platform["external_price"] - data["current_price"])
                if diff > 0.01:
                    issues.append(
                        {
                            "type": "PRICE_MISMATCH",
                            "severity": "LOW",
                            "message": f"Product '{data['product_name']}' has price mismatch on {platform['platform']}",
                            "product_id": product_id,
                            "local_price": data["current_price"],
                            "external_price": platform["external_price"],
                            "difference": round(diff, 2),
                        }
                    )

    # Populate aggregate unlinked count on each PRODUCT_NOT_LINKED issue
    unlinked_total = len(unlinked_products)
    for issue in issues:
        if issue["type"] == "PRODUCT_NOT_LINKED":
            issue["unlinked_count"] = unlinked_total

    # Bulk unlinked products: if many products are unlinked, flag as HIGH severity
    # with actionable guidance (likely a systemic issue like encryption key mismatch).
    # Still from 10 products (BUG-502): below that, the panel offers the same relink on the first
    # PRODUCT_NOT_LINKED issue, so no second issue counts the same products.
    if len(unlinked_products) >= 10:
        has_inactive = any(i.status != IntegrationStatus.ACTIVE for i in integrations)
        suggestion = BULK_UNLINKED_STORE_NOT_CONNECTED_SUGGESTION if has_inactive else BULK_UNLINKED_SUGGESTION
        issues.insert(
            0,
            {
                "type": "BULK_PRODUCTS_UNLINKED",
                "severity": "HIGH",
                "message": f"{len(unlinked_products)} products are not linked to any platform",
                "unlinked_count": len(unlinked_products),
                "suggestion": suggestion,
            },
        )

    return {
        "user_id": str(current_user.id),
        "summary": {
            "total_integrations": len(integrations),
            "active_integrations": sum(1 for i in integrations if i.status == IntegrationStatus.ACTIVE),
            "total_products": len(products),
            "total_links": len(links),
            "unlinked_products": len(unlinked_products),
            "issues_found": len(issues),
        },
        "integrations": integration_summary,
        "products": product_platform_map,
        "issues": issues,
        # Not an issue: the merchant wanted it so. The page offers to import them again (BUG-657).
        "left_out": _left_out(integrations, links),
    }


def _left_out(integrations: Iterable[Integration], links: Iterable[ProductIntegrationLink]) -> list[dict[str, Any]]:
    """The active stores with items that syncs leave out, because the merchant unlinked them or deleted their product."""
    linked: dict[UUID, list] = {}
    for link in links:
        linked.setdefault(link.integration_id, []).append(
            store_item(link.external_product_id, link.external_variant_id)
        )
    left_out = []
    for integration in integrations:
        count = items_left_out(integration.settings, linked.get(integration.id, []))
        if count and integration.status == IntegrationStatus.ACTIVE:
            left_out.append({"integration_id": str(integration.id), "store_url": integration.store_url, "count": count})
    return left_out


@router.get("/product/{product_id}/push-status")
async def check_product_push_status(
    product_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Check exactly what would happen if we pushed a price for this product.

    Follows the rule of EcommercePushService.push_price() to show:
    - Which platforms it WOULD push to
    - Which platforms are SKIPPED and why

    A price goes to every linked store or to none: _what_stops_a_push says when to none.
    """

    # Get the product
    product = await db.get(Product, product_id)
    if not product or product.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Product not found")

    # ALL links, including those of inactive stores and those whose sync is off
    all_links_stmt = select(ProductIntegrationLink).where(ProductIntegrationLink.product_id == product_id)
    all_links_result = await db.execute(all_links_stmt)
    all_links = list(all_links_result.scalars().all())

    # Get integrations for these links
    if all_links:
        int_stmt = select(Integration).where(Integration.id.in_([link.integration_id for link in all_links]))
        int_result = await db.execute(int_stmt)
        integrations = {str(i.id): i for i in int_result.scalars().all()}
    else:
        integrations = {}

    obstacle = _what_stops_a_push(all_links, integrations.values())
    synced = {link.integration_id for link in all_links if link.sync_enabled}
    active = [
        store for store in integrations.values() if store.id in synced and store.status == IntegrationStatus.ACTIVE
    ]
    without_token: set[UUID] = set()
    if obstacle != _STORE_IN_ERROR:
        # As push_price(): the access token of every store is asked for before one is called. A store
        # whose saved credentials cannot be used is in ERROR after this.
        await db.commit()  # the connection goes back to the pool while a token is renewed (BUG-726)
        without_token = {store.id for store in active if not await _check_saved_credentials(db, store)}
        obstacle = _what_stops_a_push(all_links, integrations.values(), without_token)

    # The links of active stores: push_price() sends the price to these, unless one of the stores
    # above stands in the way.
    still_active = {store.id for store in active if store.status == IntegrationStatus.ACTIVE}
    active_links = [link for link in all_links if link.sync_enabled and link.integration_id in still_active]

    # Build detailed status for each link
    link_details = []
    for link in all_links:
        integration = integrations.get(str(link.integration_id))

        will_push = (
            link.sync_enabled and integration and integration.status == IntegrationStatus.ACTIVE and obstacle is None
        )

        # Determine skip reason
        skip_reason = None
        if not integration:
            skip_reason = "Integration not found in database"
        elif integration.status != IntegrationStatus.ACTIVE:
            status_val = integration.status.value if hasattr(integration.status, "value") else str(integration.status)
            skip_reason = f"Integration status is {status_val}"
        elif not link.sync_enabled:
            skip_reason = "sync_enabled is False for this product-integration link"
        elif obstacle == _STORE_IN_ERROR:
            skip_reason = (
                "The connection of another linked store is in error, and a price goes to every store or to none"
            )
        elif obstacle == _NO_TOKEN_NOW:
            whose = "this store" if link.integration_id in without_token else "another linked store"
            skip_reason = (
                f"The access token of {whose} cannot be renewed just now, and a price goes to every store or to none"
            )
        elif obstacle == VARIANT_PRICES_DIFFER:
            skip_reason = "The linked stores or variants have different prices, and one price would overwrite them"
        elif obstacle == VARIANT_PRICE_UNKNOWN:
            whose = "this link" if link.external_price is None else "another link"
            skip_reason = f"The store price of {whose} is not known yet, and a price goes to every store or to none"

        platform_name = "unknown"
        int_status = "unknown"
        if integration:
            platform_name = (
                integration.platform.value if hasattr(integration.platform, "value") else str(integration.platform)
            )
            int_status = integration.status.value if hasattr(integration.status, "value") else str(integration.status)

        link_details.append(
            {
                "platform": platform_name,
                "integration_id": str(link.integration_id),
                "integration_status": int_status,
                "sync_enabled": link.sync_enabled,
                "external_product_id": link.external_product_id,
                "external_variant_id": link.external_variant_id,
                "current_external_price": float(link.external_price) if link.external_price else None,
                "will_push": will_push,
                "skip_reason": skip_reason,
                "last_push_at": link.last_price_push_at.isoformat() if link.last_price_push_at else None,
            }
        )

    push_targets = [d for d in link_details if d["will_push"]]
    skipped_targets = [d for d in link_details if not d["will_push"]]

    return {
        "product_id": str(product_id),
        "product_name": product.name,
        "current_price": float(product.current_price) if product.current_price else None,
        "total_links": len(all_links),
        "active_links_count": len(active_links),
        "would_succeed": len(active_links) > 0 and obstacle is None,
        "push_targets": push_targets,
        "skipped_targets": skipped_targets,
        "all_link_details": link_details,
        "diagnosis": _diagnose_push_status(push_targets, skipped_targets, link_details),
    }


def _diagnose_push_status(push_targets, skipped_targets, all_links):
    """Generate a human-readable diagnosis."""
    if not all_links:
        return {
            "status": "NO_LINKS",
            "message": "This product is not linked to any e-commerce platform.",
            "action": f"Use Fix Now in the Integration Diagnostic on the Integrations page: {_WHAT_FIX_NOW_DOES}.",
        }

    if not push_targets:
        reasons = list(set(t["skip_reason"] for t in skipped_targets if t["skip_reason"]))
        return {
            "status": "ALL_SKIPPED",
            "message": f"Product is linked to {len(all_links)} platform(s), but all are skipped.",
            "skip_reasons": reasons,
            "action": "Check integration status and sync_enabled settings.",
        }

    if skipped_targets:
        return {
            "status": "PARTIAL",
            "message": f"Will push to {len(push_targets)} platform(s), skipping {len(skipped_targets)}.",
            "pushing_to": [t["platform"] for t in push_targets],
            "skipping": [{"platform": t["platform"], "reason": t["skip_reason"]} for t in skipped_targets],
            "action": "If you want all platforms, fix the skipped ones.",
        }

    return {
        "status": "OK",
        "message": f"Will push to all {len(push_targets)} linked platform(s).",
        "platforms": [t["platform"] for t in push_targets],
        "action": None,
    }


def _what_stops_a_push(
    links: Iterable[ProductIntegrationLink], integrations: Iterable[Integration], without_token: Collection[UUID] = ()
) -> str | None:
    """
    What keeps a new price from every store of a product with these links, although one is active;
    None when nothing does. push_price() sends a price to every linked store or to none: to none
    while the connection of one is in error (BUG-824), when the access token of one cannot be had now
    (the stores `without_token`; BUG-012), or when the prices in them differ (BUG-1137) or one is not
    known (BUG-674), in this order. A link whose sync is off does not count, as in a push.
    """
    status = {store.id: store.status for store in integrations}
    synced = [link for link in links if link.sync_enabled]
    if any(status.get(link.integration_id) == IntegrationStatus.ERROR for link in synced):
        return _STORE_IN_ERROR
    active = [link for link in synced if status.get(link.integration_id) == IntegrationStatus.ACTIVE]
    if any(link.integration_id in without_token for link in active):
        return _NO_TOKEN_NOW
    return one_price_refusal(link.external_price for link in active)


async def _check_saved_credentials(db: AsyncSession, integration: Integration) -> bool:
    """
    Whether the store's access token can be had now. A store whose saved credentials cannot be read
    is set to ERROR, as one to reconnect (BUG-012).
    """
    try:
        await get_access_token(db, integration, decrypt=credential_reader(integration, decrypt_token))
        return True
    except CredentialsInvalidError:
        logger.error("Diagnostic: the saved credentials of integration %s cannot be used", integration.id)
        await record_reconnect_required(db, integration)
        await db.commit()
    except Exception as exc:
        # A token that cannot be refreshed just now, for example: not a reason to reconnect.
        logger.warning("Diagnostic: no access token now for integration %s (%s)", integration.id, type(exc).__name__)
    return False


def _currency_of_product(stores: list[Integration], links: list[ProductIntegrationLink]) -> str | None:
    """The currency of a product's price, from its owner's stores and its links to them."""
    linked = {link.integration_id for link in links}
    return currency_of_product(
        [
            StoreOfOwner(store_currency(s.settings), s.status != IntegrationStatus.DISCONNECTED, s.id in linked)
            for s in stores
        ]
    )


async def _get_live_external_price_for_link(
    link: ProductIntegrationLink,
    integration: Integration,
    shopify_service: ShopifyService,
    woo_service: WooCommerceService,
    product_price_cache: dict[tuple[str, str], Any],
    db: AsyncSession,
) -> float | None:
    """Best-effort live price fetch for a link; returns None on any failure."""
    try:
        access_token = await get_access_token(db, integration, decrypt=decrypt_token)
    except Exception:
        return None

    platform = integration.platform.value if hasattr(integration.platform, "value") else str(integration.platform)
    platform = platform.lower()
    cache_key = (str(integration.id), link.external_product_id)

    external_product = product_price_cache.get(cache_key)
    if external_product is None:
        try:
            if platform == "shopify":
                external_product = await shopify_service.fetch_single_product(
                    store_url=integration.store_url,
                    access_token=access_token,
                    external_product_id=link.external_product_id,
                )
            elif platform == "woocommerce":
                external_product = await woo_service.fetch_single_product(
                    store_url=integration.store_url,
                    access_token=access_token,
                    external_product_id=link.external_product_id,
                )
            else:
                return None
        except Exception:
            return None
        product_price_cache[cache_key] = external_product

    if not external_product:
        return None

    variant_price = _resolve_variant_price(external_product, link.external_variant_id)
    if variant_price is not None:
        return float(variant_price)

    if getattr(external_product, "price", None) is not None:
        return float(external_product.price)

    return None


def _resolve_variant_price(external_product: Any, external_variant_id: str | None) -> float | None:
    if not external_variant_id:
        return None

    variants = getattr(external_product, "variants", None)
    if not variants:
        return None

    for variant in variants:
        if str(getattr(variant, "id", "")) == str(external_variant_id):
            return getattr(variant, "price", None)

    return None

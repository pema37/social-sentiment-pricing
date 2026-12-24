"""
The stored Shopify integrations of a shop, however its address was typed.

integrations.store_url holds a Shopify shop as it was entered: the shop host
(`my-store.myshopify.com`) for an install started from Shopify (shopify_install.py and the
OAuth callback), and what the merchant typed for a connection started in the app. POST
/oauth/init keeps that lower-cased: "my-store", "my-store.myshopify.com",
"https://my-store.myshopify.com". These name one shop: normalize_shop_domain gives the
same host for each.

FIXED 2026-12-16 (BUG-807): the install route, the OAuth callback without a state and POST
/oauth/init compared store_url with the text they had. A merchant who had connected as
"my-store" then opened the app from Shopify. The install route did not find that
integration and created one that nobody owns, and the callback exchanged a code for it.
With expiring offline tokens Shopify keeps one current pair per app and shop. So the
merchant's own integration lost its refresh token and asked for a reconnect within the
hour. Those routes now find a shop's integrations here.
"""

from uuid import UUID

from sqlalchemy import and_, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.integration import EcommercePlatform, Integration, IntegrationSyncLog, ProductIntegrationLink
from services.integration.shopify_auth import InvalidShopDomainError, holds_token, is_shop_host, normalize_shop_domain

_SHOP_SUFFIX = ".myshopify.com"


def is_store_url_of_shop(store_url: object, shop: str) -> bool:
    """True if a stored Shopify store URL stands for this shop host. A value that names no shop is no shop."""
    try:
        return normalize_shop_domain(store_url) == shop
    except InvalidShopDomainError:
        return False


async def shopify_integrations_of_shop(
    session: AsyncSession, shop: str, *, user_id: UUID | None = None
) -> list[Integration]:
    """
    The Shopify integrations whose store_url stands for `shop`, however it was typed. When
    `user_id` is given, only that account's. `shop` must be a shop host (lower-case
    `<name>.myshopify.com`). For anything else the answer is empty and nothing is read.

    The query only narrows the rows read; is_store_url_of_shop decides. Every accepted
    spelling, lower-cased and without surrounding spaces, starts with the store name,
    after http:// or https:// or nothing. A shop's name is only [a-z0-9-], so these are
    safe LIKE patterns. They are anchored at the start: "%<name>%" read every Shopify
    integration for a name that is part of "https://" or ".myshopify.com" ("shop", "my",
    "http"), and each address was normalised while Shopify waited for the answer to a
    webhook. The bare pattern leaves out addresses with a scheme, which the two others cover:
    for a name that begins "http://" or "https://" (h, ht, htt, http, https) it matched every
    address stored with one.

    The rows come in the database's order: callers choose among them
    (shopify_auth.choose_shop_integration).
    """
    if not is_shop_host(shop):
        return []
    store_name = shop.removesuffix(_SHOP_SUFFIX)
    stored = func.lower(func.trim(Integration.store_url))
    bare = and_(stored.like(f"{store_name}%"), ~stored.like("http://%"), ~stored.like("https://%"))
    statement = select(Integration).where(
        Integration.platform == EcommercePlatform.SHOPIFY,
        or_(bare, stored.like(f"http://{store_name}%"), stored.like(f"https://{store_name}%")),
    )
    if user_id is not None:
        statement = statement.where(Integration.user_id == user_id)
    rows = (await session.execute(statement)).scalars().all()
    return [row for row in rows if is_store_url_of_shop(row.store_url, shop)]


async def delete_superseded_unowned_integrations(session: AsyncSession, shop: str, *, keep: Integration) -> int:
    """
    Delete the integrations of `shop` that nobody owns and that hold a token, other than
    `keep`, with the rows that refer to them (children first, as the hard delete in
    api/v1/routes/integrations/crud.py does). Returns how many were deleted.

    For a caller that has just stored the shop's new pair in `keep`, under the shop's lock
    and in the transaction that stores it. Shopify keeps one current pair per app and shop,
    so the request that got that pair retired the pairs these waited with, and a
    non-expiring token they hold is older than it. Left in place, a claim
    (oauth.py claim_integration, which compares a claimed token only with the claimer's own
    integration) would install that older token.

    Integrations a user owns are never touched, nor those without a token: an install
    that has not been completed yet. Called after a code exchange (oauth.py: oauth_callback
    and _keep_token_for_a_claim) and after the token migration's exchange
    (token_manager.migrate_integration_token, BUG-811).
    """
    deleted = 0
    for row in await shopify_integrations_of_shop(session, shop):
        if row.user_id is not None or row.id == keep.id or not holds_token(row):
            continue
        for model in (IntegrationSyncLog, ProductIntegrationLink):
            children = await session.execute(select(model).where(model.integration_id == row.id))
            for child in children.scalars().all():
                await session.delete(child)
        await session.delete(row)
        deleted += 1
    return deleted

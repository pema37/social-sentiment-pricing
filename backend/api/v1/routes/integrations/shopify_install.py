"""Shopify App Store install flow (unauthenticated).

FIXED (2026-03-08): State token is now persisted to DB before redirecting
to Shopify OAuth. Previously state was generated but never saved, causing
the callback to miss the state match, create an orphaned integration with
user_id=None, and leave the real integration in ERROR/DISCONNECTED status.

SECURITY (2026-12-14, BUG-487): a signed install URL can no longer be replayed. Shopify's
HMAC covers `timestamp`, but a signature never expires, and the timestamp was not looked
at: whoever kept an install URL (browser history, a proxy or access log) could send it
again at any time. Each replay wrote a new oauth_state into the shop's integration, so the
callback of a connection in progress then failed with 400 "Invalid OAuth state parameter".
Now the timestamp must lie in the window the OAuth callback uses (is_fresh_shopify_timestamp
in services/integration/shopify_auth.py): checked right after the HMAC, before anything
is read, written or sent (401 otherwise).

FIXED (2026-12-16, BUG-807): the shop's integrations are found by shop host, however their
address was typed (services/integration/shop_integrations.py). A connection started in the
app keeps the address as the merchant typed it ("my-store", "https://my-store.myshopify.com"),
and the lookup compared it with "my-store.myshopify.com". Opening the app then created an
integration nobody owns, and the callback exchanged the code into it. With expiring tokens
that retired the refresh token of the merchant's own connection. Other accounts'
connections of the shop are found too: the merchant's connection ranks first, and the
callback decides who may have the token (oauth.py).
"""

import logging
import secrets
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from db.session import get_session
from models.integration import EcommercePlatform, Integration, IntegrationStatus
from services.integration.shop_integrations import shopify_integrations_of_shop
from services.integration.shopify_auth import (
    OAUTH_CALLBACK_MAX_AGE_SECONDS,
    OAUTH_CALLBACK_MAX_SKEW_SECONDS,
    InvalidShopDomainError,
    choose_shop_integration,
    is_fresh_shopify_timestamp,
    normalize_shop_domain,
    shopify_timestamp_offset,
    verify_shopify_query_hmac,
)
from services.integration.token_manager import shop_lock_key

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/shopify/install")
async def shopify_install(
    request: Request,
    shop: str = Query(..., description="The shop domain from Shopify"),
    hmac: str | None = Query(None),
    timestamp: str | None = Query(None),
    db: AsyncSession = Depends(get_session),
):
    """
    Entry point for Shopify App Store installs.
    No auth required — this is the first thing Shopify hits.
    Redirects merchant to Shopify's OAuth permission screen.

    Before anything is read, written or sent, the request must be Shopify's and recent:
    the HMAC over its query string must verify (401 "Invalid HMAC signature"), then its
    signed `timestamp` must be whole seconds, at most OAUTH_CALLBACK_MAX_AGE_SECONDS (10
    minutes) old and at most OAUTH_CALLBACK_MAX_SKEW_SECONDS (90 seconds) ahead of the
    server's clock (401 "Invalid or expired timestamp", BUG-487), the rule of the OAuth
    callback. Shopify signs this URL each time the app is installed or opened.
    """
    # Verify Shopify HMAC signature on the install request. The shared verifier (also
    # used by the OAuth callback) gets the parameters as pairs: a repeated name, or a
    # missing client secret, fails the check.
    if not verify_shopify_query_hmac(request.query_params.multi_items(), settings.SHOPIFY_CLIENT_SECRET):
        # Nothing from the request in the log: it is not known to come from Shopify.
        logger.warning("Shopify install refused: HMAC verification failed")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid HMAC signature",
        )

    # The signature holds, so `timestamp` is Shopify's: now it must be recent (BUG-487). A
    # signature never expires, and every install request writes a new oauth_state into the
    # shop's integration below: a replayed one made the callback of a connection in progress
    # fail with "Invalid OAuth state parameter".
    now = time.time()
    if not is_fresh_shopify_timestamp(timestamp, now):
        offset = shopify_timestamp_offset(timestamp, now)
        if offset is not None:
            # The offset tells a replay apart from a server clock that is off.
            logger.warning(
                "Shopify install refused: the signed timestamp is %+d seconds from the server's clock "
                "(accepted: -%d to +%d)",
                offset,
                OAUTH_CALLBACK_MAX_AGE_SECONDS,
                OAUTH_CALLBACK_MAX_SKEW_SECONDS,
            )
        else:
            logger.warning("Shopify install refused: the timestamp is missing or not whole seconds")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired timestamp",
        )

    # The value is stored as the integration's store_url and is where the OAuth callback
    # later posts the client secret, so it has to be a shop host even though it is signed.
    try:
        shop = normalize_shop_domain(shop)
    except InvalidShopDomainError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid shop domain",
        ) from exc

    state = secrets.token_urlsafe(32)

    # Wait for a callback of this shop that is running (the app opened twice): it replaces an
    # integration nobody owns that this request would otherwise still read, and write to.
    # The lock the callback and /oauth/init take, held until the commit below.
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": shop_lock_key(shop)})

    # Persist state to DB so the OAuth callback can match it.
    # Without this, callback falls back to find-by-shop and creates
    # an orphaned integration with user_id=None.
    #
    # Several integrations can name the shop, among them ones that any signed-in user
    # can create by typing the shop's name into /oauth/init, and other accounts'
    # connections. They are found however the address was typed ("my-store",
    # "https://my-store.myshopify.com": BUG-807). choose_shop_integration prefers the
    # merchant's connection (holding a token, not disconnected; the newest pair first),
    # then an unowned one holding a token. Whichever gets the state, the callback gives an
    # integration a user owns the token without that user's signed-in browser only when it
    # holds the shop's link and the newest pair (oauth.py,
    # _may_have_the_token_without_a_session).
    integration = choose_shop_integration(await shopify_integrations_of_shop(db, shop))

    if integration:
        integration.oauth_state = state
        db.add(integration)
    else:
        integration = Integration(
            platform=EcommercePlatform.SHOPIFY,
            store_url=shop,
            store_name=shop.replace(".myshopify.com", ""),
            status=IntegrationStatus.DISCONNECTED,
            oauth_state=state,
            access_token_encrypted=b"pending",
        )
        db.add(integration)

    await db.commit()

    scopes = "read_inventory,read_orders,read_products,write_products"
    redirect_uri = f"{settings.BACKEND_URL}/api/v1/integrations/oauth/callback"

    params = urlencode(
        {
            "client_id": settings.SHOPIFY_CLIENT_ID,
            "scope": scopes,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )

    store_name = shop.replace(".myshopify.com", "")
    auth_url = f"https://admin.shopify.com/store/{store_name}/oauth/authorize?{params}"

    logger.info(f"Shopify install initiated for shop: {shop}, integration_id: {integration.id}")

    return RedirectResponse(url=auth_url)

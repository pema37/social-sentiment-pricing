"""Shopify App Store install flow (unauthenticated).

FIXED (2026-03-08): the state was generated but never saved, so the callback missed the
state match, created an orphaned integration with user_id=None and left the real integration
in ERROR/DISCONNECTED status. From then until 2026-12-23 (below) it was stored in the database
before the redirect to Shopify.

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

FIXED (2026-12-21, R10-A): the app opened inside the Shopify admin. The admin loads this route
(the app's application_url) in its frame every time the app is opened. The route answered
every opening with a new oauth_state, and a redirect of the frame to Shopify's authorize page,
which does not render in a frame: the app never showed inside the admin, and each opening
replaced the state of a connection in progress. Now:
  - GET /shopify/install with embedded=1 writes nothing and starts no OAuth. The frame goes on
    to the frontend, FRONTEND_URL/dashboard?embedded=1&shop=..&host=.., where the app signs in
    with the shop's ID token (POST /api/v1/auth/shopify/session). Nothing else of Shopify's
    query is passed on (not id_token, hmac, timestamp, session, locale). A request without
    embedded=1 (an install in the legacy flow, the address opened at top level) starts OAuth
    as before.
  - POST /shopify/install/session starts OAuth for the app inside the admin, which cannot make
    a request that Shopify signs. It is authenticated by the shop's ID token and answers the
    authorize URL, which the app opens at top level.
  - GET /shopify/install/<page>: a deep link or a reload inside the admin goes to that page of
    the frontend (application_url still points here: moving it is the owner's decision).
  - The states made here start with "s.": the OAuth callback sends the browser of a flow that
    Shopify started back into the admin (oauth.py).

FIXED (2026-12-23, BUG-813, BUG-818): these routes store nothing. The state was written into the
integration of the shop that the callback would continue, which can be another account's: that
account could replace the state or delete the integration, and the app opened in a second window
replaced it too. The install that was on Shopify's page then ended on 400 "Invalid OAuth state
parameter". Now the state is signed for the shop (services/integration/install_state.py), and the
callback chooses the integration, or creates one, when the merchant comes back. An install that
is never completed leaves no integration behind.
"""

import logging
import re
import time
from datetime import UTC
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.rate_limit import WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.integration import Integration
from services.integration.install_state import make_install_state
from services.integration.shop_integrations import shopify_integrations_of_shop
from services.integration.shopify_auth import (
    OAUTH_CALLBACK_MAX_AGE_SECONDS,
    OAUTH_CALLBACK_MAX_SKEW_SECONDS,
    InvalidShopDomainError,
    is_fresh_shopify_timestamp,
    normalize_shop_domain,
    shopify_timestamp_offset,
    verify_shopify_query_hmac,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# The scopes both install routes ask Shopify for (_start_oauth).
_SCOPES = "read_inventory,read_orders,read_products,write_products"

# A page of the app that a deep link or a reload inside the admin may go to: letters, digits,
# "-" and "_", in segments joined by single slashes (ASCII only: no dot, so no "..", no
# backslash, no "//", no leading or trailing slash). Anything else goes to the dashboard.
_APP_PAGE = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*")
_APP_PAGE_MAX_LENGTH = 200
_DASHBOARD = "dashboard"

# The loop guard of POST /shopify/install/session: an integration of the shop written less than
# this many seconds ago means an attempt has just ended (a callback, failed or not, writes the
# integration it continued).
_ATTEMPT_JUST_ENDED_SECONDS = 60
_CONNECT_JUST_FAILED = {
    "message": "The last attempt to connect this store did not finish. Try again to connect it.",
    "error_code": "SHOPIFY_CONNECT_JUST_FAILED",
}


class ShopifyInstallStartResponse(BaseModel):
    """Where the app inside the admin sends the top window to connect the shop: Shopify's authorize page."""

    authorization_url: str


def _app_page(app_path: str) -> str | None:
    """The page of the app `app_path` names, or None when it is not one (see _APP_PAGE)."""
    if len(app_path) > _APP_PAGE_MAX_LENGTH or _APP_PAGE.fullmatch(app_path) is None:
        return None
    return app_path


def _into_the_frontend(page: str, shop: str, host: str | None) -> RedirectResponse:
    """
    302 to a page of the frontend for the app inside the admin: embedded=1, the validated shop
    and Shopify's signed `host` (escaped), and nothing else of Shopify's query. Never the
    `id_token` (Shopify's own libraries pass it to the app's own origin only), the hmac, the
    timestamp, the session or the locale. `page` is a fixed value or one _app_page accepted.
    """
    query = {"embedded": "1", "shop": shop}
    if host:
        query["host"] = host
    url = f"{settings.FRONTEND_URL.rstrip('/')}/{page}?{urlencode(query, quote_via=quote)}"
    return RedirectResponse(url=url, status_code=status.HTTP_302_FOUND)


def _an_attempt_just_ended(integration: Integration, now: float) -> bool:
    """
    True when the integration was written less than _ATTEMPT_JUST_ENDED_SECONDS before `now`
    (or after it: another server's clock).

    The app calls POST /shopify/install/session when the exchange has just answered "not
    linked". A callback, failed or not, writes the integration it continued (oauth.py), so an
    attempt has just ended, and ended badly. Starting another at once would loop between the
    admin and Shopify. The status is not looked at: a failed callback leaves an integration
    that held a token as it was. Nor is a state in it: one of POST /oauth/init whose connection
    was never completed stays for good, and would switch the guard off with it. A false alarm
    (another write within the minute, a connection just started in the app) only turns the
    app's automatic step into a button (retry=1).
    """
    written = integration.updated_at
    if written is None:
        return False
    if written.tzinfo is None:
        written = written.replace(tzinfo=UTC)
    return now - written.timestamp() < _ATTEMPT_JUST_ENDED_SECONDS


def _shop_of_a_signed_request(request: Request, shop: str, timestamp: str | None) -> str:
    """
    The shop host of a request Shopify signed, checked before anything is read, written or
    sent (both GET routes): the HMAC, the signed timestamp, then the shop. Raises the
    route's answers otherwise.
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
    # signature never expires: without this, whoever kept an install URL could send it again
    # at any time.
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

    # The value goes into Shopify's authorize URL, into the state (which is signed for it) and
    # into the frontend's address, so it has to be a shop host even though it is signed.
    try:
        return normalize_shop_domain(shop)
    except InvalidShopDomainError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid shop domain",
        ) from exc


def _start_oauth(shop: str) -> str:
    """
    Shopify's authorize URL for `shop` (a shop host), with a new state signed for it
    (install_state.py). Both install routes call this, so their scopes, redirect URI and
    states cannot drift apart.

    Nothing is stored, and the shop's integrations are not read: which of them the connection
    continues is decided when Shopify sends the merchant back (oauth.py).
    """
    params = urlencode(
        {
            "client_id": settings.SHOPIFY_CLIENT_ID,
            "scope": _SCOPES,
            "redirect_uri": f"{settings.BACKEND_URL}/api/v1/integrations/oauth/callback",
            "state": make_install_state(shop),
        }
    )
    store_name = shop.replace(".myshopify.com", "")

    logger.info(f"Shopify install initiated for shop: {shop}")

    return f"https://admin.shopify.com/store/{store_name}/oauth/authorize?{params}"


@router.get("/shopify/install")
@router.get("/shopify/install/", include_in_schema=False)  # else the pages route below takes it, and answers 404
@limiter.exempt  # Shopify decides when and how often it calls
async def shopify_install(
    request: Request,
    shop: str = Query(..., description="The shop domain from Shopify"),
    hmac: str | None = Query(None),
    timestamp: str | None = Query(None),
    embedded: str | None = Query(None, description="1 when the Shopify admin loads the app in its frame"),
    host: str | None = Query(None, description="Shopify's base64 form of the admin address"),
):
    """
    Entry point for Shopify App Store installs, and the app's address in the Shopify admin.
    No auth required — this is the first thing Shopify hits.

    Before anything is read, written or sent, the request must be Shopify's and recent:
    the HMAC over its query string must verify (401 "Invalid HMAC signature"), then its
    signed `timestamp` must be whole seconds, at most OAUTH_CALLBACK_MAX_AGE_SECONDS (10
    minutes) old and at most OAUTH_CALLBACK_MAX_SKEW_SECONDS (90 seconds) ahead of the
    server's clock (401 "Invalid or expired timestamp", BUG-487), the rule of the OAuth
    callback. Shopify signs this URL each time the app is installed or opened. Then the
    shop must be a shop (400 "Invalid shop domain").

    embedded=1 (the admin loads the app in its frame): 302 to the frontend's dashboard with
    embedded=1, the shop and the signed host. Whether the shop is connected is the exchange's
    to say (POST /api/v1/auth/shopify/session), which has the verified ID token; this route
    only has a signed query, and Shopify's authorize page does not render in the frame. To
    connect, the app calls POST /shopify/install/session.

    Otherwise (a top-level request: an install in the legacy flow, or the address opened
    directly): redirects the merchant to Shopify's OAuth permission screen, with a new state
    for the callback.

    Neither way reads or writes the database (since 2026-12-23).
    """
    shop = _shop_of_a_signed_request(request, shop, timestamp)

    if embedded == "1":
        logger.info("Shopify app opened in the admin for shop %s: passed on to the frontend", shop)
        return _into_the_frontend(_DASHBOARD, shop, host)

    return RedirectResponse(url=_start_oauth(shop))


@router.post("/shopify/install/session", response_model=ShopifyInstallStartResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def start_shopify_install_from_the_admin(
    request: Request,
    response: Response,
    retry: str | None = Query(None, description="1 when the merchant asked to try again"),
    db: AsyncSession = Depends(get_session),
) -> ShopifyInstallStartResponse:
    """
    Start OAuth for the app inside the Shopify admin, which cannot make the request Shopify
    signs that GET /shopify/install needs. Called when the exchange answered "not linked"
    without an integration to claim; the app then opens the answered authorize URL at top
    level (App Bridge's open(url, '_top')). A POST that answers the URL, not a redirect: a
    navigation cannot carry the Authorization header, and the ID token must not travel in a URL.

      request   Authorization: Bearer <Shopify ID token>. No body; cookies are not read. The
                only query parameter is retry=1. The shop is the token's and nothing else
                (a shop in the query or in a body is ignored).
      200       {"authorization_url": "https://admin.shopify.com/store/<name>/oauth/authorize?..."},
                Cache-Control: no-store. The same URL as GET /shopify/install redirects to.
      401/503   require_shopify_identity's answers, the exchange's own (SHOPIFY_SESSION_INVALID,
                SHOPIFY_SESSION_UNAVAILABLE).
      409       {"message", "error_code": "SHOPIFY_CONNECT_JUST_FAILED"} unless retry=1: an
                attempt has just ended (_an_attempt_just_ended). The app shows a button that
                calls again with retry=1, so a failing callback cannot loop between the admin
                and Shopify.
      429       the rate limit of POST /oauth/init, per client address.

    Nothing is written, whatever the answer (since 2026-12-23).

    The ID token is checked in the body, after the rate limit: as a dependency it would be
    checked before slowapi counts the request, and refused tokens would not count.
    """
    # The exchange's own check. Imported here: importing api.v1.routes.auth_shopify runs
    # api/v1/__init__.py, which imports every router of the application, and the tests load
    # this module on its own from its file (tests/integration_security/conftest.py, _Routes).
    from api.v1.routes.auth_shopify import require_shopify_identity

    shop = require_shopify_identity(request).shop

    if retry != "1":
        # Every integration of the shop is looked at: which one the last callback continued is
        # not known here (that depends on its state and on who was signed in).
        now = time.time()
        for integration in await shopify_integrations_of_shop(db, shop):
            if _an_attempt_just_ended(integration, now):
                logger.info(
                    "Shopify install start refused for shop %s: an attempt ended less than %d seconds ago "
                    "(integration %s)",
                    shop,
                    _ATTEMPT_JUST_ENDED_SECONDS,
                    integration.id,
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=_CONNECT_JUST_FAILED,
                    headers={"Cache-Control": "no-store"},
                )

    response.headers["Cache-Control"] = "no-store"
    return ShopifyInstallStartResponse(authorization_url=_start_oauth(shop))


@router.get("/shopify/install/{app_path:path}")
@limiter.exempt  # Shopify decides when and how often it calls
async def open_a_page_of_the_app_in_the_admin(
    request: Request,
    app_path: str,
    shop: str = Query(..., description="The shop domain from Shopify"),
    hmac: str | None = Query(None),
    timestamp: str | None = Query(None),
    embedded: str | None = Query(None),
    host: str | None = Query(None),
):
    """
    A page of the app opened inside the admin while application_url is this backend (a deep
    link, or a reload of a page other than the first): the checks of GET /shopify/install,
    then, for embedded=1 only, 302 to the same page of the frontend with embedded=1, the shop
    and the signed host. The path is not covered by Shopify's signature, so it is passed on
    only when it is a plain page path (_app_page); anything else goes to the dashboard.
    Nothing is read or written. Without embedded=1: 404, as before this route existed.

    GET /shopify/install/session ends here too, never in the POST route of that path.
    """
    shop = _shop_of_a_signed_request(request, shop, timestamp)
    if embedded != "1":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return _into_the_frontend(_app_page(app_path) or _DASHBOARD, shop, host)

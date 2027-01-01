# backend/api/v1/routes/integrations/oauth.py
"""OAuth flow and WooCommerce API key connection endpoints.

UPDATED (2026-02-20): After successful Shopify OAuth, redirect to billing
plan selection instead of straight to dashboard. This ensures new installs
are prompted to pick a paid plan (Shopify App Store compliance requirement).

FIXED (2026-03-08): Permanent install flow fix:
- Embedded installs (host param present) → billing page
- Direct installs while logged in (user_id set, no host) → integrations page
- Direct installs while logged out (user_id None) → login page with claim redirect

FIXED (2026-03-22): Post-OAuth redirect fix:
- Embedded installs (host param present) → integrations page (was billing)
- Merchants should land on /integrations after successful OAuth, not /settings/billing
- Added /claim endpoint to attach orphaned integrations to authenticated users

FIXED (2026-03-13): init_oauth now allows reconnect from ERROR state.
Previously only DISCONNECTED was allowed past the "already connected" guard.
A revoked token leaves status=ERROR in the DB (via the health check fix),
so the reconnect CTA must be able to re-initiate OAuth from ERROR state.

FIXED (2026-03-17): init_oauth reconnect path now clears stale token.
Previously access_token_encrypted was not cleared on reconnect, leaving
the old invalid token in DB. If callback failed, stale token persisted
and decrypt_token would fail with "invalid credentials" on next read.

FIXED (2026-03-21): Three bugs resolved:

BUG 1 — Duplicate integration on reconnect after orphaned install:
  When a merchant installed via App Store (user_id=None stub created),
  then returned to the app and clicked "Connect Shopify" again, init_oauth
  queried by user_id and missed the orphaned row (user_id=None), creating
  a duplicate DISCONNECTED record. The orphaned ACTIVE record with the real
  token was never linked. Fixed: init_oauth now checks for orphaned records
  (user_id=None) for the same platform+store_url and claims them instead of
  creating a duplicate.

BUG 2 — Claim endpoint required ACTIVE status:
  After App Store install, if any background job (health check, Celery beat)
  or UI action changed the integration status between OAuth completion and
  the claim flow completing, claim would fail silently with 404.
  Fixed: claim now accepts any status — it only requires user_id=None and a
  non-pending token. Status is preserved; the merchant can reconnect after.

BUG 3 — No logging on which OAuth path was taken:
  Impossible to diagnose install failures without knowing whether the callback
  hit Path 1 (embedded), Path 2 (direct+logged-in), or Path 3 (direct+anon).
  Fixed: explicit logger.info on each path taken.

SECURITY (2026-11-30): the callback is now authenticated.
  GET /oauth/callback has no login. It accepted any `shop`, never looked at `hmac`,
  and posted the app's client secret to https://{shop}/admin/oauth/access_token, so
  anyone could have the secret sent to a host of their choice; the remote answer came
  back in the redirect. Now the shop must be <name>.myshopify.com and Shopify's HMAC
  over the query string must verify before the handler touches the database or the
  network, and a failed exchange stores and returns fixed texts only.

SECURITY (2026-11-30): a shop's token goes only to an account proven to act for it.
  Any signed-in user could call /oauth/init with another merchant's shop and so own an
  integration of that shop without a token. The merchant's next install, app load or
  completed authorization (all genuinely signed by Shopify) then stored the merchant's
  token in that integration, ACTIVE, for the other user. Now an integration that a user
  started and that has never held a token gets the token only when the browser that
  completed OAuth is signed in as that user; otherwise the token goes into a new
  integration nobody owns, and only that browser is sent its id, to claim it. See
  _keep_token_for_a_claim() and claim_integration().

SECURITY (2026-11-30, follow-up):
  - The callback refuses (400) a state that belongs to anything but a Shopify
    integration of the shop Shopify signed for, before anything is written or sent.
  - /oauth/init no longer adopts an integration nobody owns (BUG 1's fix above): that let
    anyone signed in empty the token of a merchant's unclaimed App Store install. The
    claim merges into the claimer's own integration of the shop instead.
  - A claim registers the shop's webhooks, as the callback does for a direct link.

SECURITY (2026-11-30, cross-site requests): the POST routes here act as the user of the
session cookie, and that cookie is SameSite=None: a page of any site could make a
signed-in merchant's browser claim an integration of the page owner's shop into the
merchant's account (a plain HTML form; the claim needs no body) or empty the merchant's
stored token through /oauth/init (fetch() with a body that has no content type, which
FastAPI read as JSON until 0.132, needs no CORS preflight). Now such a request must come from one of
the frontend origins: core.deps.get_current_user refuses it otherwise.

SECURITY (2026-12-01): the claim page claimed whatever integration its link named, on load.
It now shows what GET /{id}/claim (preview_claim) names and claims only when the merchant
confirms.

SECURITY (2026-12-11, BUG-361): a signed callback URL can no longer be replayed.
  Shopify's HMAC covers `timestamp`, but a signature never expires: whoever kept a callback
  URL (browser history, a proxy or access log) could send it again at any time. A replay
  without `state` reached the code exchange with a code Shopify had used up long ago, and
  the failed exchange set the shop's integration, the ACTIVE one that holds the token, to
  ERROR. Now the callback refuses (401) a timestamp that is missing, not whole seconds,
  more than OAUTH_CALLBACK_MAX_AGE_SECONDS old or more than OAUTH_CALLBACK_MAX_SKEW_SECONDS
  ahead, right after the HMAC check and before anything else. And a failed exchange leaves
  an integration that already held a token as it was (status, token, error message); it
  uses up only the state the callback brought, never the state of another connection.

SECURITY (2026-12-14, BUG-487): the timestamp rule moved, unchanged, to
  services/integration/shopify_auth.py (is_fresh_shopify_timestamp), so that the install
  route (shopify_install.py) applies the same one: a replayed install request used to
  rewrite the oauth_state of a connection in progress.

FIXED (2026-12-16, BUG-807): a Shopify store is found by its shop host, however its address
  was typed (services/integration/shop_integrations.py).
  - The callback without a state compared store_url with "<name>.myshopify.com". It missed
    a connection typed in the app as "my-store" or "https://my-store.myshopify.com",
    created an integration nobody owns and exchanged the code into that one. With expiring
    tokens that retired the merchant's refresh token.
  - /oauth/init missed the user's own connection when it had been typed another way, and
    started a second one. It also took its advisory lock on the typed text; it now takes the
    shop's lock, the one the callback and the token manager take. The connection stored as
    typed still comes first (the Reconnect button sends that integration's own address).
  - With every spelling found, the most recently changed integration holding a token could
    be any account's, a disconnected one too, and the callback gave it the shop's new token
    without a session (as it already did for rows stored as the shop host). An integration a
    user owns now gets it without its owner's signed-in browser only when it links the shop
    (links_its_shop, the embedded session's rule) and no other account's integration of
    the shop holds a pair as new as its own (holds_newer_pair): see
    _may_have_the_token_without_a_session. Opening the app no longer sets a PAUSED
    integration ACTIVE, and a claim no longer replaces a newer pair with an older one.

FIXED (2026-12-21, BUG-807, third review):
  - /oauth/init emptied the token of the integration being reconnected (2026-03-17, above),
    and with it the record that this account holds the shop's newest pair. When the
    reconnect was then left unfinished and the app opened again, another account's older
    connection got the token. A Shopify integration that holds a token now keeps it, with
    its status and message, until a new one takes its place. A reconnect that is cancelled
    or fails leaves the integration as it was.
  - The app opened again before anyone claimed the shop's token ended on "connected" with
    nothing connected. It now ends on the claim page, with a new id: a claim link handed
    out for the token before it does not reach the new one (_keep_token_for_a_claim).
  - Each completed exchange deletes the shop's other integrations that nobody owns and that
    hold a token: it retired their pairs, and claiming one put a retired pair into the
    merchant's integration (shop_integrations.delete_superseded_unowned_integrations).
  - The claim takes the shop's lock: a callback running at the same moment replaced the
    pair the claim was copying.
  - The claim puts the token into the claimer's integration that links the shop, or did,
    before one that never got a token: the product links hang on the former.

FIXED (2026-12-21, R10-A): where the browser goes after the callback is chosen by who started
  the flow, no longer by `host`. Shopify started it (no state, or a state of the install
  routes, which starts with install_state.INSTALL_STATE_PREFIX): back into the app inside
  the merchant's admin, https://admin.shopify.com/store/<name>/apps/<client id>, after a
  success, a failure or a token kept for a claim alike. It used to end on the frontend at top
  level, outside the admin, and an install completed while signed out ended on "connected"
  with nothing connected whenever Shopify sent `host`. Inside the admin the app signs in with
  the shop's ID token, and the exchange names the integration that waits for a claim. A flow
  started in the app (POST /oauth/init) keeps the integrations page, the claim page and the
  error page, without `shop` and `host` in them.

FIXED (2026-12-23):
  - BUG-813, BUG-818: the state of the install routes is signed for the shop and stored
    nowhere (services/integration/install_state.py). The callback treats it as no state: no
    integration of another account and no second window can make it unknown.
  - BUG-814: a connection that another account started in the app, completed in a browser that is
    not signed in as that account, retired the pair of the connection in use before it was
    decided who gets the new one. When the shop has a connection in use, it is refused now before
    the code is exchanged.
  - BUG-822: the callback and POST /woocommerce/connect wait for the store's answer, and then
    wrote over a pause, a disconnect or a deletion that had come in meanwhile. An error that a
    health check recorded in that time, for the old token, stayed beside the new one. Both now
    read the integration again after the wait, under a row lock. Two connects of one WooCommerce
    store at once make one integration.

FIXED (2026-12-29), POST /woocommerce/connect:
  - BUG-1120: keys that may only read are refused, with a text that says which to make.
"""

import logging
import secrets
import time
from datetime import UTC, datetime
from urllib.parse import quote, urlencode
from uuid import UUID
from zlib import crc32

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import text
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.deps import get_current_user, get_user_and_release_connection, oauth2_scheme
from core.encryption import encrypt_token
from core.rate_limit import WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    IntegrationSyncLog,
    ProductIntegrationLink,
)
from models.user import User
from schemas.integration import (
    IntegrationResponse,
    OAuthInitRequest,
    OAuthInitResponse,
    WooCommerceConnectRequest,
)
from services.integration import ShopifyService, WebhookRegistrationService, WooCommerceService
from services.integration.account_closing import account_is_open
from services.integration.http_client import StoreUrlNotAllowedError, ensure_request_allowed
from services.integration.install_state import (
    INSTALL_STATE_PREFIX,
    is_expired_install_state,
    is_install_state_for,
)
from services.integration.schemas import OAuthResult
from services.integration.shop_integrations import (
    delete_superseded_unowned_integrations,
    shopify_integrations_of_shop,
)
from services.integration.shopify_auth import (
    OAUTH_CALLBACK_MAX_AGE_SECONDS,
    OAUTH_CALLBACK_MAX_SKEW_SECONDS,
    InvalidShopDomainError,
    choose_shop_integration,
    holds_newer_pair,
    holds_token,
    is_fresh_shopify_timestamp,
    is_shop_host,
    links_its_shop,
    normalize_shop_domain,
    shopify_timestamp_offset,
    verify_shopify_query_hmac,
)
from services.integration.shopify_service import (
    OAUTH_ERROR_BAD_RESPONSE,
    OAUTH_ERROR_INVALID_SHOP,
    OAUTH_ERROR_REJECTED,
    OAUTH_ERROR_UNREACHABLE,
)
from services.integration.store_address import same_store_address, store_address_identity
from services.integration.token_manager import shop_lock_key, store_token_pair
from services.integration.woocommerce_service import ERROR_KEYS_CANNOT_WRITE

logger = logging.getLogger(__name__)

router = APIRouter()

# Statuses that block a new OAuth init — only a fully ACTIVE integration
# should prevent re-connection. ERROR and DISCONNECTED must be allowed
# through so the merchant can reconnect without contacting support.
_RECONNECTABLE_STATUSES = {IntegrationStatus.DISCONNECTED, IntegrationStatus.ERROR}

# What a failed code exchange leaves behind: the text stored in
# integrations.error_message and shown by the frontend (`message` in the redirect), and
# the `reason` code next to it. Both are fixed. Nothing the remote host answered and no
# exception text goes into the database or the redirect URL.
_OAUTH_FAILURE_DEFAULT = ("connection_failed", "Could not finish connecting the store. Please try again.")
_OAUTH_FAILURES = {
    OAUTH_ERROR_REJECTED: (
        OAUTH_ERROR_REJECTED,
        "Shopify did not accept the authorization. Please connect your store again.",
    ),
    OAUTH_ERROR_UNREACHABLE: (
        OAUTH_ERROR_UNREACHABLE,
        "Could not reach Shopify to finish connecting the store. Please try again.",
    ),
    OAUTH_ERROR_BAD_RESPONSE: (
        OAUTH_ERROR_BAD_RESPONSE,
        "Shopify returned an unexpected answer while connecting the store. Please try again.",
    ),
    OAUTH_ERROR_INVALID_SHOP: (
        OAUTH_ERROR_INVALID_SHOP,
        "This connection was started with a store URL that is not a Shopify shop domain. "
        "Please connect again with your-store.myshopify.com.",
    ),
}
# A connection refused before the code is exchanged (BUG-814): `reason` and `message` in the
# redirect, stored nowhere.
_CONNECTED_ELSEWHERE = (
    "connected_elsewhere",
    "This store is already connected to ActualPrice. If you are not signed in, sign in and start again. "
    "If you are, disconnect the store first in the ActualPrice account that uses it: opening ActualPrice in "
    "your Shopify admin brings you to that account.",
)
# An install whose state is too old. Read only where the app's page in the admin has no address.
_INSTALL_EXPIRED = (
    "install_expired",
    "Connecting the store took too long. Open ActualPrice in your Shopify admin to start again.",
)


# The callback's `timestamp`: when Shopify signed the redirect, in seconds since the epoch.
# The signature itself never expires (BUG-361), so the callback is accepted only inside the
# window of is_fresh_shopify_timestamp (services/integration/shopify_auth.py, shared with
# the install route since BUG-487): at most OAUTH_CALLBACK_MAX_AGE_SECONDS old and at most
# OAUTH_CALLBACK_MAX_SKEW_SECONDS ahead of the server's clock.
_TIMESTAMP_REFUSED = "Invalid or expired OAuth timestamp"


# Answer to a WooCommerce store URL that requests may not be sent to. One text for every
# reason (form, private address, lookup failure): the caller is not told which.
_STORE_URL_NOT_ALLOWED = (
    "This store URL cannot be used. Enter the public address of your store, for example https://shop.example.com"
)

# Answer to a Shopify store URL that names no shop. OAuthInitRequest refuses one first (422).
_NOT_A_SHOP_DOMAIN = "Enter your Shopify store domain, for example my-store.myshopify.com"

# Answer of POST /oauth/init for WooCommerce, whose stores connect with API keys (BUG-621).
_WOOCOMMERCE_USES_API_KEYS = (
    "WooCommerce stores are connected with API keys. Enter your store's consumer key and secret instead."
)


async def _refuse_unusable_woocommerce_url(store_url: str) -> None:
    """
    400 unless requests may be sent to this WooCommerce store URL.

    Called before the URL is stored. The value decides where every later request for the
    integration goes, with the merchant's API keys, including the health poll that runs
    every 30 minutes: http or https only, no credentials, query or fragment in it, and a
    host that is a public address (services/integration/http_client.py). Each request is
    checked again: its form before anything is sent, its host's addresses by the transport
    that then connects to one of them (http_client.store_api_client).
    """
    base_url = WooCommerceService().normalize_store_url(store_url)
    try:
        await ensure_request_allowed(EcommercePlatform.WOOCOMMERCE.value, base_url)
    except StoreUrlNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_STORE_URL_NOT_ALLOWED,
        ) from exc


def _woocommerce_integration_of_the_store(own_rows: list[Integration], store_url: str) -> Integration | None:
    """
    Which of the merchant's own WooCommerce integrations (oldest first) POST
    /woocommerce/connect updates for `store_url`, or None for a new one (BUG-621).

    The store is the address's identity (services/integration/store_address.py): host, port
    and path, without the scheme and trailing slashes; an address without an identity is
    compared exactly, as before. Rows that the old exact match let share a store are
    neither merged nor deleted; one of them is chosen, the same one every time:
      1. the one stored exactly as sent: the card's Reconnect sends its integration's own
         address, and that integration is the one the merchant means (also beside a PAUSED one
         whose address is spelled differently);
      2. otherwise a connected (ACTIVE) one, so the answer is "already connected";
      3. otherwise a PAUSED one, which gets the keys and stays paused: made ACTIVE beside
         it, another one would start the syncs and price pushes the merchant stopped;
      4. otherwise the oldest (created_at, then id), which no update changes.
    """
    same_store = [row for row in own_rows if same_store_address(row.store_url, store_url)]
    candidates = [row for row in same_store if row.store_url == store_url] or same_store
    connected = [row for row in candidates if row.status == IntegrationStatus.ACTIVE]
    paused = [row for row in candidates if row.status == IntegrationStatus.PAUSED]
    return (connected or paused or candidates or [None])[0]


async def _woocommerce_integration_to_connect(
    db: AsyncSession, user_id: UUID, store_url: str, *, lock: bool = False
) -> Integration | None:
    """
    The merchant's integration that POST /woocommerce/connect gives the new keys, or None for a
    new one (_woocommerce_integration_of_the_store). 400 when the store is connected already.

    The merchant's integrations are read as they are in the database now, also when this session
    has read them before. With `lock` nobody else changes or deletes them until this transaction
    ends. It is the lock an UPDATE takes (key_share): the product links that a running sync is
    inserting for the store are not waited for. The rows are locked in the order of their ids, the
    order in which a commit writes several: two transactions that take them in different orders can
    end up waiting for each other.
    """
    stmt = (
        select(Integration)
        .where(
            Integration.user_id == user_id,
            Integration.platform == EcommercePlatform.WOOCOMMERCE,
        )
        .order_by(Integration.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update(key_share=True)
    result = await db.execute(stmt)
    oldest_first = sorted(result.scalars().all(), key=lambda row: (row.created_at, row.id))
    existing = _woocommerce_integration_of_the_store(oldest_first, store_url)

    if existing and existing.status == IntegrationStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This store is already connected",
        )
    return existing


def _woocommerce_lock_key(user_id: UUID, store_url: str) -> int:
    """
    The advisory lock key of a merchant's connection of one WooCommerce store, however its address
    is spelled (made as token_manager.shop_lock_key makes a Shopify shop's).
    """
    store = store_address_identity(store_url) or store_url
    return crc32(f"woocommerce:{user_id}:{store}".encode()) & 0x7FFFFFFF


async def _signed_in_user_id(request: Request, db: AsyncSession) -> UUID | None:
    """
    The account this browser is signed in to, or None: the session cookie or bearer token
    that get_current_user accepts on every other route (a valid access token of an
    active user). For the callback, which has no login of its own.
    """
    try:
        user = await get_current_user(request=request, token=await oauth2_scheme(request), db=db)
    except HTTPException:
        return None
    return user.id


def _started_by_shopify(state: str | None) -> bool:
    """
    Whether Shopify started the flow a callback completes: a callback without a state (an
    install in the legacy flow), or with a state of the install routes (it starts with
    INSTALL_STATE_PREFIX). The states of POST /oauth/init have no dot: a flow started in
    the app. The callback accepts only a state that is signed for the shop or stored in one of
    its integrations, so the prefix cannot be added from outside.
    """
    return not state or state.startswith(INSTALL_STATE_PREFIX)


def _back_into_the_admin(shop: str) -> RedirectResponse | None:
    """
    302 to the app inside the merchant's Shopify admin,
    https://admin.shopify.com/store/<store name>/apps/<the app's client ID>: where a flow
    that Shopify started ends (Shopify's App Store requirement 2.3.3: back to the app's UI
    once the permissions are accepted; for an embedded app that is inside the admin). A fixed
    host and two values the server controls: the store name of `shop`, which the callback
    has validated as a shop host, and the app's client ID. Nothing from `host` or the query.

    None when the client ID is not set, with one line in the log: the caller then sends the
    browser where a flow started in the app goes.
    """
    client_id = (settings.SHOPIFY_CLIENT_ID or "").strip()
    if not client_id:
        logger.warning(
            "oauth_callback: SHOPIFY_CLIENT_ID is not set, so the browser is sent to the frontend "
            "instead of back into the Shopify admin"
        )
        return None
    store_name = shop.removesuffix(".myshopify.com")
    return RedirectResponse(
        url=f"https://admin.shopify.com/store/{store_name}/apps/{quote(client_id, safe='')}",
        status_code=status.HTTP_302_FOUND,
    )


def _not_connected(shop: str, state: str | None, reason: str, message: str) -> RedirectResponse:
    """
    Where a connection that ended without a token sends the browser: back into the admin when
    Shopify started the flow. The app there finds the shop not linked, and the start route (POST
    /shopify/install/session) turns its next automatic attempt into a button: a failing exchange
    cannot loop. Otherwise to the integrations page, which shows `message`, a fixed text.
    """
    if _started_by_shopify(state) and (into_the_admin := _back_into_the_admin(shop)) is not None:
        return into_the_admin

    error_query = urlencode(
        {
            "error": "oauth_failed",
            "message": message,
            "reason": reason,
            "platform": EcommercePlatform.SHOPIFY.value,
        },
        quote_via=quote,
    )
    error_url = f"{settings.FRONTEND_URL}/integrations?{error_query}"
    return RedirectResponse(url=error_url, status_code=status.HTTP_302_FOUND)


async def _keep_token_for_a_claim(
    db: AsyncSession,
    continued: Integration,
    oauth_result: OAuthResult,
    *,
    shop: str,
    started_by_shopify: bool,
) -> RedirectResponse:
    """
    Store a newly exchanged token in a new integration that nobody owns, and send the
    browser that completed OAuth to the claim page with that integration's id. When Shopify
    started the flow, back into the admin instead (_back_into_the_admin): there the app's
    exchange names that integration as the one to claim (claim_integration_id).

    For an integration a user owns that may not have the token without that user's
    signed-in browser (see _may_have_the_token_without_a_session), when the browser
    completing OAuth is not signed in as that user. Mostly one that a user started (POST
    /oauth/init, possibly continued by an install) and that has never held a
    token: typing a shop's name into /oauth/init proves nothing about the shop, so the
    token must not go to that user. Also one its owner disconnected, and one whose pair
    another account's later connection retired: these keep the token they hold and their
    status. The person who completed OAuth with
    Shopify claims it after signing in (POST /{id}/claim); claim_integration() puts the
    token into the claimer's own integration for the shop if there is one, so a merchant
    whose browser did not send the session cookie here still ends up with the integration
    they started. (Not when another connection of the shop is in use: the callback refuses that
    before the code is exchanged, BUG-814. The merchant disconnects the shop there first.) That
    integration keeps everything but its state, which is used up.

    Also for an integration nobody owns whose token already waited for a claim: the app was
    opened again before anyone claimed it. The new token goes into an integration with an
    id of its own, and the old one is deleted: the id is what allows a claim, and only the
    browser that completed this exchange is sent the new one. Whoever kept the claim link of
    an earlier opening cannot claim the token of this one.
    """
    shop_host = normalize_shop_domain(continued.store_url)  # what the code was exchanged with
    unclaimed = Integration(
        platform=EcommercePlatform.SHOPIFY,
        store_url=shop_host,
        store_name=shop_host.removesuffix(".myshopify.com"),
        status=IntegrationStatus.DISCONNECTED,
        access_token_encrypted=encrypt_token(oauth_result.access_token),
    )
    store_token_pair(unclaimed, oauth_result)  # with the refresh token and expiry of an expiring token
    if oauth_result.scope:
        unclaimed.scopes = oauth_result.scope.split(",")
    continued.oauth_state = None
    db.add(continued)
    db.add(unclaimed)
    await delete_superseded_unowned_integrations(db, shop_host, keep=unclaimed)
    await db.commit()

    if continued.user_id is None:
        logger.info(
            "oauth_callback: the token waiting for a claim in integration %s was replaced; the new one waits "
            "in integration %s",
            continued.id,
            unclaimed.id,
        )
    else:
        logger.warning(
            "oauth_callback: integration %s belongs to an account this browser is not signed in to, and may "
            "not have the shop's token without it; the token is kept for a claim in integration %s",
            continued.id,
            unclaimed.id,
        )
    if started_by_shopify and (into_the_admin := _back_into_the_admin(shop)) is not None:
        return into_the_admin
    query = {"integration_id": str(unclaimed.id), "platform": EcommercePlatform.SHOPIFY.value}
    claim_url = f"{settings.FRONTEND_URL}/integrations/claim?{urlencode(query, quote_via=quote)}"
    return RedirectResponse(url=claim_url, status_code=status.HTTP_302_FOUND)


def _is_an_unfinished_start(integration: Integration) -> bool:
    """
    True for a connection a user started (POST /oauth/init) that never got a token and
    never failed: typed, then left. A completed code exchange records the scopes Shopify
    granted, and they stay when an uninstall takes the token away; a failed one sets ERROR.
    """
    return (
        integration.status == IntegrationStatus.DISCONNECTED and not holds_token(integration) and not integration.scopes
    )


def _same_shop(store_url: str, shop_host: str) -> bool:
    try:
        return normalize_shop_domain(store_url) == shop_host
    except InvalidShopDomainError:
        return False


def _is_shopify_integration_of(integration: Integration, shop_host: str) -> bool:
    """True for a Shopify integration whose store URL names this shop host, in whichever form it was typed."""
    return integration.platform == EcommercePlatform.SHOPIFY and _same_shop(integration.store_url, shop_host)


async def _may_have_the_token_without_a_session(db: AsyncSession, integration: Integration, shop_host: str) -> bool:
    """
    Whether `integration`, which a user owns, gets the shop's new token without that user's
    signed-in browser: the app opened again, or reinstalled, by the merchant whose
    connection it is. Both must hold:
      * it links the shop to its owner's account: it holds a token and is not
        DISCONNECTED (links_its_shop, the rule by which the embedded session finds the
        shop's account, ShopifySessionService.link_for_shop). DISCONNECTED is the merchant
        taking the link away: opening the app does not undo that;
      * no integration of another account of the shop, however its address was typed and
        whatever its status, holds a pair as new as its own (holds_newer_pair). Shopify
        keeps one current pair per shop: an older one was retired by a connection made
        after it, by whoever holds the newer one, and a disconnected integration may hold
        it. Two non-expiring tokens cannot be told apart, so a shop that two accounts hold
        such tokens for is decided by neither.
    Integrations nobody owns do not count: they wait for a claim by the browser that
    completed their OAuth.

    Any other integration a user owns gets the token only in that user's signed-in
    browser. Without this rule, the most recently changed integration holding a token got
    it, whatever its account and status: one disconnected, or one in ERROR changed last
    (any edit through PATCH changes it), took the shop's token from the merchant who opened
    the app. Edits change no pair.
    """
    if not links_its_shop(integration):
        return False
    return all(
        holds_newer_pair(integration, row)
        for row in await shopify_integrations_of_shop(db, shop_host)
        if row.user_id is not None and row.user_id != integration.user_id and holds_token(row)
    )


async def _may_have_the_token(request: Request, db: AsyncSession, integration: Integration, shop_host: str) -> bool:
    """
    Whether `integration`, which a user owns, gets the shop's new token from this browser: one that
    may have it without that user's session, or any other when the browser is signed in as that user.
    """
    return (
        await _may_have_the_token_without_a_session(db, integration, shop_host)
        or await _signed_in_user_id(request, db) == integration.user_id
    )


async def _has_a_connection_in_use(db: AsyncSession, shop_host: str) -> bool:
    """
    Whether one of the shop's integrations that a user owns may have the shop's token without that
    user's session: it holds the shop's link and its newest pair, which a code exchange for any
    other integration would retire.
    """
    for row in await shopify_integrations_of_shop(db, shop_host):
        if row.user_id is not None and await _may_have_the_token_without_a_session(db, row, shop_host):
            return True
    return False


async def _own_integration_for_the_same_shop(
    db: AsyncSession, user_id: UUID, unowned: Integration
) -> Integration | None:
    """
    The claimer's own Shopify integration for the shop of `unowned`, however its store
    URL was typed ("my-store", "https://my-store.myshopify.com", ...), or None.

    An account can have several, typed in different ways before BUG-807 was fixed. The one
    choose_shop_integration ranks first gets the token, as when the app is opened: one that
    links the shop, then one the merchant disconnected, then one that never got a token.
    Until 2026-12-21 the last kind came first. A connection the merchant had once started
    and left unfinished then became the ACTIVE one, while the product links stayed with the
    disconnected one, which no sync and no price push reads.
    """
    if unowned.platform != EcommercePlatform.SHOPIFY:
        return None
    try:
        shop_host = normalize_shop_domain(unowned.store_url)
    except InvalidShopDomainError:
        return None
    return choose_shop_integration(await shopify_integrations_of_shop(db, shop_host, user_id=user_id))


async def _unowned_integration(db: AsyncSession, integration_id: UUID) -> Integration | None:
    """
    The integration with this id if nobody owns it: the first condition of a claim. As it is
    in the database now, also when this session has read it before (claim_integration).
    """
    result = await db.execute(
        select(Integration)
        .where(
            Integration.id == integration_id,
            Integration.user_id.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def _take_the_lock_of_its_shop(db: AsyncSession, integration: Integration) -> None:
    """
    Wait for the advisory lock of a Shopify integration's shop, and hold it until this
    transaction ends: the lock the callback, /oauth/init and the token manager take
    (token_manager.shop_lock_key). An integration of another platform has none, and nor has
    an address that names no shop, which no callback stores.
    """
    if integration.platform != EcommercePlatform.SHOPIFY:
        return
    try:
        lock_key = shop_lock_key(integration.store_url)
    except InvalidShopDomainError:
        return
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


def _shop_of(integration: Integration) -> str:
    """
    The shop a claim would attach, as the claim page names it: the shop host for Shopify, the
    stored address without surrounding spaces otherwise (and for a Shopify address that is not
    a shop host, which no callback stores). Empty when nothing is stored.
    """
    if integration.platform == EcommercePlatform.SHOPIFY:
        try:
            return normalize_shop_domain(integration.store_url)
        except InvalidShopDomainError:
            pass
    return (integration.store_url or "").strip()


async def _delete_unowned_integration(db: AsyncSession, integration: Integration) -> None:
    """Delete an integration and what refers to it, children first (as the hard delete in crud.py does)."""
    for model in (IntegrationSyncLog, ProductIntegrationLink):
        children = await db.execute(select(model).where(model.integration_id == integration.id))
        for child in children.scalars().all():
            await db.delete(child)
    await db.delete(integration)


def get_ecommerce_service(platform: EcommercePlatform):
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


@router.post("/oauth/init", response_model=OAuthInitResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def init_oauth(
    request: Request,
    data: OAuthInitRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Start OAuth flow for connecting a store.

    Allows reconnect when the existing integration is in ERROR or
    DISCONNECTED state. Only blocks if status is ACTIVE (healthy token).

    Starting a reconnect of a Shopify integration that holds a token changes nothing but its
    state (and the spelling of its address): the merchant may never finish it.

    SECURITY (2026-11-30): an integration nobody owns is no longer taken over here.
    From 2026-03-21 this route adopted an unowned integration of the same store (an App
    Store install not claimed yet) and emptied its token, so that the merchant's next
    connection would not leave a duplicate. Typing a store's name proves nothing about
    the store: anyone signed in could undo a merchant's install that way, and the
    merchant had to install again. Such an integration is claimed by the browser that
    completed its OAuth (POST /{id}/claim), and the claim merges it into the claimer's own
    integration of the shop, which avoids the duplicate instead.
    """
    # WooCommerce has no OAuth here: its stores connect with API keys (POST
    # /woocommerce/connect). This route set the merchant's WooCommerce integration to
    # DISCONNECTED, emptied its keys and answered the store's WP admin page, with no way back
    # to the app (BUG-503); no screen calls it for WooCommerce. Refused before anything is
    # read, written or looked up (BUG-621).
    if data.platform == EcommercePlatform.WOOCOMMERCE:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_WOOCOMMERCE_USES_API_KEYS)

    # A Shopify store_url was checked by OAuthInitRequest (it has to be a shop). The store
    # is its shop host, however the address was typed (BUG-807).
    shop_host = None
    if data.platform == EcommercePlatform.SHOPIFY:
        try:
            shop_host = normalize_shop_domain(data.store_url)
        except InvalidShopDomainError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_NOT_A_SHOP_DOMAIN) from exc

    # Serialize concurrent OAuth flows for the same store to prevent duplicates. A Shopify
    # shop takes the lock of its host, whichever way it was typed: the lock the callback and
    # the token manager take (token_manager.shop_lock_key).
    if shop_host is not None:
        lock_key = shop_lock_key(shop_host)
    else:
        lock_key = crc32(f"{data.platform.value}:{data.store_url}".encode()) & 0x7FFFFFFF
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})

    # An integration this user already has for the store is reconnected. Integrations of
    # other users, and integrations nobody owns, are left alone (see the docstring).
    if shop_host is not None:
        # The user's integrations of the shop, however it was typed this time or before. The
        # ones stored exactly as typed come first, as before BUG-807: the Reconnect button
        # sends its integration's own store_url, and that integration is the one to
        # reconnect even if another of the user's connections of the shop works. A start
        # that was left unfinished does not come first: no button leads to it, and no
        # product link hangs on it. Only if no other is stored that way do all of them count.
        # Among the ones that count: if one is connected (ACTIVE or PAUSED), the store is
        # already connected; otherwise the one choose_shop_integration ranks first is
        # reconnected.
        own = await shopify_integrations_of_shop(db, shop_host, user_id=current_user.id)
        exact = [row for row in own if row.store_url == data.store_url and not _is_an_unfinished_start(row)]
        candidates = exact or own
        connected = [row for row in candidates if row.status not in _RECONNECTABLE_STATUSES]
        existing = connected[0] if connected else choose_shop_integration(candidates)
    else:
        stmt = select(Integration).where(
            Integration.user_id == current_user.id,
            Integration.platform == data.platform,
            Integration.store_url == data.store_url,
        )
        result = await db.execute(stmt)
        existing = result.scalars().first()

    if existing and existing.status not in _RECONNECTABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This store is already connected",
        )

    state = secrets.token_urlsafe(32)
    service = get_ecommerce_service(data.platform)
    redirect_uri = f"{settings.BACKEND_URL}/api/v1/integrations/oauth/callback"

    try:
        auth_url = service.generate_oauth_url(
            store_url=data.store_url,
            state=state,
            redirect_uri=redirect_uri,
        )
    except InvalidShopDomainError as exc:
        # OAuthInitRequest already refuses such a value; this is the same rule applied
        # by the service, kept so that nothing is stored if the two ever disagree.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_NOT_A_SHOP_DOMAIN) from exc

    if existing:
        existing.oauth_state = state
        existing.store_url = data.store_url
        if shop_host is None or not holds_token(existing):
            existing.status = IntegrationStatus.DISCONNECTED
            existing.error_message = None
            existing.access_token_encrypted = b"pending"  # FIXED (2026-03-17): clear stale token
        # A Shopify integration that holds a token keeps it, with its status and message,
        # until the callback or a claim stores the new one (BUG-807 review). The token's age
        # is how the callback tells which account's connection of the shop is the current
        # one: emptied here, a reconnect that was then left unfinished let another account's
        # older connection have the shop's token when the app was next opened.
        db.add(existing)
    else:
        integration = Integration(
            user_id=current_user.id,
            platform=data.platform,
            store_url=data.store_url,
            status=IntegrationStatus.DISCONNECTED,
            oauth_state=state,
            access_token_encrypted=b"pending",
        )
        db.add(integration)

    await db.commit()

    return OAuthInitResponse(authorization_url=auth_url, state=state)


@router.get("/oauth/callback")
@limiter.exempt  # Shopify decides when and how often it calls
async def oauth_callback(
    request: Request,
    code: str,
    shop: str,
    state: str | None = None,
    hmac: str | None = None,
    host: str | None = None,
    timestamp: str | None = None,
    db: AsyncSession = Depends(get_session),
):
    """
    OAuth callback. Where the browser goes afterwards depends on who started the flow
    (R10-A; `host` selects nothing, and no redirect carries it):

    1. Shopify started it (no state, or a state of the install routes: _started_by_shopify):
       → https://admin.shopify.com/store/<name>/apps/<client id>, the app inside the
       merchant's admin, after a success, a failure or a token kept for a claim. There the
       app signs in with the shop's ID token; the exchange names an integration that waits
       for a claim. Without a client ID set: as below.

    2. Started in the app (POST /oauth/init), integration owned (user_id set):
       → /integrations?connected=true (integration is fully linked)

    3. Started in the app, integration nobody owns (user_id=None):
       → /login?redirect=/integrations/claim?integration_id=xxx
       Frontend login page redirects after auth, claim page links the integration.

    A failure in 2 or 3 → /integrations?error=oauth_failed&message=..&reason=..&platform=..,
    fixed texts only; a token kept for a claim in 2 → /integrations/claim?integration_id=..

    The route has no login: every path arrives as a browser redirect from Shopify,
    and Shopify signs that redirect. So before anything else happens (no advisory lock,
    no database read or write, no outbound request):

    - `shop` must be a shop host, <name>.myshopify.com. The code exchange posts the
      app's client secret to that host.
    - the query string's HMAC must verify against the client secret. What is verified
      is every query parameter as received except `hmac` itself (Shopify sends code,
      hmac, host, shop, state and timestamp), sorted by name. A parameter that occurs
      twice, a missing `hmac` and a missing client secret all fail the check. See
      services/integration/shopify_auth.py for the details.
    - the signed `timestamp` must be whole seconds, at most OAUTH_CALLBACK_MAX_AGE_SECONDS
      (10 minutes) old and at most OAUTH_CALLBACK_MAX_SKEW_SECONDS (90 seconds) ahead of
      the server's clock (401 otherwise, BUG-361): a signature never expires, so this is
      what keeps a kept callback URL from being sent again later.

    A failed code exchange is about the code in this request (a replay's code was used up
    long ago), not about a token the integration already holds: an integration that held
    a token keeps its status, token and error message, so a replay inside the window
    cannot set an ACTIVE integration to ERROR. One without a token is set to ERROR with a
    fixed message, except a PAUSED one, which keeps its status and gets the message
    (BUG-821). Either way only the state this callback brought is used up; a callback without a
    state, or with one of the install routes, leaves the state of a connection in progress where
    it is.

    A signed request proves the token comes from the shop, not which of our accounts may
    have it. An integration a user owns gets the token without that user's session only
    when it holds the shop's link and the newest pair: it holds a token, is not
    DISCONNECTED, and no other account's integration of the shop holds a pair as new (the
    app opened again, a reinstall: see _may_have_the_token_without_a_session). Any other
    one gets it only if this browser is signed in as its owner: one a user started that
    has never held a token (anyone signed in can start one for any shop name), one its
    owner disconnected, one whose pair another account's later connection retired.
    Otherwise the token is kept for a claim: a new integration nobody owns, and a redirect
    to /integrations/claim?integration_id=... instead of paths 2 and 3 above, or into the
    admin (path 1; see _keep_token_for_a_claim). So it is for an integration nobody owns that holds a token:
    the app opened again before the claim. A first install is continued as before. A PAUSED
    integration stays PAUSED, whether or not it held a token: a new token does not resume
    its syncs and price pushes (BUG-821).

    A completed exchange retires every other token of the shop. The shop's other
    integrations that nobody owns and that hold one are deleted with it
    (shop_integrations.delete_superseded_unowned_integrations).

    A state must be one the install routes signed for this shop (install_state.py), which says
    no more than no state does, or be stored in a Shopify integration of the shop (POST
    /oauth/init), which is then the one continued. Anything else is refused (400) before
    anything is written or sent. An install's own state that is only too old, because the merchant
    approved the app more than a day later, ends in the admin instead, where the app starts the
    install again (2026-12-24: the merchant was left on a page with the 400 as JSON). No other state
    does: one that this deployment cannot verify would come back the same way, without an end.

    When the token of a connection started in the app could only go to a claim, and another
    connection of the shop is in use (_has_a_connection_in_use), the code is not exchanged at all
    (BUG-814): the exchange would retire that connection's token. The state is used up, and the
    browser is sent to /integrations?error=oauth_failed&reason=connected_elsewhere&...

    Shopify's answer can take a while, and the merchant can pause, disconnect or delete the
    integration meanwhile. Its status and error message are read again before anything is decided
    or stored (BUG-822); one that is gone ends as a failed exchange does, with nothing stored.
    """
    # Shopify sends the shop host in lower case; DNS names are case-insensitive.
    shop = shop.lower()
    if not is_shop_host(shop):
        logger.warning("oauth_callback: refused, shop is not a myshopify.com host")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid shop domain",
        )

    if not verify_shopify_query_hmac(request.query_params.multi_items(), settings.SHOPIFY_CLIENT_SECRET):
        # Nothing from the request in the log: it is not known to come from Shopify.
        logger.warning("oauth_callback: refused, HMAC verification failed")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid HMAC signature",
        )

    # The signature holds, so `timestamp` is Shopify's: now it must be recent (BUG-361).
    now = time.time()
    if not is_fresh_shopify_timestamp(timestamp, now):
        offset = shopify_timestamp_offset(timestamp, now)
        if offset is not None:
            # The offset tells a replay apart from a server clock that is off.
            logger.warning(
                "oauth_callback: refused, the signed timestamp is %+d seconds from the server's clock "
                "(accepted: -%d to +%d)",
                offset,
                OAUTH_CALLBACK_MAX_AGE_SECONDS,
                OAUTH_CALLBACK_MAX_SKEW_SECONDS,
            )
        else:
            logger.warning("oauth_callback: refused, the timestamp is missing or not whole seconds")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_TIMESTAMP_REFUSED,
        )

    # A state of the install routes says what no state says as well: Shopify started this flow. It
    # names no integration, so the callback goes on as without one (BUG-813, BUG-818). Any other
    # state must be stored in an integration: one of POST /oauth/init, or one that the install
    # routes stored before 2026-12-23.
    stored_state = None if is_install_state_for(state, shop, now=now) else state
    integration = None

    # Serialize concurrent callbacks for the same shop to prevent duplicate stubs
    lock_key = crc32(f"shopify:{shop}".encode()) & 0x7FFFFFFF
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})

    # 1. Try state match first (most reliable — set by init_oauth)
    if stored_state:
        stmt = select(Integration).where(Integration.oauth_state == stored_state)
        result = await db.execute(stmt)
        integration = result.scalars().first()

    # 2. Fall back to shop URL lookup ONLY for flows Shopify started (no state, or a signed one).
    #    If another state was provided but didn't match, that's suspicious — reject it.
    if not integration and shop:
        if is_expired_install_state(stored_state, shop, now=now):
            logger.info("oauth_callback: the state of an install is too old for shop=%s — it starts again", shop)
            return _not_connected(shop, state, *_INSTALL_EXPIRED)
        if stored_state:
            # State was provided but didn't match any integration — CSRF attempt. Not the
            # state itself: a value the request carried, never logged (BUG-500 follow-up).
            logger.warning(
                "oauth_callback: refused, the state matches no connection in progress for shop=%s "
                "(possible CSRF attempt)",
                shop,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid OAuth state parameter",
            )
        # App Store install path. Several integrations can name the shop, among them ones that
        # any signed-in user can create by typing its name into /oauth/init, and other
        # accounts' connections, however their address was typed (BUG-807).
        # choose_shop_integration prefers the merchant's connection (holding a token, not
        # disconnected; the newest pair first), then an unowned one holding a token. Whichever
        # it picks, one that a user owns gets the token without that user's signed-in browser
        # only when it may (_may_have_the_token_without_a_session).
        integration = choose_shop_integration(await shopify_integrations_of_shop(db, shop))

    # The integration continued here must be a Shopify integration of the shop Shopify
    # signed for. A state names an integration, and nothing else tied it to that shop: a
    # callback signed for one shop, carrying the state of another store's integration
    # (any state its holder read from a redirect), posted this shop's code and the client
    # secret to the other store's host and left that integration in ERROR, a WooCommerce
    # one included. Nothing has been written or sent at this point.
    if integration is not None and not _is_shopify_integration_of(integration, shop):
        logger.warning(
            "oauth_callback: refused, the state belongs to integration %s, which is not an integration of this shop",
            integration.id,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid OAuth state parameter",
        )

    # 3. Create stub for brand-new App Store installs with no prior record.
    #    user_id will be None — the claim flow links it after login.
    if not integration:
        logger.info(
            f"oauth_callback: no existing integration found for shop={shop} — creating stub (App Store install path)"
        )
        integration = Integration(
            platform=EcommercePlatform.SHOPIFY,
            store_url=shop,
            store_name=shop.replace(".myshopify.com", ""),
            status=IntegrationStatus.DISCONNECTED,
            access_token_encrypted=b"pending",
        )
        db.add(integration)
        await db.flush()

    # Decided before the code is exchanged when the exchange could only do harm (BUG-814): it
    # retires every other token of the shop. When this browser may not give the token to the
    # integration whose connection was started in the app (somebody else's authorize link, or an
    # own one completed while signed out), the token would wait for a claim, and the connection in
    # use, the same account's under another spelling or another account's, would ask for a
    # reconnect within the hour. A flow that Shopify started is the shop's own: it goes on.
    if (
        not _started_by_shopify(state)
        and integration.user_id is not None
        and not await _may_have_the_token(request, db, integration, shop)
        and await _has_a_connection_in_use(db, shop)
    ):
        logger.warning(
            "oauth_callback: refused before the code exchange: integration %s belongs to an account this "
            "browser is not signed in to, and another connection of the shop is in use",
            integration.id,
        )
        integration.oauth_state = None
        db.add(integration)
        await db.commit()
        return _not_connected(shop, state, *_CONNECTED_ELSEWHERE)

    # Whether an earlier code exchange already gave this integration a token. Taken
    # before anything below changes the integration.
    already_held_a_token = holds_token(integration)
    # Whether this callback continues the integration's own state (it was found by it).
    # The exchange uses that state up whatever its outcome. A failed one of a flow Shopify
    # started uses up none: the integration's state may belong to a connection still in progress.
    brought_its_state = stored_state is not None and integration.oauth_state == stored_state

    service = get_ecommerce_service(integration.platform)
    redirect_uri = f"{settings.BACKEND_URL}/api/v1/integrations/oauth/callback"

    oauth_result = await service.exchange_oauth_code(
        store_url=integration.store_url,
        code=code,
        redirect_uri=redirect_uri,
    )

    # The merchant can have paused or disconnected the store while Shopify answered: PATCH and
    # DELETE /integrations/{id} do not wait for the shop's lock. The status is read again, and
    # the row stays locked until this transaction ends, before anything is decided or written
    # (BUG-822). It is the lock an UPDATE takes (key_share): the product links that a running
    # sync is inserting for the store are not waited for. The shop's lock comes first, then the
    # row, everywhere.
    # The error message as well: a health check can have found the old token refused meanwhile. The
    # session sends only what differs from what it has read, so the text would stay beside the new
    # token.
    try:
        await db.refresh(integration, attribute_names=["status", "error_message"], with_for_update={"key_share": True})
    except InvalidRequestError:
        logger.warning(
            "oauth_callback: integration %s was deleted while Shopify answered; nothing is stored", integration.id
        )
        return _not_connected(shop, state, *_OAUTH_FAILURE_DEFAULT)

    if not oauth_result.success:
        # oauth_result.error is only ever used as a key here: whatever a service put
        # into it, the stored and the returned text come from _OAUTH_FAILURES.
        reason, failure_message = _OAUTH_FAILURES.get(oauth_result.error, _OAUTH_FAILURE_DEFAULT)

        if brought_its_state:
            integration.oauth_state = None
        if already_held_a_token:
            # The failure is about this request's code (a replay's code was used up long
            # ago), not about the token the integration holds, which an earlier exchange
            # gave it: status, token and error message stay as they are, so an ACTIVE
            # integration stays ACTIVE (BUG-361). A revoked token is found by the health
            # poll (workers/tasks/sync_verification_tasks.py).
            logger.warning(
                "oauth_callback: code exchange failed for integration %s (%s); it keeps the token it holds",
                integration.id,
                reason,
            )
        else:
            logger.warning("oauth_callback: code exchange failed for integration %s (%s)", integration.id, reason)
            # Not a PAUSED one: its merchant paused syncs and price pushes, and a connection
            # that failed is no request to resume them (BUG-821). It gets the message.
            if integration.status != IntegrationStatus.PAUSED:
                integration.status = IntegrationStatus.ERROR
            integration.error_message = failure_message
        # Written even when nothing else changes (the integration keeps its token, or failed with
        # the same message before): it is the only trace of this attempt, and the loop guard of
        # the start route goes by it (shopify_install.py, _an_attempt_just_ended).
        integration.updated_at = datetime.now(UTC)
        db.add(integration)
        await db.commit()
        return _not_connected(shop, state, reason, failure_message)

    # An integration a user owns, unless it holds the shop's link and the newest pair: one
    # a user started and that has never held a token (typing the shop's name into
    # /oauth/init is all it takes), one its owner disconnected, one whose pair another
    # account's later connection retired. The token is theirs only if the browser that
    # completed OAuth is signed in as them. Nothing has been written to the integration yet.
    #
    # An integration nobody owns, when a token already waits in it for a claim: the app
    # opened again before anyone claimed it. Nothing is connected yet, so this ends on the
    # claim page too (or in the admin, where the app is offered that claim), not on "connected".
    if integration.user_id is None:
        keep_for_a_claim = already_held_a_token
    else:
        keep_for_a_claim = not await _may_have_the_token(request, db, integration, shop)
    if keep_for_a_claim:
        return await _keep_token_for_a_claim(
            db, integration, oauth_result, shop=shop, started_by_shopify=_started_by_shopify(state)
        )

    # OAuth succeeded — store token and activate
    # Access token, refresh token and expiry in one write: a reconnect never keeps the
    # refresh token of the token it replaces (token_manager.store_token_pair).
    store_token_pair(integration, oauth_result)
    if oauth_result.scope:
        integration.scopes = oauth_result.scope.split(",")

    if integration.user_id is None:
        integration.status = IntegrationStatus.DISCONNECTED  # until it is claimed
    elif integration.status != IntegrationStatus.PAUSED:
        # A PAUSED integration stays PAUSED: its merchant paused syncs and price pushes, and
        # opening the app is no request to resume them (BUG-807 review). Whether or not it
        # held a token (BUG-821): since BUG-811 the token migration takes the token of a
        # paused one out of use (b"revoked") when another account's connection holds the
        # shop's newer pair, and reconnecting it set it ACTIVE.
        integration.status = IntegrationStatus.ACTIVE
    integration.oauth_state = None
    integration.error_message = None
    integration.updated_at = datetime.now(UTC)

    db.add(integration)
    await delete_superseded_unowned_integrations(db, shop, keep=integration)
    await db.commit()

    logger.info(
        f"OAuth successful for integration {integration.id} "
        f"({integration.platform.value}) user_id={integration.user_id}"
    )

    # Not for an integration nobody owns: it gets them once it is claimed.
    await WebhookRegistrationService(db).register_if_active(integration)

    # =========================================================================
    # REDIRECT LOGIC — chosen by who started the flow (see the docstring), never by `host`
    # =========================================================================

    if _started_by_shopify(state) and (into_the_admin := _back_into_the_admin(shop)) is not None:
        # Path 1: Shopify started the flow (an install, the app opened from the admin):
        # back into the app inside the merchant's admin. An integration nobody owns is
        # claimed there (the exchange names it); until 2026-12-21 a browser that Shopify
        # sent `host` ended on "connected" with nothing connected.
        logger.info(
            "oauth_callback: Path 1 (back into the Shopify admin) for integration %s user_id=%s",
            integration.id,
            integration.user_id,
        )
        return into_the_admin

    if integration.user_id is not None:
        # Path 2: Direct install, merchant was already logged in — fully linked
        logger.info(
            f"oauth_callback: Path 2 (direct+authenticated) for integration "
            f"{integration.id} user_id={integration.user_id}"
        )
        success_url = (
            f"{settings.FRONTEND_URL}/integrations"
            f"?connected=true&integration_id={integration.id}"
            f"&platform={integration.platform.value}"
        )

    else:
        # Path 3: Direct install, merchant was NOT logged in — needs to claim.
        # The frontend /integrations/claim page (after the login) shows the shop
        # and claims it once the merchant confirms (see preview_claim).
        logger.info(
            f"oauth_callback: Path 3 (direct+anonymous) for integration {integration.id} — redirecting to claim flow"
        )
        claim_path = f"/integrations/claim?integration_id={integration.id}&platform={integration.platform.value}"
        success_url = f"{settings.FRONTEND_URL}/login?redirect={quote(claim_path)}"

    return RedirectResponse(url=success_url, status_code=status.HTTP_302_FOUND)


@router.post("/woocommerce/connect", response_model=IntegrationResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def connect_woocommerce(
    request: Request,
    data: WooCommerceConnectRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_user_and_release_connection),  # the store's address is looked up first
):
    """
    Connect a WooCommerce store using API keys.

    The merchant's integration of the store, however its address was spelled, gets the new
    keys and the address as sent (the keys were just checked there); otherwise a new one is
    made (BUG-621, see _woocommerce_integration_of_the_store).

    Which one that is, is decided after the store has checked the keys, not before (2026-12-23,
    BUG-822): a pause or a deletion that came in meanwhile holds. Two of these requests at once
    make one integration: the second waits for the first, then finds the store connected.
    """
    await _refuse_unusable_woocommerce_url(data.store_url)
    # A store that is connected already is refused before its keys are sent anywhere.
    await _woocommerce_integration_to_connect(db, current_user.id, data.store_url)

    service = WooCommerceService()
    credentials = f"{data.consumer_key}:{data.consumer_secret}"

    await db.commit()  # the connection goes back to the pool while the store answers (BUG-726)
    is_valid = await service.verify_credentials(
        store_url=data.store_url,
        access_token=credentials,
    )

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid API credentials. Please verify your consumer key and secret.",
        )
    if not await service.may_write(data.store_url, credentials):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=ERROR_KEYS_CANNOT_WRITE)

    # Not before the store has answered: no other request waits for it. The advisory lock is for
    # a store that has no integration yet, where there is no row to lock.
    lock_key = _woocommerce_lock_key(current_user.id, data.store_url)
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    if not await account_is_open(db, current_user.id):  # closed while the store checked the keys
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inactive user")
    existing = await _woocommerce_integration_to_connect(db, current_user.id, data.store_url, lock=True)

    if existing:
        existing.access_token_encrypted = encrypt_token(credentials)
        existing.store_url = data.store_url  # where the keys were checked, and where requests go
        # Not a PAUSED one: only the merchant ends a pause (PATCH /integrations/{id} with a
        # status). New keys end an error or a disconnection, never a pause (BUG-821's rule).
        if existing.status != IntegrationStatus.PAUSED:
            existing.status = IntegrationStatus.ACTIVE
        existing.error_message = None
        existing.store_name = data.store_name
        existing.updated_at = datetime.now(UTC)
        db.add(existing)
        integration = existing
    else:
        integration = Integration(
            user_id=current_user.id,
            platform=EcommercePlatform.WOOCOMMERCE,
            store_url=data.store_url,
            store_name=data.store_name,
            status=IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt_token(credentials),
            scopes=["read_products", "write_products"],
        )
        db.add(integration)

    await db.commit()
    await db.refresh(integration)

    logger.info(f"WooCommerce connected for user {current_user.id}: {data.store_url}")

    await WebhookRegistrationService(db).register_if_active(integration)

    return IntegrationResponse.model_validate(integration)


@router.get("/{integration_id}/claim")
async def preview_claim(
    integration_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    What a claim of this integration would do, for the claim page to show before the
    merchant confirms it: the platform and the shop, as stored here, and the signed-in
    account they would be attached to. Nothing is read from the request but the id, and
    nothing is written.

    SECURITY (2026-12-01): the claim page used to POST the claim as soon as it loaded. A
    link to it with the id of an integration of someone else's shop (an install of their
    own shop completed while signed out, or a callback of their shop opened in the
    victim's browser) attached that shop to whoever was signed in, ACTIVE and with its
    webhooks. The Origin rule cannot stop it: the request comes from the frontend itself.
    The page now asks first, naming the shop this route answers with, never a value from
    the link.

    The same conditions as claim_integration(): an integration nobody owns that holds a
    token. Anything else (owned, waiting for a token, revoked by an uninstall, unknown)
    answers the same 404, so ids cannot be told apart. So does one whose shop cannot be
    named (no store address stored): a confirmation must name what it attaches.
    """
    integration = await _unowned_integration(db, integration_id)
    shop = _shop_of(integration) if integration is not None else ""
    if integration is None or not holds_token(integration) or not shop:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Integration not found or already claimed",
        )
    return {
        "integration_id": str(integration.id),
        "platform": integration.platform.value,
        "shop_domain": shop,
        "account_email": current_user.email,
    }


@router.post("/{integration_id}/claim")
async def claim_integration(
    integration_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Attach an orphaned integration (user_id=None) to the authenticated user.

    Called after App Store installs where the merchant was not logged in
    during the OAuth flow. The login page redirects here after auth.

    FIXED (2026-03-21): Removed the status == ACTIVE requirement. Previously,
    if any background job (health check, Celery beat) or UI action changed
    the integration status between OAuth completion and the merchant completing
    the claim flow, claim would return 404 and the integration would remain
    permanently orphaned with no way to recover without manual DB intervention.

    Now: claim works for any orphaned integration (user_id=None) that has a
    real token (not the b"pending" placeholder). Status is set to ACTIVE
    on claim — the token was already validated during OAuth, so there's no
    reason to leave the integration in DISCONNECTED state. A claim into the
    claimer's own integration leaves a PAUSED one PAUSED (BUG-821).

    SECURITY (2026-11-30): the id of an unowned integration is sent only to the browser
    that completed OAuth for it (the callback's redirect), which is what makes it safe
    to hand the token to whoever signs in there. If the claimer already has an
    integration for the same shop (the one they started with /oauth/init, when the
    callback could not see their session, or an older connection), the token goes into
    that integration, which keeps its id, product links and settings, and the unowned
    one is deleted instead of becoming a duplicate. Either way the shop's webhooks are
    then registered for the claimed integration, best effort, as the callback does.

    SECURITY (2026-12-01): the claim page shows what GET /{id}/claim (preview_claim)
    answers and sends this request only when the merchant confirms it.

    FIXED (2026-12-21, BUG-807 review): the claim takes the shop's lock and reads the
    integration again under it. When the app was opened in another window at the same
    moment, the callback retired the pair this claim was copying, and wrote to the
    integration this claim was deleting. Now one waits for the other, and an integration the
    callback has replaced is the 404 below.
    """
    integration = await _unowned_integration(db, integration_id)
    if integration is not None:
        await _take_the_lock_of_its_shop(db, integration)
        integration = await _unowned_integration(db, integration_id)

    if not integration:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Integration not found or already claimed",
        )

    # Reject stubs that never completed OAuth — no real token stored yet: b"pending"
    # (init_oauth, the callback stub) and b"revoked" (app/uninstalled).
    if not holds_token(integration):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth for this integration did not complete. Please reconnect.",
        )

    own = await _own_integration_for_the_same_shop(db, current_user.id, integration)
    if own is not None:
        # The claimed pair goes in unless the claimer's integration holds a newer one: the
        # app was opened again after this token was kept for a claim, that exchange gave
        # the newer pair to the claimer's integration, and it retired this one (BUG-807
        # review). The claim still links the claimer's integration.
        if not holds_newer_pair(own, integration):
            own.access_token_encrypted = integration.access_token_encrypted
            own.refresh_token_encrypted = integration.refresh_token_encrypted
            own.token_expires_at = integration.token_expires_at
            own.scopes = integration.scopes
        # A PAUSED one stays PAUSED: the claim is no request to resume its syncs and price
        # pushes, as a connection is none in the callback (BUG-821).
        if own.status != IntegrationStatus.PAUSED:
            own.status = IntegrationStatus.ACTIVE
        own.error_message = None
        own.oauth_state = None
        own.updated_at = datetime.now(UTC)
        db.add(own)
        await _delete_unowned_integration(db, integration)
        await db.commit()

        logger.info(f"Integration {integration_id} claimed by user {current_user.id} into their integration {own.id}")
        await WebhookRegistrationService(db).register_if_active(own)

        return {
            "ok": True,
            "integration_id": str(own.id),
            "status": own.status.value,
        }

    integration.user_id = current_user.id
    integration.status = IntegrationStatus.ACTIVE
    integration.error_message = None
    integration.updated_at = datetime.now(UTC)
    db.add(integration)
    await db.commit()

    logger.info(f"Integration {integration_id} claimed and activated by user {current_user.id}")
    await WebhookRegistrationService(db).register_if_active(integration)

    return {
        "ok": True,
        "integration_id": str(integration.id),
        "status": integration.status.value,
    }

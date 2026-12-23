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
FastAPI reads as JSON, needs no CORS preflight). Now such a request must come from one of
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
    merchant's integration (_delete_superseded_unowned_integrations).
  - The claim takes the shop's lock: a callback running at the same moment replaced the
    pair the claim was copying.
  - The claim puts the token into the claimer's integration that links the shop, or did,
    before one that never got a token: the product links hang on the former.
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
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.deps import get_current_user, oauth2_scheme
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
from services.integration.http_client import StoreUrlNotAllowedError, ensure_request_allowed
from services.integration.schemas import OAuthResult
from services.integration.shop_integrations import shopify_integrations_of_shop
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
from services.integration.token_manager import shop_lock_key, store_token_pair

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


async def _keep_token_for_a_claim(
    db: AsyncSession,
    continued: Integration,
    oauth_result: OAuthResult,
    *,
    shop: str,
    host: str | None,
) -> RedirectResponse:
    """
    Store a newly exchanged token in a new integration that nobody owns, and send the
    browser that completed OAuth to the claim page with that integration's id.

    For an integration a user owns that may not have the token without that user's
    signed-in browser (see _may_have_the_token_without_a_session), when the browser
    completing OAuth is not signed in as that user. Mostly one that a user started (POST
    /oauth/init, possibly continued by the install route) and that has never held a
    token: typing a shop's name into /oauth/init proves nothing about the shop, so the
    token must not go to that user. Also one its owner disconnected, and one whose pair
    another account's later connection retired: these keep the token they hold and their
    status. The person who completed OAuth with
    Shopify claims it after signing in (POST /{id}/claim); claim_integration() puts the
    token into the claimer's own integration for the shop if there is one, so a merchant
    whose browser did not send the session cookie here still ends up with the integration
    they started. That integration keeps everything but its state, which is used up.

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
    await _delete_superseded_unowned_integrations(db, shop_host, keep=unclaimed)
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
    query = {"integration_id": str(unclaimed.id), "platform": EcommercePlatform.SHOPIFY.value}
    if host:
        query.update(shop=shop, host=host)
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


async def _register_webhooks_after_claim(db: AsyncSession, integration_id: UUID) -> None:
    """
    Register the shop's webhooks for a claimed integration, best effort, as the callback
    does for an integration it links directly. The claim stands whatever happens here.

    A connection completed through the claim page had none: the callback registers
    nothing for a token it keeps for a claim, and nothing for an integration nobody owns
    (only an ACTIVE integration gets webhooks, and an unowned one is DISCONNECTED).
    """
    try:
        results = await WebhookRegistrationService(db).register_webhooks(integration_id)
    except Exception as exc:
        logger.warning(
            "claim_integration: registering webhooks failed for integration %s (%s)",
            integration_id,
            type(exc).__name__,
        )
        return
    logger.info(
        "claim_integration: registered %d webhooks for integration %s",
        sum(1 for result in results if result.success),
        integration_id,
    )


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


async def _delete_superseded_unowned_integrations(db: AsyncSession, shop_host: str, *, keep: Integration) -> None:
    """
    Delete the shop's integrations that nobody owns and that hold a token, except `keep`:
    called when a code exchange has just given `keep` the shop's new pair, under the shop's
    lock and in the transaction that stores it.

    Shopify keeps one current pair per app and shop, so that exchange retired the tokens
    these waited with. Left in place, one was added each time the app was opened while
    another account's connection was in the way, and confirming the claim page of an earlier
    opening put a retired pair into the merchant's integration (BUG-807 review).

    Integrations a user owns are never touched, and neither are those without a token: an
    install that has not been completed yet.
    """
    for row in await shopify_integrations_of_shop(db, shop_host):
        if row.user_id is None and row.id != keep.id and holds_token(row):
            await _delete_unowned_integration(db, row)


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
    # A Shopify store_url was checked by OAuthInitRequest (it has to be a shop). The store
    # is its shop host, however the address was typed (BUG-807).
    shop_host = None
    if data.platform == EcommercePlatform.SHOPIFY:
        try:
            shop_host = normalize_shop_domain(data.store_url)
        except InvalidShopDomainError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_NOT_A_SHOP_DOMAIN) from exc
    if data.platform == EcommercePlatform.WOOCOMMERCE:
        await _refuse_unusable_woocommerce_url(data.store_url)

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
    OAuth callback — three install paths:

    1. Embedded App Store install (host param present):
       → integrations page with connected=true

    2. Direct install URL, merchant was logged in (user_id set, no host):
       → /integrations?connected=true (integration is fully linked)

    3. Direct install URL, merchant was NOT logged in (user_id=None, no host):
       → /login?redirect=/integrations/claim?integration_id=xxx
       Frontend login page redirects after auth, claim page links the integration.

    The route has no login: all three paths arrive as a browser redirect from Shopify,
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
    (BUG-821). Either way only the state this callback brought is used up; a callback
    without a state leaves the state of a connection in progress where it is.

    A signed request proves the token comes from the shop, not which of our accounts may
    have it. An integration a user owns gets the token without that user's session only
    when it holds the shop's link and the newest pair: it holds a token, is not
    DISCONNECTED, and no other account's integration of the shop holds a pair as new (the
    app opened again, a reinstall: see _may_have_the_token_without_a_session). Any other
    one gets it only if this browser is signed in as its owner: one a user started that
    has never held a token (anyone signed in can start one for any shop name), one its
    owner disconnected, one whose pair another account's later connection retired.
    Otherwise the token is kept for a claim: a new integration nobody owns, and a redirect
    to /integrations/claim?integration_id=... instead of the three paths above (see
    _keep_token_for_a_claim). So it is for an integration nobody owns that holds a token:
    the app opened again before the claim. A first install is continued as before. A PAUSED
    integration stays PAUSED, whether or not it held a token: a new token does not resume
    its syncs and price pushes (BUG-821).

    A completed exchange retires every other token of the shop. The shop's other
    integrations that nobody owns and that hold one are deleted with it
    (_delete_superseded_unowned_integrations).

    The integration a state names must be a Shopify integration of the signed shop;
    anything else is refused (400) before anything is written or sent.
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

    integration = None

    # Serialize concurrent callbacks for the same shop to prevent duplicate stubs
    lock_key = crc32(f"shopify:{shop}".encode()) & 0x7FFFFFFF
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})

    # 1. Try state match first (most reliable — set by init_oauth)
    if state:
        stmt = select(Integration).where(Integration.oauth_state == state)
        result = await db.execute(stmt)
        integration = result.scalars().first()

    # 2. Fall back to shop URL lookup ONLY for App Store installs (no state param).
    #    If a state was provided but didn't match, that's suspicious — reject it.
    if not integration and shop:
        if state:
            # State was provided but didn't match any integration — CSRF attempt
            logger.warning(
                f"oauth_callback: state parameter provided but not found in DB. "
                f"shop={shop} state={state} — possible CSRF attempt"
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid OAuth state parameter",
            )
        # No state at all — App Store install path (Shopify doesn't send state).
        # Several integrations can name the shop, however their address was typed
        # (BUG-807); the same choice as the install route's.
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
            f"oauth_callback: no existing integration found for shop={shop} "
            f"state={state} — creating stub (App Store install path)"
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

    # Whether an earlier code exchange already gave this integration a token. Taken
    # before anything below changes the integration.
    already_held_a_token = holds_token(integration)
    # Whether this callback continues the integration's own state (it was found by it).
    # The exchange uses that state up whatever its outcome. A callback without a state
    # uses up none: the integration's state may belong to a connection still in progress.
    brought_its_state = state is not None and integration.oauth_state == state

    service = get_ecommerce_service(integration.platform)
    redirect_uri = f"{settings.BACKEND_URL}/api/v1/integrations/oauth/callback"

    oauth_result = await service.exchange_oauth_code(
        store_url=integration.store_url,
        code=code,
        redirect_uri=redirect_uri,
    )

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
        db.add(integration)
        await db.commit()

        error_query = urlencode(
            {
                "error": "oauth_failed",
                "message": failure_message,
                "reason": reason,
                "platform": integration.platform.value,
            },
            quote_via=quote,
        )
        error_url = f"{settings.FRONTEND_URL}/integrations?{error_query}"
        return RedirectResponse(url=error_url, status_code=status.HTTP_302_FOUND)

    # An integration a user owns, unless it holds the shop's link and the newest pair: one
    # a user started and that has never held a token (typing the shop's name into
    # /oauth/init is all it takes), one its owner disconnected, one whose pair another
    # account's later connection retired. The token is theirs only if the browser that
    # completed OAuth is signed in as them. Nothing has been written to the integration yet.
    #
    # An integration nobody owns, when a token already waits in it for a claim: the app
    # opened again before anyone claimed it. Nothing is connected yet, so this ends on the
    # claim page too, not on "connected".
    if integration.user_id is None:
        keep_for_a_claim = already_held_a_token
    else:
        keep_for_a_claim = (
            not await _may_have_the_token_without_a_session(db, integration, shop)
            and await _signed_in_user_id(request, db) != integration.user_id
        )
    if keep_for_a_claim:
        return await _keep_token_for_a_claim(db, integration, oauth_result, shop=shop, host=host)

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
    await _delete_superseded_unowned_integrations(db, shop, keep=integration)
    await db.commit()

    logger.info(
        f"OAuth successful for integration {integration.id} "
        f"({integration.platform.value}) user_id={integration.user_id}"
    )

    # Register webhooks (non-blocking)
    try:
        webhook_service = WebhookRegistrationService(db)
        results = await webhook_service.register_webhooks(integration.id)
        success_count = sum(1 for r in results if r.success)
        logger.info(f"Registered {success_count} webhooks for integration {integration.id}")
    except Exception as e:
        logger.warning(f"Auto webhook registration failed: {e}")

    # =========================================================================
    # REDIRECT LOGIC — covers all three install paths
    # =========================================================================

    if host:
        # Path 1: Embedded App Store install — redirect to integrations page
        logger.info(f"oauth_callback: Path 1 (embedded) for integration {integration.id} user_id={integration.user_id}")
        # urlencode: `host` is whatever Shopify sent (base64), so it is escaped rather
        # than pasted into the URL, where a "&" or "#" in it would add or cut parameters.
        success_query = urlencode(
            {
                "shop": shop,
                "host": host,
                "connected": "true",
                "integration_id": str(integration.id),
                "platform": integration.platform.value,
            },
            quote_via=quote,
        )
        success_url = f"{settings.FRONTEND_URL}/integrations?{success_query}"

    elif integration.user_id is not None:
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
    current_user: User = Depends(get_current_user),
):
    """Connect a WooCommerce store using API keys."""
    await _refuse_unusable_woocommerce_url(data.store_url)

    stmt = select(Integration).where(
        Integration.user_id == current_user.id,
        Integration.platform == EcommercePlatform.WOOCOMMERCE,
        Integration.store_url == data.store_url,
    )
    result = await db.execute(stmt)
    existing = result.scalars().first()

    if existing and existing.status == IntegrationStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This store is already connected",
        )

    service = WooCommerceService()
    credentials = f"{data.consumer_key}:{data.consumer_secret}"

    is_valid = await service.verify_credentials(
        store_url=data.store_url,
        access_token=credentials,
    )

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid API credentials. Please verify your consumer key and secret.",
        )

    if existing:
        existing.access_token_encrypted = encrypt_token(credentials)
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

    try:
        webhook_service = WebhookRegistrationService(db)
        results = await webhook_service.register_webhooks(integration.id)
        success_count = sum(1 for r in results if r.success)
        logger.info(f"Registered {success_count} webhooks for integration {integration.id}")
    except Exception as e:
        logger.warning(f"Auto webhook registration failed: {e}")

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
    # (init_oauth, the install route, the callback stub) and b"revoked" (app/uninstalled).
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
        await _register_webhooks_after_claim(db, own.id)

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
    await _register_webhooks_after_claim(db, integration.id)

    return {
        "ok": True,
        "integration_id": str(integration.id),
        "status": integration.status.value,
    }

# backend/api/v1/routes/integrations/shopify_billing_webhooks.py
"""
Shopify Billing Webhooks

Handles Shopify-initiated subscription state changes.

Without this handler, a Shopify-side cancellation (payment failure,
merchant cancels from Shopify Admin, app uninstall) never reaches our
backend — the local Subscription record stays 'active' on a paid tier
indefinitely.

Topics handled:
  - app/subscriptions_update  → sync the status of the subscription it names to local DB
  - app/uninstalled           → revoke the shop's tokens, downgrade the shop's own payer

Registration:
  APP_SUBSCRIPTIONS_UPDATE and APP_UNINSTALLED are in ShopifyService.WEBHOOK_TOPICS_GQL and
  are registered at these routes for each connected shop
  (services/integration/shopify_webhooks.py:APP_TOPIC_PATHS). Until 2026-12-01 they were
  registered at /api/v1/webhooks/shopify/{integration_id}, which handles products only, and
  these handlers never ran. shopify.app.toml declares no app-level subscription.

Verification:
  Uses the same _verify_webhook() pattern as shopify_gdpr.py —
  HMAC-SHA256 with SHOPIFY_CLIENT_SECRET, must return 200 within 5s.

SECURITY (2026-11-30): both webhooks act only on integrations of the shop that hold an
access token. They used to act on whichever integration of the shop the database returned
first. Anyone signed in can create an integration for any shop name (POST /oauth/init:
it never receives a token, but it exists), so a merchant's uninstall could revoke that
row and downgrade its owner instead of the merchant, and a subscription update could
activate a pending subscription of that account. Shops are matched in every stored
spelling of their name, as GDPR shop/redact matches them. The signature is compared as
bytes: a non-ASCII X-Shopify-Hmac-Sha256 header was a 500 instead of a 401.

SECURITY (2026-12-01): an account can hold a token of a shop that does not pay for its plan
(a claim attaches another shop to the claimer's account). That shop's cancellation or
uninstall downgraded the account. Now app_subscriptions/update acts only on the account whose
subscription it is (Subscription.shopify_charge_id = the payload's AppSubscription id), and
app/uninstalled downgrades an account only when its plan can only be billed through that shop
(see handle_app_uninstalled): the account has no integration of another shop that holds or
once held a token. app/uninstalled takes the shop from the signed body.
"""

import json
import logging
import re
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import and_, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from db.session import get_session
from models.integration import EcommercePlatform, Integration, IntegrationStatus
from models.subscription import Subscription, SubscriptionStatus
from services.integration.shopify_auth import (
    InvalidShopDomainError,
    holds_token,
    normalize_shop_domain,
)
from services.integration.shopify_service import ShopifyService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/shopify/billing", tags=["shopify-billing-webhooks"])


# =============================================================================
# HMAC Verification (same pattern as shopify_gdpr.py)
# =============================================================================


def _verify_shopify_hmac(payload: bytes, hmac_header: str, secret: str) -> bool:
    """
    Verify Shopify webhook HMAC-SHA256 signature: base64 HMAC-SHA256 of the body.

    ShopifyService's check, which compares the digests as bytes and is False for any
    header that is not the right signature. Comparing str values raised TypeError for a
    header with non-ASCII characters, which made the webhook answer 500 instead of 401.
    """
    if not hmac_header or not secret:
        return False
    return ShopifyService().verify_webhook_signature(payload, hmac_header, secret)


async def _verify_webhook(request: Request, hmac_sha256: str | None) -> bytes:
    """Read body and verify HMAC. Raises 401 on failure."""
    body = await request.body()

    secret = settings.SHOPIFY_CLIENT_SECRET
    if not secret:
        logger.error("SHOPIFY_CLIENT_SECRET not configured — cannot verify billing webhook")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook verification not configured",
        )

    if not hmac_sha256:
        logger.warning(f"Missing HMAC header on billing webhook from {request.client.host}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing HMAC signature",
        )

    if not _verify_shopify_hmac(body, hmac_sha256, secret):
        logger.warning(f"Invalid HMAC on billing webhook from {request.client.host}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid HMAC signature",
        )

    return body


# =============================================================================
# HELPERS
# =============================================================================


def _is_shop(store_url: str, shop_host: str) -> bool:
    try:
        return normalize_shop_domain(store_url) == shop_host
    except InvalidShopDomainError:
        return False


def _shop_host(shop_domain: object) -> str | None:
    try:
        return normalize_shop_domain(shop_domain)
    except InvalidShopDomainError:
        return None


async def _integrations_holding_a_token(
    db: AsyncSession, shop_domain: str | None, *, or_taken_out_of_use: bool = False
) -> list[Integration]:
    """
    The shop's Shopify integrations that hold an access token, whatever their status.
    Integrations of the shop that never received a token (anyone signed in can create one
    by typing the shop's name into POST /oauth/init) are left out, and so are those whose
    token the uninstall webhook already revoked. With or_taken_out_of_use, also those whose
    token the token migration took out of use (_taken_out_of_use).

    store_url holds the shop as it was entered: the host for App Store installs, what the
    merchant typed for connections started in the app ("my-store",
    "https://my-store.myshopify.com", ...). They are compared as shop hosts.
    """
    shop_host = _shop_host(shop_domain)
    if shop_host is None:
        return []
    # Every accepted spelling, lower-cased and without surrounding spaces, starts with the
    # store name, after http:// or https:// or nothing. The name is only [a-z0-9-], so
    # these are safe LIKE patterns. They narrow the rows read; _is_shop decides. Anchored at
    # the start: "%<name>%" read every Shopify integration for a name that is part of
    # "https://" or ".myshopify.com" ("shop", "my", "http"), all normalised here while
    # Shopify waits for the answer. The bare pattern leaves out addresses that start with a
    # scheme, which the two others cover: for a name that begins "http://" or "https://"
    # (h, ht, htt, http, https) it matched every address stored with a scheme.
    store_name = shop_host.removesuffix(".myshopify.com")
    stored = func.lower(func.trim(Integration.store_url))
    bare = and_(stored.like(f"{store_name}%"), ~stored.like("http://%"), ~stored.like("https://%"))
    stmt = select(Integration).where(
        Integration.platform == EcommercePlatform.SHOPIFY,
        or_(bare, stored.like(f"http://{store_name}%"), stored.like(f"https://{store_name}%")),
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [
        row
        for row in rows
        if _is_shop(row.store_url, shop_host) and (holds_token(row) or (or_taken_out_of_use and _taken_out_of_use(row)))
    ]


def _stored_token(integration: Integration) -> object:
    token = integration.access_token_encrypted
    if isinstance(token, str):
        return token.encode()
    if isinstance(token, bytearray | memoryview):
        return bytes(token)
    return token


def _taken_out_of_use(integration: Integration) -> bool:
    """
    True for an account's integration whose token the hourly token migration took out of
    use because another account holds a newer pair of the shop (FIXED 2026-12-21, BUG-811:
    token_manager.migrate_integration_token, "superseded"): b"revoked" on an integration
    that is not DISCONNECTED (the uninstall writes b"revoked" with DISCONNECTED). That
    account may still pay through the shop, so an uninstall decides its plan as it does for
    an integration that holds a token.
    """
    return (
        integration.user_id is not None
        and integration.status != IntegrationStatus.DISCONNECTED
        and _stored_token(integration) == b"revoked"
    )


# The payload's app_subscription.admin_graphql_api_id: gid://shopify/AppSubscription/<number>.
_APP_SUBSCRIPTION_ID = re.compile(r"(?:gid://shopify/AppSubscription/)?([0-9]+)")


async def _subscriptions_billed_as(db: AsyncSession, app_subscription_id: object) -> list[Subscription]:
    """
    The local subscriptions of the Shopify AppSubscription with this id: those whose
    shopify_charge_id is that id. It is stored as the GID
    (services/integration/shopify_billing.py, verify_subscription, once Shopify reports the
    charge ACTIVE on the shop of an integration the account owns); a bare number is matched
    as well. Nothing for a value that is not an AppSubscription id.
    """
    if not isinstance(app_subscription_id, str):
        return []
    match = _APP_SUBSCRIPTION_ID.fullmatch(app_subscription_id.strip())
    if match is None:
        return []
    number = match.group(1)
    charge_ids = [f"gid://shopify/AppSubscription/{number}", number]
    result = await db.execute(select(Subscription).where(Subscription.shopify_charge_id.in_(charge_ids)))
    return list(result.scalars().all())


def _held_a_token(integration: Integration) -> bool:
    """
    True for an integration that holds an access token or held one, False for one that never
    completed OAuth.

    A completed code exchange records the scopes Shopify granted (the callback, and a claim,
    which copies them), and neither a reconnect (/oauth/init keeps a token until the new one
    arrives, and puts the b"pending" placeholder in place of b"revoked") nor an uninstall
    (b"revoked", written only over a token) removes them. A row that never completed OAuth
    has neither: anyone signed in creates one for any shop name by typing it into POST
    /oauth/init.
    """
    return holds_token(integration) or _stored_token(integration) == b"revoked" or bool(integration.scopes)


async def _plan_billed_through_this_shop_alone(db: AsyncSession, user_id, shop_host: str) -> Subscription | None:
    """
    The account's subscription if an uninstall of this shop ends it, None otherwise.

    The subscription row records which AppSubscription pays for the plan, not which shop it
    is on. A shop's uninstall therefore ends the plan only of an account whose plan Shopify
    bills (shopify_charge_id set) and that has no Shopify integration of any other shop that
    holds or once held a token: then the charge can only be on this shop. Any other account
    is left to the exact app_subscriptions/update (CANCELLED) for its own AppSubscription.

    Only such integrations count because only they can have paid: /verify checks a charge
    with the token of one of the account's ACTIVE Shopify integrations
    (services/integration/shopify_billing.py). An integration of another shop that never
    completed OAuth does not count (until 2026-12-01 every one did): a shop name typed into
    /oauth/init, even mistyped, kept a plan that the uninstalled shop alone paid for.
    """
    result = await db.execute(select(Subscription).where(Subscription.user_id == user_id))
    subscription = result.scalar_one_or_none()
    if subscription is None or not subscription.shopify_charge_id:
        logger.info(f"app/uninstalled: the plan of user {user_id} is not billed by Shopify; not changed")
        return None
    result = await db.execute(
        select(Integration).where(
            Integration.user_id == user_id,
            Integration.platform == EcommercePlatform.SHOPIFY,
        )
    )
    if any(not _is_shop(row.store_url, shop_host) and _held_a_token(row) for row in result.scalars().all()):
        logger.info(
            f"app/uninstalled: user {user_id} is connected to another Shopify shop as well; "
            "their plan is left to app_subscriptions/update"
        )
        return None
    return subscription


def _downgrade(subscription: Subscription, now: datetime) -> None:
    """The local subscription back to free, its Shopify charge forgotten."""
    subscription.tier = "free"
    subscription.status = "active"
    subscription.monthly_price = "0.00"
    subscription.shopify_charge_id = None
    subscription.shopify_plan_name = None
    subscription.cancelled_at = now
    subscription.updated_at = now


# =============================================================================
# WEBHOOK: app/subscriptions_update
# =============================================================================


@router.post("/webhook/subscriptions-update", status_code=200)
async def handle_subscription_update(
    request: Request,
    db: AsyncSession = Depends(get_session),
    x_shopify_hmac_sha256: str | None = Header(None, alias="X-Shopify-Hmac-Sha256"),
    x_shopify_shop_domain: str | None = Header(None, alias="X-Shopify-Shop-Domain"),
):
    """
    Handle APP_SUBSCRIPTIONS_UPDATE webhook from Shopify.

    Fired when a subscription status changes on Shopify's side:
      - ACTIVE      → merchant approved a new subscription
      - CANCELLED   → merchant cancelled from Shopify Admin
      - DECLINED    → payment failed or charge rejected
      - EXPIRED     → trial ended without approval
      - FROZEN      → store payment on hold (Shopify paused the store)
      - PENDING     → charge created, awaiting approval

    Shopify requires a 200 response within 5 seconds — all DB work
    must be fast. No external API calls here.

    Payload shape (relevant fields):
      {
        "app_subscription": {
          "admin_graphql_api_id": "gid://shopify/AppSubscription/123",
          "name": "Professional",
          "status": "CANCELLED",
          "admin_graphql_api_shop_id": "gid://shopify/Shop/456",
          "created_at": "...",
          "updated_at": "..."
        }
      }

    The update acts on the subscription it is about and on nothing else: the local
    subscription whose shopify_charge_id is admin_graphql_api_id (the signed body names it;
    the body names no shop domain, and X-Shopify-Shop-Domain, which the signature does not
    cover, is only logged). No subscription holds that id: nothing changes. That is also the
    case of the subscription a plan change replaced (CANCELLED after the new one was
    verified), and of a charge that was never approved (DECLINED, EXPIRED): they end no plan.
    Until 2026-12-01 the update went to the owner of the shop's most recently changed
    integration holding a token, so an account that held another shop's token was
    downgraded by that shop's cancellation.
    """
    body = await _verify_webhook(request, x_shopify_hmac_sha256)

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        logger.error("Invalid JSON in subscriptions_update webhook")
        # Still return 200 — Shopify will retry on non-2xx responses
        return {"status": "acknowledged", "message": "Invalid payload"}

    app_sub = payload.get("app_subscription") if isinstance(payload, dict) else None
    if not isinstance(app_sub, dict):
        logger.error("subscriptions_update webhook without an app_subscription object")
        return {"status": "acknowledged", "message": "Invalid payload"}
    app_subscription_id = app_sub.get("admin_graphql_api_id")
    new_status = str(app_sub.get("status") or "").upper()
    plan_name = app_sub.get("name", "")

    logger.info(
        f"Billing webhook: subscriptions_update shop={x_shopify_shop_domain} status={new_status} plan={plan_name} subscription_id={app_subscription_id}"
    )

    subscriptions = await _subscriptions_billed_as(db, app_subscription_id)
    if not subscriptions:
        logger.warning(
            f"subscriptions_update: no account's plan is billed as {app_subscription_id} "
            f"(shop={x_shopify_shop_domain}); nothing changed"
        )
        return {"status": "acknowledged", "message": "Subscription not found"}

    now = datetime.now(UTC)
    for subscription in subscriptions:
        user_id = subscription.user_id

        # ── Statuses that mean billing is active ──────────────────────────
        if new_status == "ACTIVE":
            # The subscription holds this charge, so /verify activated it; this brings
            # back one that was marked otherwise since (FROZEN).
            if subscription.status != "active":
                subscription.status = "active"
                subscription.updated_at = now
                logger.info(f"Billing webhook: re-activated subscription for user {user_id}")

        # ── Statuses that mean billing ended ─────────────────────────────
        elif new_status in ("CANCELLED", "DECLINED", "EXPIRED"):
            _downgrade(subscription, now)
            logger.info(
                f"Billing webhook: downgraded user {user_id} to free "
                f"(Shopify status={new_status}, shop={x_shopify_shop_domain})"
            )

        # ── FROZEN — store's own billing is paused by Shopify ─────────────
        elif new_status == "FROZEN":
            # Store is frozen — don't downgrade yet, but mark it (SubscriptionStatus.FROZEN).
            # Nothing reads "frozen" itself: SubscriptionService.get_user_subscription looks
            # up active subscriptions only, so while frozen the account reads as the free
            # plan. Shopify sends ACTIVE (re-activated above) or CANCELLED when resolved.
            subscription.status = SubscriptionStatus.FROZEN
            subscription.updated_at = now
            logger.info(f"Billing webhook: subscription frozen for user {user_id} (shop={x_shopify_shop_domain})")

        # ── PENDING — charge created, waiting for approval ────────────────
        # No local action needed — /subscribe already set pending state.
        else:
            logger.info(f"Billing webhook: unhandled status {new_status} for user {user_id} — no action")

    await db.commit()

    return {"status": "acknowledged"}


# =============================================================================
# WEBHOOK: app/uninstalled
# =============================================================================


@router.post("/webhook/app-uninstalled", status_code=200)
async def handle_app_uninstalled(
    request: Request,
    db: AsyncSession = Depends(get_session),
    x_shopify_hmac_sha256: str | None = Header(None, alias="X-Shopify-Hmac-Sha256"),
    x_shopify_shop_domain: str | None = Header(None, alias="X-Shopify-Shop-Domain"),
):
    """
    Handle APP_UNINSTALLED webhook from Shopify.

    Fired immediately when a merchant uninstalls the app.

    Actions, for every integration of the shop that holds a token, and every one whose token
    the token migration took out of use (_taken_out_of_use: its owner may pay through the shop):
      1. Mark integration as DISCONNECTED
      2. Clear the stored access token (token is now invalid)
      3. Downgrade its owner's local subscription to free, once, when that plan can only
         be billed through this shop (below)

    Uninstalling revokes the app's access to the shop, so every token of the shop is dead,
    however many integrations hold one: two accounts that each connected the shop, a
    connection waiting for a claim next to one of an account, connections completed
    without the session and never claimed. Integrations of the shop that hold no token
    are left as they are.

    Who is downgraded (2026-12-01). Shopify cancels the app's subscription on the shop when
    the app is uninstalled (AppSubscriptionStatus CANCELLED: "the app being uninstalled" is
    one of its causes), so the plan that subscription paid for ends here. That the matching
    app_subscriptions/update reaches us as well is not something to rely on: the shop's
    subscriptions to it are the per-shop ones registered at connection, which go away with
    the app, and Shopify documents no order between the two deliveries. But the subscription
    row records which AppSubscription pays (shopify_charge_id), not which shop it is on. So the uninstall
    downgrades an owner only when the plan can only be on this shop: Shopify bills it and the
    account has no Shopify integration of any other shop that holds or once held a token
    (_plan_billed_through_this_shop_alone; one that never completed OAuth, such as a shop name
    typed into /oauth/init, could not have paid and does not count). Every other owner (an
    account that also holds another shop, for instance one attached by a claim) is left to the
    update of its own AppSubscription, which handle_subscription_update matches exactly. Until
    2026-12-01 every owner was downgraded, and an owner without a subscription was given a
    free one.

    The shop is the one the signed body names (myshopify_domain); X-Shopify-Shop-Domain,
    which the signature does not cover, only when the body names none.

    Note: Full data deletion (GDPR shop/redact) fires 48 hours later
    and is handled in shopify_gdpr.py.

    Payload shape:
      {
        "id": 12345678,
        "myshopify_domain": "cool-store.myshopify.com",
        ...
      }
    """
    body = await _verify_webhook(request, x_shopify_hmac_sha256)

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        logger.error("Invalid JSON in app/uninstalled webhook")
        return {"status": "acknowledged", "message": "Invalid payload"}
    if not isinstance(payload, dict):
        logger.error("app/uninstalled webhook whose body is not an object")
        return {"status": "acknowledged", "message": "Invalid payload"}

    signed_shop = payload.get("myshopify_domain")
    if isinstance(signed_shop, str) and signed_shop.strip():
        shop_domain = signed_shop
        if x_shopify_shop_domain is not None and _shop_host(x_shopify_shop_domain) != _shop_host(signed_shop):
            logger.warning("app/uninstalled: X-Shopify-Shop-Domain differs from the signed body; the body is used")
    else:
        shop_domain = x_shopify_shop_domain

    logger.info(f"Billing webhook: app/uninstalled for shop={shop_domain}")

    if not shop_domain:
        logger.warning("app/uninstalled webhook — could not determine shop domain")
        return {"status": "acknowledged", "message": "No shop domain"}

    integrations = await _integrations_holding_a_token(db, shop_domain, or_taken_out_of_use=True)
    if not integrations:
        logger.info(f"app/uninstalled: no integration of {shop_domain} holds a token — nothing to revoke")
        return {"status": "acknowledged"}

    shop_host = _shop_host(shop_domain)
    now = datetime.now(UTC)
    owners = []

    for integration in integrations:
        # Mark integration disconnected and invalidate the token
        integration.status = IntegrationStatus.DISCONNECTED
        integration.error_message = "App was uninstalled by the merchant."
        integration.access_token_encrypted = b"revoked"
        integration.updated_at = now
        db.add(integration)
        if integration.user_id and integration.user_id not in owners:
            owners.append(integration.user_id)

    # Downgrade the plans this shop alone pays for
    for user_id in owners:
        subscription = await _plan_billed_through_this_shop_alone(db, user_id, shop_host)
        if subscription is not None:
            _downgrade(subscription, now)
            logger.info(f"app/uninstalled: downgraded user {user_id} to free (shop={shop_domain})")
    logger.info(f"app/uninstalled: marked {len(integrations)} integration(s) of {shop_domain} DISCONNECTED")

    await db.commit()

    return {"status": "acknowledged"}

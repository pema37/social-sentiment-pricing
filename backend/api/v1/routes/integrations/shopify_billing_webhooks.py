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
                                (services/integration/shopify_uninstall.py since 2026-12-23)

Registration:
  APP_SUBSCRIPTIONS_UPDATE and APP_UNINSTALLED are in ShopifyService.WEBHOOK_TOPICS_GQL and
  are registered at these routes for each connected shop
  (services/integration/shopify_webhooks.py:APP_TOPIC_PATHS). Until 2026-12-01 they were
  registered at /api/v1/webhooks/shopify/{integration_id}, which handled products only, and
  these handlers never ran. An app/uninstalled that still arrives there is recorded as here
  since 2026-12-23 (BUG-815). shopify.app.toml declares no app-level subscription.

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
(see shopify_uninstall.record_uninstall): the account has no integration of another shop that
holds or once held a token. app/uninstalled takes the shop from the signed body.

R9-G (2026-12-16): app_subscriptions/update ACTIVE for a charge no local subscription holds
used to answer "Subscription not found": only POST /verify and the billing return, which need
the merchant's browser to come back, recorded an approved charge, and Shopify billed a plan
ActualPrice never gave. Now the shop's integration that started the charge records it once
Shopify confirms it (ShopifyBillingService.activate_approved_charge; one request with that
integration's own token, within WEBHOOK_CONFIRMATION_SECONDS). The payload only names the
charge; plan and price come from Shopify's answer and the app's plans. When it cannot be
confirmed, the webhook still answers 200, nothing changes, and GET /status records it later.
"""

import json
import logging
import re
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.rate_limit import limiter
from db.session import get_session
from models.subscription import Subscription, SubscriptionStatus
from services.integration.shop_integrations import shopify_integrations_of_shop
from services.integration.shopify_auth import holds_token
from services.integration.shopify_billing import ShopifyBillingService
from services.integration.shopify_service import ShopifyService
from services.integration.shopify_uninstall import (
    downgrade_to_free,
    parse_triggered_at,
    record_uninstall,
    shop_host_of,
)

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


async def _activate_an_approved_charge(db: AsyncSession, app_subscription_id: object, shop_domain: object) -> dict:
    """
    ACTIVE for a charge no local subscription holds (R9-G): the shop's integration that
    started it records it once Shopify confirms it (ShopifyBillingService.activate_approved_charge,
    which never acts on the payload alone). The shop is X-Shopify-Shop-Domain, which the
    signature does not cover: it only narrows where to look. A charge is recorded only for an
    integration of that shop that started it, and only as Shopify, asked with that
    integration's own token, lists it on that shop; another shop's name finds no charge that
    shop did not start.

    Always 200 (Shopify retries anything else): when the charge cannot be confirmed now,
    nothing changes, the integration keeps it as pending_shopify_subscription_id, and the next
    GET /status for that store records it. Fixed texts only.
    """
    try:
        shop = shop_host_of(shop_domain)
        stored = await shopify_integrations_of_shop(db, shop) if shop else []
        integrations = [row for row in stored if holds_token(row)]
        outcome = await ShopifyBillingService(db).activate_approved_charge(app_subscription_id, integrations)
    except Exception as exc:
        logger.error(
            "subscriptions_update: the approved subscription %s could not be checked (%s); left for GET /status",
            app_subscription_id,
            type(exc).__name__,
        )
        try:
            await db.rollback()
        except Exception as rollback_exc:
            logger.error("subscriptions_update: the rollback failed too (%s)", type(rollback_exc).__name__)
        return {"status": "acknowledged", "message": "Subscription not activated"}

    logger.info(
        "subscriptions_update: approved subscription %s (shop=%s), no local subscription held it: %s",
        app_subscription_id,
        shop_domain,
        outcome,
    )
    if outcome == "activated":
        return {"status": "acknowledged"}
    if outcome == "not_started_here":
        return {"status": "acknowledged", "message": "Subscription not found"}
    return {"status": "acknowledged", "message": "Subscription not activated"}


# =============================================================================
# WEBHOOK: app/subscriptions_update
# =============================================================================


@router.post("/webhook/subscriptions-update", status_code=200)
@limiter.exempt  # Shopify decides when and how often it calls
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
    must be fast. One external call only, for an ACTIVE charge no local subscription holds
    (below), bounded by WEBHOOK_CONFIRMATION_SECONDS.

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

    Except ACTIVE (R9-G): a charge no subscription holds yet is one the merchant approved
    without their browser bringing it back to POST /verify. The shop's integration that started
    it records it once Shopify, asked with that integration's own token, lists it as active
    (_activate_an_approved_charge); otherwise nothing changes, as before, and GET /status
    records it later. Its answer is 200 in every case.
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
    if not subscriptions and new_status == "ACTIVE":
        # An approval no browser brought back to /verify (R9-G): recorded only as Shopify confirms it.
        return await _activate_an_approved_charge(db, app_subscription_id, x_shopify_shop_domain)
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
            downgrade_to_free(subscription, now)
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
@limiter.exempt  # Shopify decides when and how often it calls
async def handle_app_uninstalled(
    request: Request,
    db: AsyncSession = Depends(get_session),
    x_shopify_hmac_sha256: str | None = Header(None, alias="X-Shopify-Hmac-Sha256"),
    x_shopify_shop_domain: str | None = Header(None, alias="X-Shopify-Shop-Domain"),
    x_shopify_triggered_at: str | None = Header(None, alias="X-Shopify-Triggered-At"),
):
    """
    Handle APP_UNINSTALLED webhook from Shopify.

    Fired immediately when a merchant uninstalls the app. What it ends (the shop's tokens, and
    the plans only this shop can have paid for) is in record_uninstall
    (services/integration/shopify_uninstall.py).

    The shop is the one the signed body names (myshopify_domain); X-Shopify-Shop-Domain,
    which the signature does not cover, only when the body names none.
    X-Shopify-Triggered-At, not covered either, is when the merchant uninstalled the app: a
    connection made after that is left alone (2026-12-23, BUG-817).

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
        if x_shopify_shop_domain is not None and shop_host_of(x_shopify_shop_domain) != shop_host_of(signed_shop):
            logger.warning("app/uninstalled: X-Shopify-Shop-Domain differs from the signed body; the body is used")
    else:
        shop_domain = x_shopify_shop_domain

    logger.info(f"Billing webhook: app/uninstalled for shop={shop_domain}")

    if not shop_domain:
        logger.warning("app/uninstalled webhook — could not determine shop domain")
        return {"status": "acknowledged", "message": "No shop domain"}

    await record_uninstall(db, shop_domain, triggered_at=parse_triggered_at(x_shopify_triggered_at))

    return {"status": "acknowledged"}

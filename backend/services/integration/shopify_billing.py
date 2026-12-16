"""
Shopify Billing Service

Handles all Shopify Billing API interactions via GraphQL Admin API.
Creates recurring subscriptions, processes billing callbacks,
handles plan upgrades/downgrades, and cancellations.

Flow:
  1. App calls create_subscription() → gets confirmationUrl. The returnUrl carries the
     shop and a signed state naming the user (make_billing_return_state), unless the
     state would make it longer than Shopify takes (_build_return_url)
  2. Merchant is redirected to Shopify to approve charge
  3. Shopify redirects back to our returnUrl with charge_id, with or without a session
  4. complete_billing_return() checks the state, then verify_subscription() confirms with
     Shopify that the charge is ACTIVE (POST /verify does the same for a signed-in page)
  5. We update our local Subscription model

FIXED (2026-12-11, BUG-361): the returnUrl (GET /shopify/billing/callback) required a
login, and the browser coming back from Shopify may carry no session for this API: the
merchant got 401 right after approving. The state in the returnUrl now stands in for the
session there; see "The state in the returnUrl" below.

Ref: https://shopify.dev/docs/apps/launch/billing/subscription-billing
"""

import base64
import contextlib
import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.encryption import decrypt_token
from models.integration import EcommercePlatform, Integration, IntegrationStatus
from models.subscription import Subscription
from schemas.shopify_billing import (
    SHOPIFY_PLANS,
    ShopifyBillingStatusResponse,
    ShopifyCancelResponse,
    ShopifySubscribeResponse,
)
from services.integration.http_client import RetryableClient
from services.integration.retry import RetryConfig
from services.integration.shopify_auth import InvalidShopDomainError, normalize_shop_domain
from services.integration.shopify_service import ShopifyService
from services.integration.token_manager import get_access_token

logger = logging.getLogger(__name__)

# Answer for an integration whose stored store_url is not <name>.myshopify.com. Nothing
# is sent for such a row (ShopifyService._get_shop_domain refuses it).
_NOT_A_SHOP_MESSAGE = "This store is not connected to a Shopify shop domain. Please reconnect your store."
# Answers when Shopify did not tell what the plan change needs to know (BUG-488): the local
# plan is then left as it is, because the merchant's Shopify charge may still be active.
_STATUS_UNREADABLE_MESSAGE = (
    "Could not check your Shopify subscription right now, so your plan was not changed. Please try again."
)
_CANCEL_NOT_CONFIRMED_MESSAGE = (
    "Shopify did not confirm that the subscription was cancelled, so your plan was not changed. Please try again."
)
# AppSubscriptionStatus values (Admin API 2026-01; ACCEPTED is deprecated): what a log line
# may repeat of the status Shopify answered. Anything else is logged as unknown.
_SUBSCRIPTION_STATUSES = frozenset({"ACTIVE", "CANCELLED", "DECLINED", "EXPIRED", "FROZEN", "PENDING", "ACCEPTED"})


def _log_failure(what: str, shop: str, exc: Exception) -> None:
    """
    Log a Shopify billing call that raised: what failed, for which shop, and the exception's
    type. Nothing the exception carries, and no traceback.

    Not logger.exception(): Sentry (core/sentry.py; the SDK's include_local_variables is on
    by default) sends the local variables of every frame of a logged exception's traceback,
    and these frames hold the shop's decrypted access token (`access_token` here and in the
    GraphQL client below; the SDK's scrubber only knows names such as "token").
    """
    logger.error("%s for %s failed (%s)", what, shop, type(exc).__name__)


# A charge id as Shopify gives it: the AppSubscription's number, or its GID.
_SUBSCRIPTION_GID_PREFIX = "gid://shopify/AppSubscription/"
_CHARGE_ID = re.compile(r"(?:gid://shopify/AppSubscription/)?([0-9]{1,20})")
_PENDING_SETTINGS = ("pending_shopify_subscription_id", "pending_tier")


def subscription_gid(charge_id: object) -> str | None:
    """
    The AppSubscription GID for a charge id given as its number ("123") or as the GID
    itself, None for anything else (no request is made for such a value).
    """
    if not isinstance(charge_id, str):
        return None
    match = _CHARGE_ID.fullmatch(charge_id)
    return None if match is None else f"{_SUBSCRIPTION_GID_PREFIX}{match.group(1)}"


# =============================================================================
# The state in the returnUrl (BUG-361)
# =============================================================================
#
# Shopify sends the merchant's browser to the returnUrl once the charge is approved. That
# browser may carry no session for this API (the embedded app keeps its session inside the
# Shopify admin's frame, and many browsers block the cookie there), so the returnUrl
# carries what the session would have told: the user the charge was started for and the
# shop, signed by this API, for an hour. The callback acts on nothing else: with a state
# that holds, it asks Shopify, with that shop's stored token, whether the charge is ACTIVE
# before it activates anything (ShopifyBillingService.complete_billing_return). Nothing in
# a state is secret, and holding one only lets its holder have that user's local plan
# brought in line with what Shopify reports for that shop: what the user's own billing
# page does with POST /verify.

# How long a state is accepted: the time a merchant has to approve the charge and come
# back. A later return still lands on the billing page, which verifies the charge there
# for a signed-in merchant (POST /verify).
BILLING_RETURN_STATE_TTL_SECONDS = 60 * 60
# How far beyond a full life from now a state's expiry may lie: the clocks of two API
# processes. A state that claims to live longer is refused, whatever it carries.
_RETURN_STATE_CLOCK_SKEW_SECONDS = 60
# The HMAC key is derived from an existing server secret, JWT_SECRET_KEY (core/config.py
# is protected: no new setting), with this fixed label, the way services/audit/
# client_address.py derives its hash key: the state is never signed with the JWT key
# itself, and the label holds characters that are not base64url (" ", ":" and ","), so it
# is never the signing input of a JWT and no token the API signs discloses the key.
# Changing JWT_SECRET_KEY invalidates every state, as it does every session.
_RETURN_STATE_KEY_LABEL = b"ActualPrice: Shopify billing return state key, v1"
# Shopify refuses a longer returnUrl: appSubscriptionCreate (and the REST
# RecurringApplicationCharge) answer "Validation failed: Return url is too long (maximum is
# 255 characters)" (reported on community.shopify.dev, 2025-01-15; the reference docs only
# say URL!). POST /subscribe then answers 400 and no paid plan can start.
SHOPIFY_RETURN_URL_MAX_LENGTH = 255
# So the state is short:
#   <user id: its 16 bytes>.<expiry: Unix seconds>.<HMAC-SHA256: its leftmost 16 bytes>
# with the user id and the MAC in base64url without padding (22 characters each): 56
# characters while an expiry has 10 digits (until 2286). With the longest backend host in
# shopify.app.toml (60 characters) and the longest shop host (77), the returnUrl is 251
# characters. A MAC of 128 bits (HMAC-SHA256-128) is half the hash output, the shortest
# RFC 2104 (section 5) recommends: a forger would have to guess it, on a rate-limited route.
_RETURN_STATE_MAC_BYTES = 16
# Written one way only (base64url as Python writes it, no leading zero in the expiry), so
# each state has a single spelling.
_RETURN_STATE = re.compile(r"([A-Za-z0-9_-]{22})\.([1-9][0-9]{0,11})\.([A-Za-z0-9_-]{22})")


def _base64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class BillingReturnState:
    """What a state that holds says: a charge started by this user, for this shop (a shop host)."""

    user_id: UUID
    shop: str


def _return_state_mac(user_hex: str, shop: str, expires_at: int) -> str | None:
    """The state's signature, or None without a JWT_SECRET_KEY: then no state is made or accepted."""
    secret = settings.JWT_SECRET_KEY
    if not secret:
        return None
    key = hmac.new(secret.encode("utf-8"), _RETURN_STATE_KEY_LABEL, hashlib.sha256).digest()
    message = f"shopify-billing-return\n{user_hex}\n{shop}\n{expires_at}".encode("ascii")
    return _base64url(hmac.new(key, message, hashlib.sha256).digest()[:_RETURN_STATE_MAC_BYTES])


def make_billing_return_state(user_id: UUID, shop: str, *, now: float | None = None) -> str | None:
    """
    The state for a returnUrl: `user_id` and `shop` signed, valid for
    BILLING_RETURN_STATE_TTL_SECONDS from `now` (default: the current time). None without a
    JWT_SECRET_KEY. `shop` may be in any form normalize_shop_domain() accepts; anything
    else raises InvalidShopDomainError.
    """
    shop_host = normalize_shop_domain(shop)
    expires_at = int(time.time() if now is None else now) + BILLING_RETURN_STATE_TTL_SECONDS
    mac = _return_state_mac(user_id.hex, shop_host, expires_at)
    return None if mac is None else f"{_base64url(user_id.bytes)}.{expires_at}.{mac}"


def read_billing_return_state(state: object, shop: object, *, now: float | None = None) -> BillingReturnState | None:
    """
    What a returned `state` says, if it holds: made by this API, with the current
    JWT_SECRET_KEY, for this `shop` (the returnUrl's shop parameter), and not expired at
    `now` (default: the current time).

    None for anything else: no state or no shop, another form or another spelling of the
    same values, a signature that does not match (another user, another shop, another
    expiry, another key), an expired state, and one whose expiry lies further ahead than a
    state lives. Pure: no database, no request.
    """
    if not isinstance(state, str) or not isinstance(shop, str):
        return None
    match = _RETURN_STATE.fullmatch(state)
    if match is None:
        return None
    try:
        shop_host = normalize_shop_domain(shop)
    except InvalidShopDomainError:
        return None
    user_text, expires_text, mac = match.groups()
    # 22 base64url characters hold 132 bits: the last one has 4 bits the 16 bytes do not
    # use, which the decoder ignores. Only the spelling make_billing_return_state() writes.
    user_id = UUID(bytes=base64.urlsafe_b64decode(f"{user_text}=="))
    if _base64url(user_id.bytes) != user_text:
        return None
    expires_at = int(expires_text)
    expected = _return_state_mac(user_id.hex, shop_host, expires_at)
    if expected is None or not hmac.compare_digest(expected.encode("ascii"), mac.encode("ascii")):
        return None
    current = time.time() if now is None else now
    if not current < expires_at <= current + BILLING_RETURN_STATE_TTL_SECONDS + _RETURN_STATE_CLOCK_SKEW_SECONDS:
        return None
    return BillingReturnState(user_id=user_id, shop=shop_host)


# =============================================================================
# GraphQL Mutations & Queries
# =============================================================================

CREATE_SUBSCRIPTION_MUTATION = """
mutation AppSubscriptionCreate(
  $name: String!,
  $lineItems: [AppSubscriptionLineItemInput!]!,
  $returnUrl: URL!,
  $test: Boolean,
  $trialDays: Int,
  $replacementBehavior: AppSubscriptionReplacementBehavior
) {
  appSubscriptionCreate(
    name: $name,
    returnUrl: $returnUrl,
    lineItems: $lineItems,
    test: $test,
    trialDays: $trialDays,
    replacementBehavior: $replacementBehavior
  ) {
    userErrors {
      field
      message
    }
    appSubscription {
      id
      name
      status
      trialDays
      test
      currentPeriodEnd
      createdAt
    }
    confirmationUrl
  }
}
"""

CANCEL_SUBSCRIPTION_MUTATION = """
mutation AppSubscriptionCancel($id: ID!, $prorate: Boolean) {
  appSubscriptionCancel(id: $id, prorate: $prorate) {
    userErrors {
      field
      message
    }
    appSubscription {
      id
      status
    }
  }
}
"""

CHECK_SUBSCRIPTION_QUERY = """
query CheckSubscription($id: ID!) {
  node(id: $id) {
    ... on AppSubscription {
      id
      name
      status
      createdAt
      currentPeriodEnd
      test
      trialDays
      lineItems {
        id
        plan {
          pricingDetails {
            __typename
            ... on AppRecurringPricing {
              interval
              price { amount currencyCode }
            }
          }
        }
      }
    }
  }
}
"""

ACTIVE_SUBSCRIPTIONS_QUERY = """
query {
  currentAppInstallation {
    activeSubscriptions {
      id
      name
      status
      test
      trialDays
      currentPeriodEnd
      createdAt
      lineItems {
        id
        plan {
          pricingDetails {
            __typename
            ... on AppRecurringPricing {
              interval
              price { amount currencyCode }
            }
          }
        }
      }
    }
  }
}
"""


class ShopifyBillingService:
    """
    Service for managing Shopify app subscriptions via the Billing API.

    All billing managed via Shopify GraphQL App Subscription API — no direct Stripe
    for Shopify merchants.

    Uses ShopifyService's _graphql() method for all GraphQL calls,
    maintaining consistent retry, rate limiting, and circuit breaker behavior.
    """

    def __init__(self, session: AsyncSession):
        self.session = session
        self.shopify = ShopifyService()
        self._is_test = settings.ENVIRONMENT != "production"

    # =========================================================================
    # HELPERS — Integration Lookup & Token Decryption
    # =========================================================================

    async def _get_shopify_integration(
        self, user_id: UUID | None = None, shop_domain: str | None = None
    ) -> Integration | None:
        """
        The active Shopify integration of `user_id`: the caller's own, never anyone else's.

        Every lookup is limited to the integrations this user owns. `shop_domain` only
        chooses among them (a merchant with two shops); it is compared as a shop host, so
        `my-store`, `my-store.myshopify.com` and `https://my-store.myshopify.com` name the
        same shop. A shop_domain that is not one of the caller's shops gives None: there
        is no falling back to another of their integrations, which the caller did not
        ask for.

        Without a user there is no integration. Every caller passes the signed-in user
        (get_current_user), except Shopify's billing return, which passes the user named
        by a state this API signed for that user and shop (complete_billing_return); there
        is no install or embedded flow that comes here with a shop name alone.

        SECURITY (2026-11-30): this used to look the integration up by `shop_domain`
        first, with no owner condition, so a signed-in user could name another
        merchant's shop and have that merchant's access token used to read, change or
        cancel their subscription.
        """
        if user_id is None:
            return None

        stmt = select(Integration).where(
            Integration.user_id == user_id,
            Integration.platform == EcommercePlatform.SHOPIFY,
            Integration.status == IntegrationStatus.ACTIVE,
        )
        result = await self.session.execute(stmt)
        owned = list(result.scalars().all())

        if shop_domain:
            wanted = self._shop_host_or_none(shop_domain)
            owned = [i for i in owned if wanted is not None and self._shop_host_or_none(i.store_url) == wanted]

        return owned[0] if owned else None

    @staticmethod
    def _shop_host_or_none(store_url: str) -> str | None:
        """<name>.myshopify.com for a store URL in any of its stored forms, None if it is not a shop."""
        try:
            return normalize_shop_domain(store_url)
        except InvalidShopDomainError:
            return None

    async def _get_access_token(self, integration: Integration) -> str:
        """The stored access token, refreshed first if it is about to expire (token_manager)."""
        return await get_access_token(self.session, integration, decrypt=decrypt_token)

    def _get_shop_domain(self, integration: Integration) -> str:
        """
        Get clean shop domain from integration.

        Raises InvalidShopDomainError when the stored store_url is not a Shopify shop
        (<name>.myshopify.com). The methods below catch it before anything is sent: the
        merchant's access token only ever goes to a shop host.
        """
        return self.shopify._get_shop_domain(integration.store_url)

    def _build_return_url(self, shop_domain: str, user_id: UUID | None = None) -> str:
        """
        The billing callback URL that Shopify redirects to after approval (the returnUrl):
        the shop and, for a user, the signed state that lets the callback act without a
        session (make_billing_return_state). Shopify adds charge_id to it.

        Shopify refuses a returnUrl longer than SHOPIFY_RETURN_URL_MAX_LENGTH. If the state
        would make it longer (a BACKEND_URL longer than the hosts in shopify.app.toml), it
        is left out, with a warning: that is the returnUrl from before the state, which
        Shopify takes, and the callback then forwards the merchant to the billing page,
        where a signed-in page completes the plan (POST /verify).
        """
        callback = f"{settings.BACKEND_URL}/api/v1/integrations/shopify/billing/callback"
        without_state = f"{callback}?{urlencode({'shop': shop_domain})}"
        state = make_billing_return_state(user_id, shop_domain) if user_id is not None else None
        if not state:
            return without_state
        with_state = f"{callback}?{urlencode({'shop': shop_domain, 'state': state})}"
        if len(with_state) <= SHOPIFY_RETURN_URL_MAX_LENGTH:
            return with_state
        logger.warning(
            "Billing returnUrl for %s sent without its state: %d characters with it, over Shopify's %d "
            "(BACKEND_URL is %d characters). The merchant's return completes only on a signed-in billing page.",
            shop_domain,
            len(with_state),
            SHOPIFY_RETURN_URL_MAX_LENGTH,
            len(settings.BACKEND_URL),
        )
        return without_state

    def _tier_from_plan_name(self, plan_name: str) -> str | None:
        """Extract our tier from the Shopify plan name."""
        for tier, plan in SHOPIFY_PLANS.items():
            if plan.name == plan_name:
                return tier
        # Fallback: check if tier name is in the plan name
        plan_lower = plan_name.lower()
        for tier in SHOPIFY_PLANS:
            if tier in plan_lower:
                return tier
        return None

    # =========================================================================
    # CREATE SUBSCRIPTION
    # =========================================================================

    async def create_subscription(
        self,
        tier: str,
        user_id: UUID | None = None,
        shop_domain: str | None = None,
    ) -> ShopifySubscribeResponse:
        """
        Create a Shopify recurring subscription for a merchant.

        1. Look up the Integration (access token + shop domain)
        2. Call appSubscriptionCreate GraphQL mutation
        3. Return the confirmationUrl for merchant approval
        4. Store the pending Shopify subscription ID locally

        Args:
            tier: Plan tier (free, starter, professional)
            user_id: User ID (for authenticated flows)
            shop_domain: Shop domain (for embedded/install flows)

        Returns:
            ShopifySubscribeResponse with confirmationUrl
        """
        # Short-circuit: "free" tier = cancel existing subscription + downgrade locally
        if tier == "free":
            integration = await self._get_shopify_integration(user_id, shop_domain)
            if not integration:
                return ShopifySubscribeResponse(
                    success=False,
                    tier="free",
                    message="No active Shopify integration found. Please install the app first.",
                )
            # The local plan becomes free only once Shopify bills nothing for the app (BUG-488):
            # an active subscription is cancelled first, and the downgrade is reported only if
            # Shopify confirmed that cancellation (cancel_subscription downgrades then). When
            # Shopify's subscriptions cannot be read, nothing changes: an error is no proof that
            # there is nothing to cancel. Both used to answer "Downgraded" in any case, and a
            # failed read moved the merchant to free while the charge went on.
            status_resp, unreadable = await self._read_subscription_status(user_id, shop_domain)
            if unreadable:
                return ShopifySubscribeResponse(success=False, tier="free", message=unreadable)
            if status_resp.has_active_subscription and status_resp.shopify_subscription_id:
                cancelled = await self.cancel_subscription(prorate=True, user_id=user_id, shop_domain=shop_domain)
                if not cancelled.success:
                    return ShopifySubscribeResponse(success=False, tier="free", message=cancelled.message)
            else:
                await self._downgrade_local_subscription(integration)
            return ShopifySubscribeResponse(
                success=True,
                confirmation_url=None,
                shopify_subscription_id=None,
                tier="free",
                message="Downgraded to free tier.",
            )

        # Validate tier
        plan_config = SHOPIFY_PLANS.get(tier)
        if not plan_config:
            return ShopifySubscribeResponse(
                success=False,
                tier=tier,
                message=f"Invalid tier: {tier}. Must be one of: {list(SHOPIFY_PLANS.keys())}",
            )

        # Find integration
        integration = await self._get_shopify_integration(user_id, shop_domain)
        if not integration:
            return ShopifySubscribeResponse(
                success=False,
                tier=tier,
                message="No active Shopify integration found. Please install the app first.",
            )

        try:
            shop = self._get_shop_domain(integration)
        except InvalidShopDomainError:
            logger.warning(f"Billing refused for integration {integration.id}: store URL is not a Shopify shop domain")
            return ShopifySubscribeResponse(success=False, tier=tier, message=_NOT_A_SHOP_MESSAGE)
        access_token = await self._get_access_token(integration)
        return_url = self._build_return_url(shop, integration.user_id)

        # Build GraphQL variables
        variables = {
            "name": plan_config.name,
            "returnUrl": return_url,
            "test": self._is_test,
            "trialDays": plan_config.trial_days,
            "replacementBehavior": "APPLY_IMMEDIATELY",
            "lineItems": [
                {
                    "plan": {
                        "appRecurringPricingDetails": {
                            "price": {
                                "amount": plan_config.price_amount,
                                "currencyCode": plan_config.currency_code,
                            },
                            "interval": plan_config.interval,
                        }
                    }
                }
            ],
        }

        try:
            async with RetryableClient(shop, "shopify", RetryConfig(max_retries=2), 15.0) as rc:
                data = await self.shopify._graphql(
                    rc,
                    shop,
                    access_token,
                    CREATE_SUBSCRIPTION_MUTATION,
                    variables,
                )

            # Both the payload and its appSubscription may be null (the schema allows it): read
            # as "nothing returned", not as an AttributeError whose text became the answer.
            result = data.get("appSubscriptionCreate") or {}
            user_errors = result.get("userErrors") or []

            if user_errors:
                error_msgs = "; ".join(e.get("message", "") for e in user_errors)
                logger.error(f"Shopify billing error for {shop}: {error_msgs}")
                return ShopifySubscribeResponse(
                    success=False,
                    tier=tier,
                    message=f"Shopify billing error: {error_msgs}",
                )

            # No userErrors is not enough: the merchant can only approve the charge on the
            # confirmationUrl, so without one nothing was created for them (checked below).
            confirmation_url = result.get("confirmationUrl")
            subscription_data = result.get("appSubscription") or {}
            shopify_sub_id = subscription_data.get("id")

            if not confirmation_url:
                return ShopifySubscribeResponse(
                    success=False,
                    tier=tier,
                    message="No confirmation URL returned from Shopify.",
                )

            # Store pending subscription info in integration settings
            integration.settings = {
                **(integration.settings or {}),
                "pending_shopify_subscription_id": shopify_sub_id,
                "pending_tier": tier,
            }
            integration.updated_at = datetime.now(UTC)
            self.session.add(integration)
            await self.session.commit()

            logger.info(
                f"Created Shopify subscription for {shop}: tier={tier}, sub_id={shopify_sub_id}, test={self._is_test}"
            )

            return ShopifySubscribeResponse(
                success=True,
                confirmation_url=confirmation_url,
                shopify_subscription_id=shopify_sub_id,
                tier=tier,
                message="Redirect merchant to confirmation URL to approve the charge.",
            )

        except Exception as e:
            _log_failure("Creating the Shopify subscription", shop, e)
            return ShopifySubscribeResponse(
                success=False,
                tier=tier,
                message=f"Failed to create subscription: {e!s}",
            )

    # =========================================================================
    # VERIFY SUBSCRIPTION (after merchant approves)
    # =========================================================================

    async def verify_subscription(
        self,
        charge_id: str,
        shop_domain: str,
        user_id: UUID | None = None,
    ) -> tuple[bool, str | None, str | None]:
        """
        Verify a subscription after the merchant approves the charge.

        Called for POST /verify (the signed-in billing page) and for Shopify's redirect to
        the returnUrl with ?charge_id=xxx (complete_billing_return).

        Args:
            charge_id: The charge ID from the callback URL: its number, or its GID
            shop_domain: Shop domain
            user_id: The signed-in user, or the user a returnUrl's signed state names.
                The charge is checked on, and the local subscription activated for, an
                integration this user owns; without a user, or for a shop that is not
                theirs, nothing is verified.

        Returns:
            Tuple of (is_active, tier, shopify_subscription_gid)
        """
        gid = subscription_gid(charge_id)
        if gid is None:
            logger.warning("Billing verification refused: the charge id is not a Shopify subscription id")
            return False, None, None

        integration = await self._get_shopify_integration(user_id=user_id, shop_domain=shop_domain)
        if not integration:
            logger.error(f"No integration found for {shop_domain} during billing callback")
            return False, None, None

        try:
            shop = self._get_shop_domain(integration)
        except InvalidShopDomainError:
            logger.warning(f"Billing refused for integration {integration.id}: store URL is not a Shopify shop domain")
            return False, None, None

        try:
            # Inside the try (BUG-361 follow-up): a token that cannot be decrypted (stored under
            # another ENCRYPTION_KEY, the Bug 313.01 situation) is a charge that could not be
            # verified, not an error: Shopify's return to GET /callback still forwards the
            # merchant to the billing page instead of answering 500.
            access_token = await self._get_access_token(integration)
            async with RetryableClient(shop, "shopify", RetryConfig(max_retries=2), 15.0) as rc:
                data = await self.shopify._graphql(
                    rc,
                    shop,
                    access_token,
                    CHECK_SUBSCRIPTION_QUERY,
                    {"id": gid},
                )

            node = data.get("node")
            if not isinstance(node, dict):
                # null: no AppSubscription with this id that this shop's token can read
                # (another shop's charge, or none at all).
                logger.warning(f"Subscription verification for {shop}: Shopify knows no subscription {gid} here")
                return False, None, gid
            status = node.get("status", "").upper()
            plan_name = node.get("name", "")
            tier = self._tier_from_plan_name(plan_name)

            # Also check pending tier from integration settings
            if not tier:
                tier = (integration.settings or {}).get("pending_tier")

            logger.info(f"Subscription verification for {shop}: charge_id={charge_id}, status={status}, tier={tier}")

            if status == "ACTIVE":
                # Update local subscription
                await self._activate_local_subscription(
                    integration=integration,
                    tier=tier or "starter",
                    shopify_subscription_id=gid,
                    plan_name=plan_name,
                    is_test=node.get("test", False),
                    trial_days=node.get("trialDays"),
                    current_period_end=node.get("currentPeriodEnd"),
                )
                return True, tier, gid

            return False, tier, gid

        except Exception as e:
            _log_failure("Verifying the Shopify subscription", shop, e)
            return False, None, None

    async def complete_billing_return(
        self, charge_id: str, shop: str | None, state: str | None
    ) -> Literal["activated", "not_active", "state_refused"]:
        """
        Shopify's redirect to the returnUrl after the merchant approved a charge, which may
        come without a session (BUG-361): activate the local subscription if the request's
        state holds and Shopify reports the charge ACTIVE.

        1. The state must hold (read_billing_return_state): made by this API for this shop
           and still valid. Otherwise nothing is looked up and nothing is sent:
           "state_refused".
        2. The charge is then verified exactly as POST /verify verifies it for a signed-in
           user, for the user and the shop the state names (verify_subscription): only that
           user's ACTIVE integration of that shop, its own stored token, node(id:) on
           Shopify, and the local subscription activated only if Shopify answers ACTIVE:
           "activated", else "not_active".
        """
        returned = read_billing_return_state(state, shop)
        if returned is None:
            # A fixed text: the state and the shop are whatever the request carried.
            logger.warning("Billing return: the state does not hold (altered, expired or of another shop)")
            return "state_refused"
        is_active, _tier, _gid = await self.verify_subscription(
            charge_id=charge_id, shop_domain=returned.shop, user_id=returned.user_id
        )
        return "activated" if is_active else "not_active"

    # =========================================================================
    # CHECK ACTIVE SUBSCRIPTION STATUS
    # =========================================================================

    async def get_subscription_status(
        self,
        user_id: UUID | None = None,
        shop_domain: str | None = None,
    ) -> ShopifyBillingStatusResponse:
        """
        Check the current active subscription status from Shopify.
        Uses currentAppInstallation query for authoritative status.

        Also answers "no active subscription" when Shopify's answer could not be had or read
        (a store URL that is not a shop, an error); what changes the plan reads the status
        through _read_subscription_status(), which tells the two apart (BUG-488).
        """
        status, _unreadable = await self._read_subscription_status(user_id, shop_domain)
        return status

    async def _read_subscription_status(
        self,
        user_id: UUID | None,
        shop_domain: str | None,
    ) -> tuple[ShopifyBillingStatusResponse, str | None]:
        """
        What Shopify reports about the caller's subscription, as get_subscription_status()
        answers it, and None; or, when Shopify could not be asked or its answer could not be
        read, "no active subscription" and the message for the merchant
        (_NOT_A_SHOP_MESSAGE, _STATUS_UNREADABLE_MESSAGE). Without an integration there is
        nothing to ask: no active subscription, and None.

        An answer reads as "no active subscription" only when Shopify returned the
        installation with an empty activeSubscriptions list: nothing else proves that there
        is no charge to cancel before the local plan moves to free (BUG-488).
        """
        no_subscription = ShopifyBillingStatusResponse(has_active_subscription=False)
        integration = await self._get_shopify_integration(user_id, shop_domain)
        if not integration:
            return no_subscription, None

        try:
            shop = self._get_shop_domain(integration)
        except InvalidShopDomainError:
            logger.warning(f"Billing refused for integration {integration.id}: store URL is not a Shopify shop domain")
            return no_subscription, _NOT_A_SHOP_MESSAGE
        access_token = await self._get_access_token(integration)

        try:
            async with RetryableClient(shop, "shopify", RetryConfig(max_retries=2), 15.0) as rc:
                data = await self.shopify._graphql(
                    rc,
                    shop,
                    access_token,
                    ACTIVE_SUBSCRIPTIONS_QUERY,
                )

            installation = data.get("currentAppInstallation")
            active_subs = installation.get("activeSubscriptions") if isinstance(installation, dict) else None
            if not isinstance(active_subs, list):
                logger.warning(f"Subscription status for {shop}: Shopify's answer has no list of active subscriptions")
                return no_subscription, _STATUS_UNREADABLE_MESSAGE

            if not active_subs:
                return no_subscription, None

            # Take the first (should only be one per app)
            sub = active_subs[0]
            plan_name = sub.get("name", "")
            tier = self._tier_from_plan_name(plan_name)

            # Extract price from line items
            price = None
            currency = None
            line_items = sub.get("lineItems", [])
            if line_items:
                pricing = line_items[0].get("plan", {}).get("pricingDetails", {})
                if pricing.get("__typename") == "AppRecurringPricing":
                    price_info = pricing.get("price", {})
                    price = price_info.get("amount")
                    currency = price_info.get("currencyCode")

            return ShopifyBillingStatusResponse(
                has_active_subscription=True,
                tier=tier,
                plan_name=plan_name,
                status=sub.get("status", "").lower(),
                shopify_subscription_id=sub.get("id"),
                trial_days=sub.get("trialDays"),
                current_period_end=sub.get("currentPeriodEnd"),
                test=sub.get("test", False),
                price=price,
                currency=currency,
            ), None

        except Exception as e:
            _log_failure("Checking the Shopify subscription", shop, e)
            return no_subscription, _STATUS_UNREADABLE_MESSAGE

    # =========================================================================
    # CANCEL SUBSCRIPTION
    # =========================================================================

    async def cancel_subscription(
        self,
        prorate: bool = True,
        user_id: UUID | None = None,
        shop_domain: str | None = None,
    ) -> ShopifyCancelResponse:
        """
        Cancel the active Shopify subscription.

        The local plan moves to free only when Shopify's answer shows the subscription
        CANCELLED (BUG-488). appSubscriptionCancel can answer without userErrors and still
        not report a cancelled subscription (appSubscription null, or another status); the
        merchant used to be moved to free then, while Shopify could go on billing the charge.
        Every other answer is a failure, and nothing changes here.
        """
        # First get the current active subscription ID from Shopify
        status = await self.get_subscription_status(user_id, shop_domain)
        if not status.has_active_subscription or not status.shopify_subscription_id:
            return ShopifyCancelResponse(
                success=False,
                message="No active Shopify subscription to cancel.",
            )

        integration = await self._get_shopify_integration(user_id, shop_domain)
        if not integration:
            return ShopifyCancelResponse(
                success=False,
                message="No active Shopify integration found.",
            )

        try:
            shop = self._get_shop_domain(integration)
        except InvalidShopDomainError:
            logger.warning(f"Billing refused for integration {integration.id}: store URL is not a Shopify shop domain")
            return ShopifyCancelResponse(success=False, message=_NOT_A_SHOP_MESSAGE)
        access_token = await self._get_access_token(integration)

        try:
            async with RetryableClient(shop, "shopify", RetryConfig(max_retries=2), 15.0) as rc:
                data = await self.shopify._graphql(
                    rc,
                    shop,
                    access_token,
                    CANCEL_SUBSCRIPTION_MUTATION,
                    {
                        "id": status.shopify_subscription_id,
                        "prorate": prorate,
                    },
                )

            # The payload and its appSubscription may both be null (the schema allows it).
            result = data.get("appSubscriptionCancel") or {}
            user_errors = result.get("userErrors") or []

            if user_errors:
                error_msgs = "; ".join(e.get("message", "") for e in user_errors)
                return ShopifyCancelResponse(
                    success=False,
                    message=f"Shopify error: {error_msgs}",
                )

            # "Read the returned appSubscription to confirm that its status is CANCELLED"
            # (Shopify's appSubscriptionCancel reference, 2026-01): no userErrors alone does
            # not say the charge stopped. CANCELLED is the terminal status of a subscription
            # the app cancelled; ACTIVE is still billed to the shop.
            subscription = result.get("appSubscription")
            cancelled_status = subscription.get("status") if isinstance(subscription, dict) else None
            if cancelled_status != "CANCELLED":
                known = isinstance(cancelled_status, str) and cancelled_status in _SUBSCRIPTION_STATUSES
                logger.warning(
                    "Cancelling the Shopify subscription for %s: Shopify reported no error but not a "
                    "cancelled subscription either (status: %s); the local plan is unchanged",
                    shop,
                    cancelled_status if known else "none or unknown",
                )
                return ShopifyCancelResponse(success=False, message=_CANCEL_NOT_CONFIRMED_MESSAGE)

            # Downgrade local subscription to free
            await self._downgrade_local_subscription(integration)

            logger.info(f"Cancelled Shopify subscription for {shop}")

            return ShopifyCancelResponse(
                success=True,
                message="Subscription cancelled successfully.",
                status="cancelled",
            )

        except Exception as e:
            _log_failure("Cancelling the Shopify subscription", shop, e)
            return ShopifyCancelResponse(
                success=False,
                message=f"Failed to cancel: {e!s}",
            )

    # =========================================================================
    # LOCAL SUBSCRIPTION MANAGEMENT
    # =========================================================================

    async def _activate_local_subscription(
        self,
        integration: Integration,
        tier: str,
        shopify_subscription_id: str,
        plan_name: str,
        is_test: bool = False,
        trial_days: int | None = None,
        current_period_end: str | None = None,
    ) -> Subscription | None:
        """
        Create or update the local Subscription record after Shopify approval.
        """
        user_id = integration.user_id
        if not user_id:
            logger.warning(f"Integration {integration.id} has no user_id — cannot create local subscription")
            return None

        plan_config = SHOPIFY_PLANS.get(tier)
        price = plan_config.price_amount if plan_config else "0.00"

        # Find or create subscription
        result = await self.session.execute(select(Subscription).where(Subscription.user_id == user_id))
        subscription = result.scalar_one_or_none()

        now = datetime.now(UTC)

        if subscription:
            subscription.tier = tier
            subscription.status = "active"
            subscription.monthly_price = price
            subscription.shopify_charge_id = shopify_subscription_id
            subscription.shopify_plan_name = plan_name
            subscription.current_period_start = now
            if current_period_end:
                try:
                    subscription.current_period_end = datetime.fromisoformat(current_period_end.replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    subscription.current_period_end = None
            subscription.cancel_at_period_end = False
            subscription.cancelled_at = None
            subscription.updated_at = now
        else:
            subscription = Subscription(
                user_id=user_id,
                tier=tier,
                status="active",
                monthly_price=price,
                shopify_charge_id=shopify_subscription_id,
                shopify_plan_name=plan_name,
                current_period_start=now,
            )
            if current_period_end:
                with contextlib.suppress(ValueError, TypeError):
                    subscription.current_period_end = datetime.fromisoformat(current_period_end.replace("Z", "+00:00"))
            self.session.add(subscription)

        # Clear pending info from integration settings. A new dict: `settings` is a plain
        # JSON column, so a change made inside the stored dict (pop) was never written.
        if integration.settings:
            integration.settings = {
                key: value for key, value in integration.settings.items() if key not in _PENDING_SETTINGS
            }
            integration.updated_at = now
            self.session.add(integration)

        await self.session.commit()

        logger.info(
            f"Activated local subscription for user {user_id}: tier={tier}, shopify_id={shopify_subscription_id}"
        )

        return subscription

    async def _downgrade_local_subscription(self, integration: Integration) -> None:
        """Downgrade local subscription to free after Shopify cancellation."""
        if not integration.user_id:
            return

        result = await self.session.execute(select(Subscription).where(Subscription.user_id == integration.user_id))
        subscription = result.scalar_one_or_none()

        if subscription:
            subscription.tier = "free"
            subscription.status = "active"
            subscription.monthly_price = "0.00"
            subscription.shopify_charge_id = None
            subscription.shopify_plan_name = None
            subscription.cancelled_at = datetime.now(UTC)
            subscription.updated_at = datetime.now(UTC)
            self.session.add(subscription)
            await self.session.commit()

            logger.info(f"Downgraded local subscription to free for user {integration.user_id}")

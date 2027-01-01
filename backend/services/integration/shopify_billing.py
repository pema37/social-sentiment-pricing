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

When no browser comes back to step 4 (R9-G), the charge is still recorded: the
app_subscriptions/update webhook (activate_approved_charge) and GET /status
(get_subscription_status) record an approved charge the store's integration started, once
Shopify lists it among the app's active subscriptions on that shop. See "Recording an
approved charge without the browser" below.

FIXED (2026-12-11, BUG-361): the returnUrl (GET /shopify/billing/callback) required a
login, and the browser coming back from Shopify may carry no session for this API: the
merchant got 401 right after approving. The state in the returnUrl now stands in for the
session there; see "The state in the returnUrl" below.

Ref: https://shopify.dev/docs/apps/launch/billing/subscription-billing
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import logging
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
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
    PlanPaidIn,
    ShopifyBillingStatusResponse,
    ShopifyCancelResponse,
    ShopifySubscribeResponse,
)
from services.integration.exceptions import CredentialsInvalidError, IntegrationError
from services.integration.http_client import RetryableClient
from services.integration.retry import RetryConfig
from services.integration.shopify_auth import InvalidShopDomainError, holds_token, normalize_shop_domain
from services.integration.shopify_service import ShopifyGraphQLError, ShopifyService
from services.integration.stored_credentials import credential_reader, record_reconnect_required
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
# Answer when the shop's stored access token cannot be used (BUG-507): nothing was asked of
# Shopify, and only reconnecting the store helps. The routes answer it for POST /verify and
# GET /status too (ShopifyBillingService.RECONNECT_REQUIRED_MESSAGE).
RECONNECT_REQUIRED_MESSAGE = (
    "ActualPrice can no longer use your Shopify store's connection, so your subscription could not be "
    "checked or changed. Reconnect your store under Integrations, then try again."
)
# Answers when a create or a cancel could not be sent or answered (BUG-507). They were
# "Failed to ...: <the error's text>": Shopify's error messages, an httpx error naming the
# shop's URL, whatever the exception said.
_CREATE_FAILED_MESSAGE = "Could not start the subscription with Shopify right now. Please try again."
_CANCEL_FAILED_MESSAGE = (
    "Could not cancel your subscription with Shopify right now, so your plan was not changed. Please try again."
)
# Answers for an account with several Shopify stores (BUG-825). It has one plan, which Shopify
# bills on one of them: a change, or a charge to verify, that names no store asks which one is
# meant. In a store that does not pay for the plan neither a change to Free nor a cancellation
# ends it, and no paid plan is started: that would be a second charge (BUG-980).
_NAME_THE_STORE_MESSAGE = (
    "Several Shopify stores are connected, so nothing was changed. Open ActualPrice in the Shopify admin "
    "of the store you mean, then try again (API requests name it as shop_domain)."
)
_PAID_BY_ANOTHER_STORE_MESSAGE = (
    "Your plan is paid through another of your Shopify stores, so it was not changed. "
    "To change it, open ActualPrice in the Shopify admin of that store. "
    "If you have uninstalled ActualPrice there, delete that store under Integrations first."
)
_CANCELLED_HERE_ONLY_MESSAGE = (
    "The subscription of this store was cancelled. Your plan is unchanged: "
    "it is paid through another of your Shopify stores."
)
# The plan has no Shopify charge: it was paid with MNEE, and what ended is a subscription besides it.
# The plan became Free with it (BUG-1113).
_CANCELLED_NOT_THE_PLAN_MESSAGE = (
    "The subscription of this store was cancelled. Your plan is unchanged: it is not paid through Shopify."
)
# Answer to a change to Free that is done, for a merchant who had no paid plan too (it was
# "Downgraded to free tier.").
_FREE_NOW_MESSAGE = "Your plan is Free now."
# Answers when the plan was paid through a store that is no longer connected here (BUG-986): the
# plan ends, and its charge, which nothing here can end, may go on. The merchant was not told.
_PAID_BY_UNCONNECTED_STORE_MESSAGE = (
    f"{_FREE_NOW_MESSAGE} It was paid through a store that is no longer connected here. "
    "If ActualPrice is still installed in that store, Shopify goes on billing it. "
    "Uninstall ActualPrice there to end the charge."
)
_CANCELLED_AND_PAID_BY_UNCONNECTED_STORE_MESSAGE = (
    f"The subscription of this store was cancelled. {_PAID_BY_UNCONNECTED_STORE_MESSAGE}"
)
# How long another store of the account has to say whether the plan's charge is its own
# (_charge_on), its waits for Shopify's rate limit included: the merchant waits for it. One that
# takes longer counts as a store that may pay for the plan.
OTHER_STORE_SECONDS = 8.0
# How long the app_subscriptions/update webhook waits for Shopify's list of active
# subscriptions when it confirms an approved charge (activate_approved_charge): Shopify wants
# a webhook answered within 5 seconds. A confirmation that takes longer is given up, and the
# charge is left for GET /status to record (R9-G).
WEBHOOK_CONFIRMATION_SECONDS = 3.0
# What recording an approved charge without the browser came to (R9-G): activate_approved_charge()
# and get_subscription_status() log it; the webhook answers Shopify with a fixed text for it.
#   activated: recorded now. already_recorded: a local subscription holds the charge already.
#   not_started_here: no integration of the shop (or the caller's) started this charge.
#   unclaimed: only integrations without an owner started it. integration_not_active: the one
#   that started it is neither ACTIVE nor PAUSED (ERROR: the store must be reconnected first).
#   reconnect_required: its stored token cannot be used. not_confirmed: Shopify could not be
#   asked, its answer could not be read, or the database failed. not_active: Shopify does not
#   list it as an ACTIVE subscription of the app on that shop. refused: listed, but a test
#   charge in production, not one of the paid plans, or it would lower a plan Shopify may
#   still bill.
ChargeRecording = Literal[
    "activated",
    "already_recorded",
    "not_started_here",
    "unclaimed",
    "integration_not_active",
    "reconnect_required",
    "not_confirmed",
    "not_active",
    "refused",
]
# AppSubscriptionStatus values (Admin API 2026-01; ACCEPTED is deprecated): what a log line
# may repeat of the status Shopify answered. Anything else is logged as unknown.
_SUBSCRIPTION_STATUSES = frozenset({"ACTIVE", "CANCELLED", "DECLINED", "EXPIRED", "FROZEN", "PENDING", "ACCEPTED"})
# The ones of a subscription that has ended: Shopify bills nothing for it.
_ENDED_STATUSES = frozenset({"CANCELLED", "DECLINED", "EXPIRED"})
# The errors' extensions.code values the GraphQL Admin API documents (admin-graphql/2026-01,
# "Status and error codes": THROTTLED, ACCESS_DENIED, SHOP_INACTIVE, INTERNAL_SERVER_ERROR,
# "Additional error codes may also be shown"; MAX_COST_EXCEEDED in its sample answers): what a
# log line may repeat of a ShopifyGraphQLError's codes. The codes are Shopify's text: any
# other is logged as "an undocumented code".
_DOCUMENTED_ERROR_CODES = frozenset(
    {"THROTTLED", "ACCESS_DENIED", "SHOP_INACTIVE", "INTERNAL_SERVER_ERROR", "MAX_COST_EXCEEDED"}
)


def _error_codes(exc: Exception) -> str | None:
    """
    A ShopifyGraphQLError's codes for the log: each documented one by name, each once, "an
    undocumented code" for any other, "an error without a code" for an error that has none.
    None for any other exception.
    """
    if not isinstance(exc, ShopifyGraphQLError):
        return None
    names = [code if code in _DOCUMENTED_ERROR_CODES else "an undocumented code" for code in exc.codes]
    if exc.has_codeless_error:
        names.append("an error without a code")
    return ", ".join(dict.fromkeys(names)) or "no code"


def _log_failure(what: str, shop: str, exc: Exception) -> None:
    """
    Log a Shopify billing call that raised: what failed, for which shop, the exception's
    type and, for an answer with errors (ShopifyGraphQLError), its error codes
    (_error_codes; BUG-507). Not the exception's message (Shopify's error messages, URLs),
    nothing else it carries, and no traceback.

    Not logger.exception(): Sentry (core/sentry.py; the SDK's include_local_variables is on
    by default) sends the local variables of every frame of a logged exception's traceback,
    and these frames hold the shop's decrypted access token (`access_token` here and in the
    GraphQL client below; the SDK's scrubber only knows names such as "token").
    """
    codes = _error_codes(exc)
    if codes is None:
        logger.error("%s for %s failed (%s)", what, shop, type(exc).__name__)
    else:
        logger.error("%s for %s failed (%s; error codes: %s)", what, shop, type(exc).__name__, codes)


class BillingReconnectRequiredError(CredentialsInvalidError):
    """
    The shop's stored access token cannot be used (_read_access_token), or the integration
    is in ERROR, the state the app puts such a store in (_get_shopify_integration): nothing was
    sent to Shopify, and only reconnecting the store helps (BUG-507). verify_subscription() and
    get_subscription_status() raise it; the routes answer RECONNECT_REQUIRED_MESSAGE. A
    CredentialsInvalidError, the type services/integration/exceptions.py gives a credential
    failure, so a caller tells it from a failed request without importing this module. It
    carries the store URL and the integration id: neither the token nor the cause's text.
    """

    def __init__(self, integration: Integration) -> None:
        super().__init__(
            store_url=integration.store_url,
            integration_id=str(integration.id),
            detail="the stored access token cannot be used",
        )


class BillingCallFailedError(IntegrationError):
    """
    A billing request to Shopify could not be sent or answered (BUG-507): the access token
    could not be had for a reason that may pass (TokenRefreshUnavailableError, ...), the
    request failed, or Shopify's answer had errors or could not be read. Nothing is known of
    what was asked; trying again may help. verify_subscription() raises it: "could not
    verify", where it used to answer "not active". It carries no text of the cause.
    """

    def __init__(self) -> None:
        super().__init__("The Shopify billing request could not be completed")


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
# Recording an approved charge without the browser (R9-G)
# =============================================================================
#
# Only verify_subscription() activated a plan, and only when the merchant's browser came back
# (GET /callback with a state that holds, or POST /verify from the billing page inside the
# admin). Every other approval was billed by Shopify and never recorded here. Two paths that
# need no browser now record it, through _activate_local_subscription() as verify does:
# activate_approved_charge() for the app_subscriptions/update webhook (ACTIVE), and
# get_subscription_status() from the list GET /status reads anyway. Both record a charge only
# when all of these hold:
#   - an integration of the shop started it: its settings still hold the charge's id as
#     pending_shopify_subscription_id (create_subscription writes it, activation removes it).
#     That integration is ACTIVE or PAUSED, and owned; for the webhook, no other account's integration
#     holds the same id. The owner is the account whose plan it is, as for POST /verify;
#   - Shopify, asked with that integration's own token, lists it among the app's active
#     subscriptions on that shop (currentAppInstallation.activeSubscriptions), with status
#     ACTIVE; never the webhook's payload alone;
#   - it is not a test charge where this API makes real ones (production): a test charge is
#     not paid;
#   - its name is one of the paid plans (SHOPIFY_PLANS), exactly: the tier and the price come
#     from there, never from the payload;
#   - no local subscription holds it yet (it would be recorded already, perhaps for another
#     account), and recording it does not lower a plan Shopify may still bill. A lower plan is
#     recorded only once Shopify itself ended the held one (_shopify_ended_the_held_plan): the
#     plan is a Shopify billing tier billed as a charge, Shopify's list for this shop no longer
#     holds that charge, and that charge can only be on this shop. create_subscription asks for
#     APPLY_IMMEDIATELY, which "Cancels the merchant's current app subscription immediately"
#     (Admin API 2026-01) as the new one is approved, and Shopify does not guarantee the order
#     of the ACTIVE and CANCELLED updates: refusing the lower plan then left the CANCELLED
#     update to move the account to Free while Shopify billed the lower plan (R9-G review).
#     A plan paid otherwise (MNEE), a tier Shopify billing does not know (enterprise), a held
#     charge Shopify still lists, or an account with a Shopify connection to another shop is
#     left as it is, for the merchant's own POST /verify.
# Activation removes the pending id, so a replayed webhook or a second status read records
# nothing more. When anything fails, nothing changes and the pending id stays, so the next
# GET /status (the billing page inside the admin) records the charge.


def _pending_charge(integration: Integration) -> str | None:
    """The GID of the charge `integration` started and nothing has recorded yet, None if none."""
    stored = integration.settings
    value = stored.get("pending_shopify_subscription_id") if isinstance(stored, dict) else None
    return subscription_gid(value)


def _paid_tier_named(name: object) -> str | None:
    """The paid tier whose Shopify plan is called exactly `name` (create_subscription's name), None otherwise."""
    for tier, plan in SHOPIFY_PLANS.items():
        if plan.name == name and Decimal(plan.price_amount) > 0:
            return tier
    return None


def _plan_price(tier: object) -> Decimal | None:
    """The monthly price of a Shopify billing tier, None for a tier Shopify billing does not know."""
    plan = SHOPIFY_PLANS.get(tier) if isinstance(tier, str) else None
    return None if plan is None else Decimal(plan.price_amount)


def _lowers_the_plan(current: Subscription | None, tier: str) -> bool:
    """
    True if recording `tier` would put the account on a lower plan than the one it holds, or
    the one it holds is not a Shopify billing tier (enterprise, say): such a plan is left as it
    is unless Shopify itself ended it (_shopify_ended_the_held_plan). Without a subscription
    the account is on Free.
    """
    if current is None:
        return False
    held = _plan_price(current.tier)
    new = _plan_price(tier)
    return held is None or new is None or new < held


def _held_charge_ended(current: Subscription, listed: list) -> bool:
    """
    True when the charge the account's plan is billed as (shopify_charge_id, GID or number)
    is not in `listed`, the app's active subscriptions Shopify just answered for one shop.
    False for a plan without a charge, and for a list with an entry whose id cannot be read:
    that entry may be the held charge. Says nothing of a charge on another shop.
    """
    held = subscription_gid(current.shopify_charge_id)
    if held is None:
        return False
    listed_ids = [subscription_gid(entry.get("id")) if isinstance(entry, dict) else None for entry in listed]
    return None not in listed_ids and held not in listed_ids


def _stored_token(integration: Integration) -> object:
    """access_token_encrypted as bytes, whichever of the types decrypt_token() accepts it comes in."""
    token = integration.access_token_encrypted
    if isinstance(token, str):
        return token.encode()
    return bytes(token) if isinstance(token, bytearray | memoryview) else token


def _held_a_token(integration: Integration) -> bool:
    """
    True for an integration that holds an access token or held one, False for one that never
    completed OAuth (anyone signed in creates one for any shop name with POST /oauth/init):
    only the first kind can have paid for a plan. The app/uninstalled webhook's test
    (services/integration/shopify_uninstall.py, _held_a_token): a completed code exchange
    records the scopes, an uninstall writes b"revoked" over the token, and neither a reconnect
    nor an uninstall removes the scopes.
    """
    return holds_token(integration) or _stored_token(integration) == b"revoked" or bool(integration.scopes)


def _may_still_bill(integration: Integration) -> bool:
    """
    True for an integration whose shop may be billed for the app today (BUG-825): it holds or
    held a token (_held_a_token), and the app was not uninstalled there, which ends the app's
    subscription (app/uninstalled writes b"revoked" with DISCONNECTED). A store the merchant
    only disconnected here keeps its token, and Shopify goes on billing it. So it does for a store of
    an account its owner closed (account_closing.py), which reads as uninstalled here: that matters
    only if an administrator opens the account again.
    """
    uninstalled = integration.status == IntegrationStatus.DISCONNECTED and _stored_token(integration) == b"revoked"
    return _held_a_token(integration) and not uninstalled


def _paid_with_mnee(plan: Subscription | None) -> bool:
    """
    True for a plan that Shopify has no charge for and whose paid time is not over: the end of a
    store's subscription does not end it (BUG-1113). Nothing else ends such a plan (BUG-552), so one
    whose time is over becomes free with that subscription, as before.
    """
    if plan is None or plan.tier == "free" or subscription_gid(plan.shopify_charge_id) is not None:
        return False
    ends = plan.current_period_end
    return ends is None or (ends if ends.tzinfo else ends.replace(tzinfo=UTC)) > datetime.now(UTC)


async def shopify_store_that_pays(session: AsyncSession, user_id: UUID) -> Literal["known", "unconnected"] | None:
    """
    For a page that cannot end a Shopify charge (the Payments page, BUG-1113). None: the merchant's
    plan has no such charge. "known": it has one, and a store of theirs may still be billed for it
    (_may_still_bill). "unconnected": it has one, and the store that paid is no longer known here;
    None then for a plan that is Free or on hold, because that page shows both as Free.
    """
    plans = await session.execute(select(Subscription).where(Subscription.user_id == user_id))
    plan = plans.scalar_one_or_none()
    if plan is None or subscription_gid(plan.shopify_charge_id) is None:
        return None
    stores = await session.execute(
        select(Integration).where(Integration.user_id == user_id, Integration.platform == EcommercePlatform.SHOPIFY)
    )
    if any(_may_still_bill(store) for store in stores.scalars().all()):
        return "known"
    return "unconnected" if plan.tier != "free" and plan.status == "active" else None


@dataclass
class _SubscriptionsRead:
    """
    What _read_subscriptions() learnt: the status and message _read_subscription_status()
    answers, and, for an answer read in full, the integration it was asked for, its shop and
    Shopify's list of active subscriptions (for get_subscription_status, which records from it
    and asks where the plan is paid).
    """

    status: ShopifyBillingStatusResponse
    unreadable: str | None = None
    integration: Integration | None = None
    shop: str | None = None
    active: list | None = None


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

    # For the routes, which import nothing else from this module (tests/test_shopify_billing.py
    # loads them with a stand-in for it): what they answer for BillingReconnectRequiredError,
    # and for a charge to verify that names none of several stores (_leaves_the_store_open).
    RECONNECT_REQUIRED_MESSAGE = RECONNECT_REQUIRED_MESSAGE
    NAME_THE_STORE_MESSAGE = _NAME_THE_STORE_MESSAGE

    def __init__(self, session: AsyncSession):
        self.session = session
        self.shopify = ShopifyService()
        self._is_test = settings.ENVIRONMENT != "production"

    # =========================================================================
    # HELPERS — Integration Lookup & Token Decryption
    # =========================================================================

    async def _get_shopify_integration(
        self, user_id: UUID | None = None, shop_domain: str | None = None, *, changes_plan: bool = False
    ) -> Integration | None:
        """
        The Shopify integration of `user_id` that billing uses: an ACTIVE one, else a PAUSED one. The
        caller's own, never anyone else's.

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

        Raises BillingReconnectRequiredError when none of them is ACTIVE but one is in
        ERROR (the same owner, platform and shop conditions; beside a PAUSED one only for another
        shop, and if it ever held a token: a connection that was refused pays for nothing), and
        returns nothing to use:
        an integration in ERROR is never used here, whatever its token. ERROR is where the
        app puts a store whose token it cannot use (token_manager for a refresh token
        Shopify refused, the health poll and the manual health check for a token that
        cannot be decrypted or that Shopify refused), and the integrations page offers to
        reconnect every integration in ERROR. This returned None for it, as for a store
        that was never connected, so once the token was found unusable every billing route
        answered "declined", "install the app first" or "nothing to cancel" instead of
        asking for the reconnect (R7-D review of BUG-507).

        `changes_plan` (create, cancel), for a caller that named no shop: it raises too when
        another shop than the ACTIVE and PAUSED ones is in ERROR and holds or held a token
        (_held_a_token). The account's one plan can be billed there, and a change made in the
        ACTIVE shop would end the plan here while that charge goes on (BUG-012: a token that
        cannot be read puts its store in ERROR at the first request).
        """
        if user_id is None:
            return None

        active = await self._owned_shopify_integrations(user_id, shop_domain, IntegrationStatus.ACTIVE)
        if active and (shop_domain or not changes_plan):
            return active[0]
        # A pause stops this app's syncs and price pushes, not Shopify's charge (_may_still_bill): the
        # plan that a paused store pays for is still shown, changed and cancelled there (BUG-1141).
        paused = await self._owned_shopify_integrations(user_id, shop_domain, IntegrationStatus.PAUSED)
        usable = [*active, *filter(_held_a_token, paused)]
        in_error = await self._owned_shopify_integrations(user_id, shop_domain, IntegrationStatus.ERROR)
        if usable:
            shops = {self._shop_host_or_none(i.store_url) for i in usable}
            in_error = [i for i in in_error if self._shop_host_or_none(i.store_url) not in shops and _held_a_token(i)]
            if not in_error:
                return usable[0]
        if in_error:
            # The id only: not the integration's error_message, and never its token.
            logger.warning(
                "Billing refused for integration %s: it is in error, so the store must be reconnected",
                in_error[0].id,
            )
            raise BillingReconnectRequiredError(in_error[0])
        return None

    async def _owned_shopify_integrations(
        self, user_id: UUID, shop_domain: str | None, status: IntegrationStatus
    ) -> list[Integration]:
        """The user's Shopify integrations in `status`, of the shop `shop_domain` names (any spelling) if it names one."""
        stmt = select(Integration).where(
            Integration.user_id == user_id,
            Integration.platform == EcommercePlatform.SHOPIFY,
            Integration.status == status,
        )
        result = await self.session.execute(stmt)
        owned = list(result.scalars().all())

        if shop_domain:
            wanted = self._shop_host_or_none(shop_domain)
            owned = [i for i in owned if wanted is not None and self._shop_host_or_none(i.store_url) == wanted]

        return owned

    async def _leaves_the_store_open(self, user_id: UUID | None, shop_domain: str | None) -> bool:
        """
        True for a request that names no shop from an account with several (BUG-825): Shopify
        integrations that are not DISCONNECTED, each shop counted once, without those that never
        held a token (a connection that was refused is in ERROR). The lookup would take any
        ACTIVE one of them, and leave out the one that pays for the plan when it is in ERROR or
        paused.
        """
        if user_id is None or shop_domain:
            return False
        connected = await self.session.execute(
            select(Integration).where(
                Integration.user_id == user_id,
                Integration.platform == EcommercePlatform.SHOPIFY,
                Integration.status != IntegrationStatus.DISCONNECTED,
            )
        )
        shops = {self._shop_host_or_none(row.store_url) for row in connected.scalars().all() if _held_a_token(row)}
        return len(shops - {None}) > 1

    async def _plan_of(self, integration: Integration) -> Subscription | None:
        """The one plan of `integration`'s owner, None without one."""
        plans = await self.session.execute(select(Subscription).where(Subscription.user_id == integration.user_id))
        return plans.scalar_one_or_none()

    async def _other_shops_still_billed(self, integration: Integration, shop: str) -> dict[str | None, Integration]:
        """
        The shops of `integration`'s owner besides `shop` that may still be billed (_may_still_bill),
        each once, with the integration to ask it with: its ACTIVE one, else a PAUSED one, if it has one.
        """
        connections = await self.session.execute(
            select(Integration).where(
                Integration.user_id == integration.user_id,
                Integration.platform == EcommercePlatform.SHOPIFY,
            )
        )
        by_use = {IntegrationStatus.ACTIVE: 0, IntegrationStatus.PAUSED: 1}
        others: dict[str | None, Integration] = {}
        for row in sorted(connections.scalars().all(), key=lambda row: by_use.get(row.status, 2)):
            other = self._shop_host_or_none(row.store_url)
            if other != shop and _may_still_bill(row):
                others.setdefault(other, row)
        return others

    async def _charge_on(self, integration: Integration, shop: str, charge: str, *, quick: bool = False) -> dict | None:
        """
        The subscription `charge` as `shop` knows it, asked with `integration`'s token: None for a
        charge of another shop, and a dict with its status for one of this shop, also when it has
        ended. `quick`: for a store that others wait for, one more try and OTHER_STORE_SECONDS in
        all. The token is not part of that: its refresh must not be cut off.

        Raises what _read_access_token() raises, and BillingCallFailedError when Shopify could not
        be asked or did not answer the question.
        """
        what = "Checking which store the plan is billed on"
        access_token = await self._read_access_token(integration, what, shop)
        retries, timeout, in_all = (1, 5.0, OTHER_STORE_SECONDS) if quick else (2, 15.0, None)
        try:
            async with (
                asyncio.timeout(in_all),
                RetryableClient(shop, "shopify", RetryConfig(max_retries=retries), timeout) as rc,
            ):
                data = await self.shopify._graphql(rc, shop, access_token, CHECK_SUBSCRIPTION_QUERY, {"id": charge})
            return data["node"]
        except Exception as exc:
            _log_failure(what, shop, exc)
            raise BillingCallFailedError() from None

    async def _plan_paid_elsewhere(
        self, integration: Integration, active_here: str | None, *, connected_only: bool = False
    ) -> tuple[PlanPaidIn | None, str | None]:
        """
        Where the plan of `integration`'s owner is billed when it is not on this shop, and the shop
        that pays: ("another_store", <name>.myshopify.com) for another of their shops (BUG-825), or
        ("another_store", None) when several may be it, and ("unconnected_store", None) for one that
        is no longer connected here (BUG-986). The plan goes on there when the subscription of this
        shop is cancelled, or when this shop has none. (None, None) for a plan without a charge,
        with one of this shop, or with one that has ended. `active_here`: this shop's active
        subscription, None without one.

        The plan records its charge (shopify_charge_id), not the shop. So this shop is asked for
        that charge, unless it is `active_here`. Shopify answers null for a charge of another shop,
        and the subscription for one of this shop, also when it has ended. When it is not of this
        shop, the owner's other ACTIVE and PAUSED shops that may still bill the account
        (_may_still_bill) are asked, one after the other, until one knows it. One that cannot be asked
        (another status, no token that works, no answer) may be the one that pays, so it is
        "another_store" then too.
        Without that question two shops named each other once the third, which paid, was deleted
        here, and the plan could be changed in neither.

        `connected_only`: (None, None), without asking, when no other shop may still bill the
        account. For a caller that acts on "another_store" only.

        Raises what _read_access_token() raises, and BillingCallFailedError when Shopify could
        not be asked about this shop.
        """
        plan = await self._plan_of(integration)
        charge = subscription_gid(plan.shopify_charge_id) if plan is not None else None
        if charge is None or charge == subscription_gid(active_here):
            return None, None
        shop = self._get_shop_domain(integration)
        others = await self._other_shops_still_billed(integration, shop)
        if connected_only and not others:
            return None, None
        if await self._charge_on(integration, shop, charge) is not None:
            return None, None

        may_pay = set(others)
        for other, connection in others.items():
            asked = connection.status in (IntegrationStatus.ACTIVE, IntegrationStatus.PAUSED)
            if other is None or not asked or not holds_token(connection):
                continue
            try:
                found = await self._charge_on(connection, other, charge, quick=True)
            except (BillingReconnectRequiredError, BillingCallFailedError):
                continue
            if found is not None:
                ended = found.get("status") in _ENDED_STATUSES
                return (None, None) if ended else ("another_store", other)
            may_pay.remove(other)
        if not may_pay:
            return "unconnected_store", None
        return "another_store", may_pay.pop() if len(may_pay) == 1 else None

    @staticmethod
    def _shop_host_or_none(store_url: str) -> str | None:
        """<name>.myshopify.com for a store URL in any of its stored forms, None if it is not a shop."""
        try:
            return normalize_shop_domain(store_url)
        except InvalidShopDomainError:
            return None

    async def _get_access_token(self, integration: Integration) -> str:
        """The stored access token, refreshed first if it is about to expire (token_manager)."""
        return await get_access_token(self.session, integration, decrypt=credential_reader(integration, decrypt_token))

    async def _read_access_token(self, integration: Integration, what: str, shop: str) -> str:
        """
        The shop's access token (_get_access_token) for the billing request `what` is about
        to send. When there is none to send, the failure is logged (_log_failure) and raised
        as BillingReconnectRequiredError if the stored token cannot be used
        (CredentialsInvalidError: it cannot be read, or Shopify refused to refresh it), else as
        BillingCallFailedError: trying again may help.

        BUG-507: create, cancel and the status read read the token before their error
        handling, so a token that cannot be used answered 500; verify read it inside its own
        and answered "not active", which the billing page showed as a declined charge.
        BUG-012: a store whose token cannot be read is also set to ERROR; left ACTIVE, the
        merchant told to reconnect it could not.
        BUG-726: the transaction ends here, so that no connection is kept while Shopify answers.
        """
        try:
            await self.session.commit()
            return await self._get_access_token(integration)
        except CredentialsInvalidError as exc:
            _log_failure(what, shop, exc)
            reconnect = BillingReconnectRequiredError(integration)
            await self._save_reconnect_required(integration)
            raise reconnect from None
        except Exception as exc:
            _log_failure(what, shop, exc)
            raise BillingCallFailedError() from None

    async def _save_reconnect_required(self, integration: Integration) -> None:
        """Set the store to ERROR and commit; a failure is logged by its type, the answer stays the same."""
        try:
            await record_reconnect_required(self.session, integration)
            await self.session.commit()
        except Exception as exc:
            logger.error("The reconnect state of a store could not be saved (%s)", type(exc).__name__)
            await self._roll_back()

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
        Shopify takes. The callback then activates nothing and sends the merchant back into
        the Shopify admin (its route's _billing_return_target): the app_subscriptions/update
        webhook or the billing status records the charge.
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
            "(BACKEND_URL is %d characters). The return activates nothing: the webhook or the billing status does.",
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

        BUG-825: an account with several Shopify stores has to name the one it means. While
        another of them pays for its plan (_plan_paid_elsewhere), the plan does not become free
        here, and no paid plan is started here: Shopify would bill both (BUG-980). When the store
        that paid is no longer connected, the plan becomes free, and the message says that its
        charge may go on (BUG-986).
        """
        # Validate tier
        plan_config = SHOPIFY_PLANS.get(tier)
        if not plan_config:
            return ShopifySubscribeResponse(
                success=False,
                tier=tier,
                message=f"Invalid tier: {tier}. Must be one of: {list(SHOPIFY_PLANS.keys())}",
            )

        if await self._leaves_the_store_open(user_id, shop_domain):
            return ShopifySubscribeResponse(success=False, tier=tier, message=_NAME_THE_STORE_MESSAGE)

        # Short-circuit: "free" tier = cancel existing subscription + downgrade locally
        if tier == "free":
            try:
                integration = await self._get_shopify_integration(user_id, shop_domain, changes_plan=True)
            except BillingReconnectRequiredError:  # the integration is in ERROR
                return ShopifySubscribeResponse(success=False, tier="free", message=RECONNECT_REQUIRED_MESSAGE)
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
            paid_in = None
            try:
                status_resp, unreadable = await self._read_subscription_status(user_id, shop_domain)
                if unreadable:
                    return ShopifySubscribeResponse(success=False, tier="free", message=unreadable)
                if not status_resp.has_active_subscription:
                    paid_in, _ = await self._plan_paid_elsewhere(integration, None)
                if paid_in == "another_store":
                    return ShopifySubscribeResponse(success=False, tier="free", message=_PAID_BY_ANOTHER_STORE_MESSAGE)
            except BillingReconnectRequiredError:
                return ShopifySubscribeResponse(success=False, tier="free", message=RECONNECT_REQUIRED_MESSAGE)
            except BillingCallFailedError:
                return ShopifySubscribeResponse(success=False, tier="free", message=_STATUS_UNREADABLE_MESSAGE)
            # An active subscription is cancelled, never downgraded past: one Shopify reported
            # without its id came back as unreadable above (R4-D review: it was taken for
            # "nothing to cancel" and the plan moved to free).
            if status_resp.has_active_subscription:
                cancelled = await self.cancel_subscription(prorate=True, user_id=user_id, shop_domain=shop_domain)
                # Only this store's charge ended: the plan goes on when another store pays for it
                # (BUG-825) or it is not paid through Shopify (BUG-1113), and the charge of a store
                # that is no longer connected may go on (BUG-986).
                if not cancelled.success or cancelled.message in (
                    _CANCELLED_HERE_ONLY_MESSAGE,
                    _CANCELLED_NOT_THE_PLAN_MESSAGE,
                    _CANCELLED_AND_PAID_BY_UNCONNECTED_STORE_MESSAGE,
                ):
                    return ShopifySubscribeResponse(success=cancelled.success, tier="free", message=cancelled.message)
            else:
                await self._downgrade_local_subscription(integration)
            unconnected = paid_in == "unconnected_store"
            return ShopifySubscribeResponse(
                success=True,
                confirmation_url=None,
                shopify_subscription_id=None,
                tier="free",
                message=_PAID_BY_UNCONNECTED_STORE_MESSAGE if unconnected else _FREE_NOW_MESSAGE,
            )

        # Find integration
        try:
            integration = await self._get_shopify_integration(user_id, shop_domain, changes_plan=True)
        except BillingReconnectRequiredError:  # the integration is in ERROR
            return ShopifySubscribeResponse(success=False, tier=tier, message=RECONNECT_REQUIRED_MESSAGE)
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
        try:
            # BUG-980: a second charge was started in a store that does not pay for the plan. Asked
            # before the token is read, which ends the transaction this opens (BUG-726).
            paid_in, _ = await self._plan_paid_elsewhere(integration, None, connected_only=True)
            if paid_in == "another_store":
                return ShopifySubscribeResponse(success=False, tier=tier, message=_PAID_BY_ANOTHER_STORE_MESSAGE)
            access_token = await self._read_access_token(integration, "Creating the Shopify subscription", shop)
        except BillingReconnectRequiredError:
            return ShopifySubscribeResponse(success=False, tier=tier, message=RECONNECT_REQUIRED_MESSAGE)
        except BillingCallFailedError:
            return ShopifySubscribeResponse(success=False, tier=tier, message=_CREATE_FAILED_MESSAGE)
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
                logger.error(f"Shopify billing error for {shop}: {len(user_errors)} userErrors in the answer")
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
            await self._read_settings_again(integration)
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
            return ShopifySubscribeResponse(success=False, tier=tier, message=_CREATE_FAILED_MESSAGE)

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
            Tuple of (is_active, tier, shopify_subscription_gid): what Shopify reported, or
            (False, None, None) when there is nothing to ask about (no charge id, no
            integration of this user for the shop, a store that is not a shop).

        Raises (BUG-507: both were (False, None, None), "not active", which POST /verify
        answered as a declined charge):
            BillingReconnectRequiredError: the shop's stored access token cannot be used, or
                the user's integration of the shop is in ERROR (_get_shopify_integration);
                nothing was asked.
            BillingCallFailedError: Shopify could not be asked, or its answer could not be
                read (or the local subscription not activated): nothing is known.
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

        # A token that cannot be decrypted (stored under another ENCRYPTION_KEY, the Bug 313.01
        # situation) or refreshed is a charge that could not be verified (BUG-361 follow-up),
        # raised as such (BUG-507): Shopify's return to GET /callback still forwards the
        # merchant to the billing page (complete_billing_return), and POST /verify asks them to
        # reconnect the store or to try again instead of reporting the charge declined.
        access_token = await self._read_access_token(integration, "Verifying the Shopify subscription", shop)

        try:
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
            raise BillingCallFailedError() from None

    async def complete_billing_return(
        self, charge_id: str, shop: str | None, state: str | None
    ) -> Literal["activated", "not_active", "not_verified", "reconnect_required", "state_refused"]:
        """
        Shopify's redirect to the returnUrl after the merchant approved a charge, which may
        come without a session (BUG-361): activate the local subscription if the request's
        state holds and Shopify reports the charge ACTIVE.

        1. The state must hold (read_billing_return_state): made by this API for this shop
           and still valid. Otherwise nothing is looked up and nothing is sent:
           "state_refused".
        2. The charge is then verified exactly as POST /verify verifies it for a signed-in
           user, for the user and the shop the state names (verify_subscription): only that
           user's ACTIVE or PAUSED integration of that shop, its own stored token, node(id:) on
           Shopify, and the local subscription activated only if Shopify answers ACTIVE:
           "activated", else "not_active". When the charge could not be verified (BUG-507):
           "reconnect_required" for a stored token that cannot be used or an integration in
           ERROR, "not_verified" when Shopify could not be asked or its answer could not be
           read.
        """
        returned = read_billing_return_state(state, shop)
        if returned is None:
            # A fixed text: the state and the shop are whatever the request carried.
            logger.warning("Billing return: the state does not hold (altered, expired or of another shop)")
            return "state_refused"
        try:
            is_active, _tier, _gid = await self.verify_subscription(
                charge_id=charge_id, shop_domain=returned.shop, user_id=returned.user_id
            )
        except BillingReconnectRequiredError:
            return "reconnect_required"
        except BillingCallFailedError:
            return "not_verified"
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

        Raises BillingReconnectRequiredError when the shop's stored access token cannot be
        used, or the caller's integration of the shop is in ERROR: only reconnecting the store
        helps, and GET /status says so (BUG-507; it was a 500, and "no active subscription"
        for an integration in ERROR).

        Records the approved charge the caller's integration started when Shopify's answer
        lists it as active and nothing recorded it (R9-G; _record_pending_charge): the repair
        for an approval whose browser never came back and whose webhook could not confirm it.
        From the same answer: no request more than before. Whatever that comes to, the status
        is answered as before.

        Then says where the account's plan is paid when this store does not pay for it
        (_with_where_the_plan_is_paid; BUG-980, BUG-986).
        """
        read = await self._read_subscriptions(user_id, shop_domain)
        if read.unreadable is not None or read.integration is None:
            return read.status
        if read.active:
            recorded = await self._record_pending_charge(read.integration, read.shop, read.active)
            if recorded == "not_confirmed":  # the database failed, and the rollback expired the integration
                return read.status
        return await self._with_where_the_plan_is_paid(read)

    async def _with_where_the_plan_is_paid(self, read: _SubscriptionsRead) -> ShopifyBillingStatusResponse:
        """
        The status in `read`, an answer read in full, with plan_paid_in, account_tier and
        paying_store when this store does not pay for the account's plan (_plan_paid_elsewhere),
        or when that plan is paid with MNEE: a plan chosen here would replace it (BUG-1114).
        Shopify is asked more only if the plan has another charge than this store's active one:
        this store for it, then the account's other stores in use until one knows it. Never
        raises: a failure is logged by its type, and the status is answered without the three.
        """
        try:
            paid_in, store = await self._plan_paid_elsewhere(read.integration, read.status.shopify_subscription_id)
            plan = await self._plan_of(read.integration)
            if paid_in is None:
                if not _paid_with_mnee(plan) or plan.status != "active":
                    return read.status
                return read.status.model_copy(update={"plan_paid_in": "outside_shopify", "account_tier": plan.tier})
            # What the charge pays for: until BUG-1113 a change of plan under Payments (MNEE) left it.
            tier = self._tier_from_plan_name(plan.shopify_plan_name or "") or plan.tier
            return read.status.model_copy(update={"plan_paid_in": paid_in, "paying_store": store, "account_tier": tier})
        except Exception as exc:
            logger.warning("Billing status for %s without where the plan is paid (%s)", read.shop, type(exc).__name__)
            await self._roll_back()
            return read.status

    async def _read_subscription_status(
        self,
        user_id: UUID | None,
        shop_domain: str | None,
    ) -> tuple[ShopifyBillingStatusResponse, str | None]:
        """
        What Shopify reports about the caller's subscription (_read_subscriptions), as
        get_subscription_status() answers it, and the message for the merchant when it could
        not be read. What changes the plan (the change to Free, cancel) reads it here; it
        records nothing.
        """
        read = await self._read_subscriptions(user_id, shop_domain)
        return read.status, read.unreadable

    async def _read_subscriptions(self, user_id: UUID | None, shop_domain: str | None) -> _SubscriptionsRead:
        """
        What Shopify reports about the caller's subscription, as get_subscription_status()
        answers it, and None; or, when Shopify could not be asked or its answer could not be
        read, "no active subscription" and the message for the merchant
        (_NOT_A_SHOP_MESSAGE, _STATUS_UNREADABLE_MESSAGE). Without an integration there is
        nothing to ask: no active subscription, and None.

        An answer reads as "no active subscription" only when Shopify returned the
        installation with an empty activeSubscriptions list: nothing else proves that there
        is no charge to cancel before the local plan moves to free (BUG-488). An active
        subscription Shopify gave no id for is returned as read, with
        _STATUS_UNREADABLE_MESSAGE: it cannot be cancelled, and it does not prove there is
        nothing to cancel either (R4-D review).

        Raises BillingReconnectRequiredError when the shop's stored access token cannot be
        used, or the caller's integration of the shop is in ERROR (_get_shopify_integration;
        nothing was asked; BUG-507). An access token that could not be had for another
        reason is an answer that could not be had: _STATUS_UNREADABLE_MESSAGE.

        Returned as a _SubscriptionsRead: an answer read in full (no message) also carries the
        integration, its shop and Shopify's list.
        """
        no_subscription = ShopifyBillingStatusResponse(has_active_subscription=False)
        integration = await self._get_shopify_integration(user_id, shop_domain)
        if not integration:
            return _SubscriptionsRead(no_subscription)

        try:
            shop = self._get_shop_domain(integration)
        except InvalidShopDomainError:
            logger.warning(f"Billing refused for integration {integration.id}: store URL is not a Shopify shop domain")
            return _SubscriptionsRead(no_subscription, _NOT_A_SHOP_MESSAGE)
        try:
            access_token = await self._read_access_token(integration, "Checking the Shopify subscription", shop)
        except BillingCallFailedError:
            return _SubscriptionsRead(no_subscription, _STATUS_UNREADABLE_MESSAGE)

        try:
            active_subs = await self._fetch_active_subscriptions(shop, access_token)
            if active_subs is None:
                logger.warning(f"Subscription status for {shop}: Shopify's answer has no list of active subscriptions")
                return _SubscriptionsRead(no_subscription, _STATUS_UNREADABLE_MESSAGE)

            if not active_subs:
                return _SubscriptionsRead(no_subscription, None, integration, shop, active_subs)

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

            status = ShopifyBillingStatusResponse(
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
            )
            if not status.shopify_subscription_id:
                # AppSubscription.id is ID! in the schema: an answer that cannot be fully read.
                logger.warning(
                    "Subscription status for %s: Shopify reported an active subscription without its id", shop
                )
                return _SubscriptionsRead(status, _STATUS_UNREADABLE_MESSAGE)
            return _SubscriptionsRead(status, None, integration, shop, active_subs)

        except Exception as e:
            _log_failure("Checking the Shopify subscription", shop, e)
            return _SubscriptionsRead(no_subscription, _STATUS_UNREADABLE_MESSAGE)

    async def _fetch_active_subscriptions(
        self, shop: str, access_token: str, *, max_retries: int = 2, timeout: float = 15.0
    ) -> list | None:
        """
        One request for the app's active subscriptions on `shop`
        (currentAppInstallation.activeSubscriptions, [AppSubscription!]! in Admin API 2026-01):
        the list Shopify answered, None for an answer without one. Raises what _graphql raises.
        """
        async with RetryableClient(shop, "shopify", RetryConfig(max_retries=max_retries), timeout) as rc:
            data = await self.shopify._graphql(
                rc,
                shop,
                access_token,
                ACTIVE_SUBSCRIPTIONS_QUERY,
            )
        installation = data.get("currentAppInstallation")
        active = installation.get("activeSubscriptions") if isinstance(installation, dict) else None
        return active if isinstance(active, list) else None

    # =========================================================================
    # RECORDING AN APPROVED CHARGE WITHOUT THE BROWSER (R9-G)
    # =========================================================================

    async def activate_approved_charge(self, charge_id: object, integrations: Iterable[Integration]) -> ChargeRecording:
        """
        The app_subscriptions/update webhook's ACTIVE for a charge no local subscription
        holds (R9-G): record it if the shop's integration started it and Shopify confirms it
        (the rules above _pending_charge). Never raises: every failure is logged by its type
        and leaves everything as it was, the pending charge id included, for GET /status.

        `charge_id`: the payload's admin_graphql_api_id, the GID or its number. Nothing else
        of the payload is used. `integrations`: the shop's Shopify integrations that hold a
        token (the webhook's own lookup); only the one that started the charge is used.

        One request to Shopify at most, given up after WEBHOOK_CONFIRMATION_SECONDS and not
        retried: Shopify wants the webhook answered within 5 seconds. Reading the token may
        take longer when it has to be refreshed first (token_manager).
        """
        gid = subscription_gid(charge_id)
        if gid is None:
            return "not_started_here"
        started = [integration for integration in integrations if _pending_charge(integration) == gid]
        if not started:
            return "not_started_here"
        owned = [integration for integration in started if integration.user_id is not None]
        if not owned:
            logger.warning("Approved Shopify subscription %s: only an unclaimed integration started it", gid)
            return "unclaimed"
        if len({integration.user_id for integration in owned}) > 1:
            logger.warning("Approved Shopify subscription %s: integrations of several accounts hold it", gid)
            return "refused"
        # A paused store too: a pause does not end the charge (_get_shopify_integration, BUG-1141).
        usable = [i for i in owned if i.status in (IntegrationStatus.ACTIVE, IntegrationStatus.PAUSED)]
        if not usable:
            # ERROR above all: its token is never read here (as _get_shopify_integration).
            logger.warning(
                "Approved Shopify subscription %s: integration %s that started it is not connected; "
                "left for GET /status once it is",
                gid,
                owned[0].id,
            )
            return "integration_not_active"
        integration = usable[0]

        try:
            shop = self._get_shop_domain(integration)
        except InvalidShopDomainError:
            logger.warning(f"Billing refused for integration {integration.id}: store URL is not a Shopify shop domain")
            return "not_confirmed"
        what = "Confirming an approved Shopify subscription"
        try:
            access_token = await self._read_access_token(integration, what, shop)
        except BillingReconnectRequiredError:
            return "reconnect_required"
        except BillingCallFailedError:
            return "not_confirmed"
        try:
            listed = await asyncio.wait_for(
                self._fetch_active_subscriptions(
                    shop, access_token, max_retries=0, timeout=WEBHOOK_CONFIRMATION_SECONDS
                ),
                timeout=WEBHOOK_CONFIRMATION_SECONDS,
            )
        except Exception as exc:
            _log_failure(what, shop, exc)
            return "not_confirmed"
        if listed is None:
            logger.warning("%s for %s: Shopify's answer has no list of active subscriptions", what, shop)
            return "not_confirmed"
        return await self._record_charge(integration, shop, gid, listed)

    async def _record_pending_charge(self, integration: Integration, shop: str, listed: list) -> ChargeRecording:
        """
        GET /status's part (R9-G): record the charge `integration` started if `listed`, the
        active subscriptions Shopify just answered for its shop, holds it. Never raises.
        """
        gid = _pending_charge(integration)
        if gid is None:
            return "not_started_here"
        outcome = await self._record_charge(integration, shop, gid, listed)
        logger.info("Billing status for %s: the subscription %s this store started: %s", shop, gid, outcome)
        return outcome

    async def _record_charge(self, integration: Integration, shop: str, gid: str, listed: list) -> ChargeRecording:
        """
        Record the charge `gid` that `integration` started, as Shopify lists it in `listed`
        (its active subscriptions on `shop`, read with this integration's token), through
        _activate_local_subscription() as verify_subscription() does. The checks are the rules
        above _pending_charge. Never raises: a database failure is rolled back and logged by
        its type, and nothing changes.
        """
        reported = next(
            (entry for entry in listed if isinstance(entry, dict) and subscription_gid(entry.get("id")) == gid), None
        )
        if reported is None or reported.get("status") != "ACTIVE":
            return "not_active"
        is_test = reported.get("test")
        if not isinstance(is_test, bool) or (is_test and not self._is_test):
            # A test charge is not paid: never a plan in production. Boolean! in the schema.
            logger.warning(
                "Approved Shopify subscription %s for %s: a test charge or an unreadable test flag", gid, shop
            )
            return "refused"
        plan_name = reported.get("name")
        tier = _paid_tier_named(plan_name)
        if tier is None:
            logger.warning("Approved Shopify subscription %s for %s: its name is not one of the paid plans", gid, shop)
            return "refused"
        user_id = integration.user_id
        if user_id is None:
            return "unclaimed"
        period_end = reported.get("currentPeriodEnd")
        trial_days = reported.get("trialDays")

        try:
            number = gid.removeprefix(_SUBSCRIPTION_GID_PREFIX)
            holders = await self.session.execute(
                select(Subscription.id).where(Subscription.shopify_charge_id.in_([gid, number]))
            )
            if holders.first() is not None:
                return "already_recorded"
            current = (
                await self.session.execute(select(Subscription).where(Subscription.user_id == user_id))
            ).scalar_one_or_none()
            if _lowers_the_plan(current, tier) and not await self._shopify_ended_the_held_plan(
                current, integration, shop, listed
            ):
                logger.warning(
                    "Approved Shopify subscription %s for %s: not recorded, %s would lower a plan Shopify may "
                    "still bill or replace one Shopify billing does not know",
                    gid,
                    shop,
                    tier,
                )
                return "refused"
            await self._activate_local_subscription(
                integration=integration,
                tier=tier,
                shopify_subscription_id=gid,
                plan_name=plan_name,
                is_test=is_test,
                trial_days=trial_days if isinstance(trial_days, int) else None,
                current_period_end=period_end if isinstance(period_end, str) else None,
            )
        except Exception as exc:
            logger.error(
                "Recording the approved Shopify subscription %s for %s failed (%s); nothing was changed",
                gid,
                shop,
                type(exc).__name__,
            )
            await self._roll_back()
            return "not_confirmed"
        logger.info("Recorded the approved Shopify subscription %s for %s (%s), as Shopify lists it", gid, shop, tier)
        return "activated"

    async def _shopify_ended_the_held_plan(
        self, current: Subscription, integration: Integration, shop: str, listed: list
    ) -> bool:
        """
        True when recording a lower plan only records what Shopify already did (R9-G review):
        the account's plan is a Shopify billing tier billed as a charge, `listed` (the app's
        active subscriptions Shopify just answered for `shop`) no longer holds that charge
        (_held_charge_ended), and that charge can only be on `shop`: the account (the owner of
        `integration`) has no Shopify integration of another shop that holds or held a token
        (_held_a_token, as app/uninstalled decides which plans a shop bills). A charge on
        another shop is never in this shop's list, so its absence there proves nothing.
        """
        if _plan_price(current.tier) is None or not _held_charge_ended(current, listed):
            return False
        connections = await self.session.execute(
            select(Integration).where(
                Integration.user_id == integration.user_id,
                Integration.platform == EcommercePlatform.SHOPIFY,
            )
        )
        return not any(
            self._shop_host_or_none(row.store_url) != shop and _held_a_token(row) for row in connections.scalars().all()
        )

    async def _roll_back(self) -> None:
        """Undo this session's uncommitted changes after a failed recording; a failure here is logged by its type."""
        try:
            await self.session.rollback()
        except Exception as exc:
            logger.error("Rolling back a failed subscription recording failed too (%s)", type(exc).__name__)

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

        The subscription to cancel is read as the change to free reads it
        (_read_subscription_status, BUG-507): subscriptions Shopify's answer did not tell are
        no longer "No active Shopify subscription to cancel.", and a stored token that cannot
        be used (it was a 500), or an integration in ERROR, asks for the store to be
        reconnected.

        BUG-825: an account with several Shopify stores has to name the one it means. Its plan
        stays as it is when another of them pays for it (_plan_paid_elsewhere), or while a time
        paid with MNEE runs (_paid_with_mnee): only this store's subscription ends. When the plan
        was paid through a store that is no longer connected, it becomes free, and the message
        says that its charge may go on (BUG-986).
        """
        if await self._leaves_the_store_open(user_id, shop_domain):
            return ShopifyCancelResponse(success=False, message=_NAME_THE_STORE_MESSAGE)

        # First get the current active subscription ID from Shopify
        try:
            status, unreadable = await self._read_subscription_status(user_id, shop_domain)
        except BillingReconnectRequiredError:
            return ShopifyCancelResponse(success=False, message=RECONNECT_REQUIRED_MESSAGE)
        if unreadable:
            return ShopifyCancelResponse(success=False, message=unreadable)
        if not status.has_active_subscription or not status.shopify_subscription_id:
            return ShopifyCancelResponse(
                success=False,
                message="No active Shopify subscription to cancel.",
            )

        try:
            integration = await self._get_shopify_integration(user_id, shop_domain, changes_plan=True)
        except BillingReconnectRequiredError:  # put in ERROR since the subscription was read
            return ShopifyCancelResponse(success=False, message=RECONNECT_REQUIRED_MESSAGE)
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
        try:
            access_token = await self._read_access_token(integration, "Cancelling the Shopify subscription", shop)
            paid_in, _ = await self._plan_paid_elsewhere(integration, status.shopify_subscription_id)
        except BillingReconnectRequiredError:
            return ShopifyCancelResponse(success=False, message=RECONNECT_REQUIRED_MESSAGE)
        except BillingCallFailedError:
            return ShopifyCancelResponse(success=False, message=_CANCEL_FAILED_MESSAGE)

        try:
            await self.session.commit()  # _plan_paid_elsewhere read again (BUG-726)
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

            logger.info(f"Cancelled Shopify subscription for {shop}")
            if paid_in == "another_store":
                return ShopifyCancelResponse(success=True, message=_CANCELLED_HERE_ONLY_MESSAGE, status="cancelled")
            if _paid_with_mnee(await self._plan_of(integration)):
                return ShopifyCancelResponse(success=True, message=_CANCELLED_NOT_THE_PLAN_MESSAGE, status="cancelled")

            # Downgrade local subscription to free
            await self._downgrade_local_subscription(integration)

            message = "Subscription cancelled successfully."
            if paid_in == "unconnected_store":
                message = _CANCELLED_AND_PAID_BY_UNCONNECTED_STORE_MESSAGE
            return ShopifyCancelResponse(success=True, message=message, status="cancelled")

        except Exception as e:
            _log_failure("Cancelling the Shopify subscription", shop, e)
            return ShopifyCancelResponse(success=False, message=_CANCEL_FAILED_MESSAGE)

    # =========================================================================
    # LOCAL SUBSCRIPTION MANAGEMENT
    # =========================================================================

    async def _read_settings_again(self, integration: Integration) -> None:
        """
        The store's `settings` as they are by now, its row locked until the commit. They are written
        whole: what a sync or an unlink noted there while Shopify answered went with the old ones
        (BUG-1133). The lock is the one an UPDATE takes, which does not wait for the links a sync inserts.
        """
        await self.session.refresh(integration, attribute_names=["settings"], with_for_update={"key_share": True})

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

        # Before the plan is changed: an uninstall writes the store and then the plan too, so the two
        # cannot wait for each other.
        await self._read_settings_again(integration)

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

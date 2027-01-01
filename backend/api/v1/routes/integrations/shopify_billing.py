"""
Shopify Billing API Routes

Endpoints for Shopify-native app subscription billing.
Separate from MNEE payment routes — these handle Shopify App Store billing.

Plans:
  - Free         ($0/mo)   — no Shopify recurring charge created
  - Starter      ($29/mo)  — 14-day free trial via appSubscriptionCreate
  - Professional ($99/mo)  — 14-day free trial via appSubscriptionCreate

Flow:
  1. GET  /plans         → list available plans including Free/$0 (public)
  2. POST /subscribe     → create subscription → returns confirmationUrl
  3. [Merchant approves on Shopify → Shopify sends the browser to GET /callback (the
     returnUrl) with charge_id; no login needed: it activates the plan when the returnUrl's
     signed state holds and Shopify reports the charge ACTIVE, then sends the browser back
     into the shop's Shopify admin, to the app (BUG-601)]
  4. POST /verify        → frontend calls this with charge_id to confirm activation
  5. GET  /status        → check active billing status
  6. POST /change-plan   → upgrade/downgrade between Free, Starter, Professional
  7. POST /cancel        → cancel subscription (downgrades to Free)

One plan covers all Shopify stores of an account, and Shopify bills it in one of them: the
other stores start no charge of their own, and their status says which store pays (BUG-980).
"""

import logging
import re
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.deps import get_current_user
from core.rate_limit import READ_RATE_LIMIT, WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.user import User
from schemas.shopify_billing import (
    SHOPIFY_PLANS,
    ShopifyBillingCallbackResponse,
    ShopifyBillingStatusResponse,
    ShopifyCancelRequest,
    ShopifyCancelResponse,
    ShopifyPlanChangeRequest,
    ShopifyPlanInfo,
    ShopifyPlansListResponse,
    ShopifySubscribeRequest,
    ShopifySubscribeResponse,
)
from services.integration.exceptions import CredentialsInvalidError, IntegrationError
from services.integration.shopify_auth import is_shop_host
from services.integration.shopify_billing import ShopifyBillingService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/shopify/billing", tags=["shopify-billing"])

# A Shopify charge id is either the bare number or the AppSubscription GID. ASCII digits
# only, matched whole (fullmatch): "\d" also took other scripts' digits, and "$" a trailing
# newline.
_CHARGE_ID_RE = re.compile(r"(?:gid://shopify/AppSubscription/)?[0-9]{1,20}")

# POST /verify's answer when Shopify could not be asked whether the charge is active, or its
# answer could not be read (BUG-507): nothing is known, so the charge is not "declined".
_VERIFY_FAILED_MESSAGE = "Could not verify your subscription with Shopify right now. Please try again."


# =============================================================================
# Verify Request Schema (inline — only used by this route)
# =============================================================================


class ShopifyVerifyRequest(BaseModel):
    """Request to verify a charge after Shopify approval redirect."""

    charge_id: str = Field(..., description="Numeric charge ID from Shopify callback URL")
    shop_domain: str | None = Field(
        default=None,
        description="Shop domain (auto-detected if not provided)",
    )


# =============================================================================
# PUBLIC ENDPOINTS (no auth required)
# =============================================================================


@router.get("/plans", response_model=ShopifyPlansListResponse)
async def list_shopify_plans():
    """
    List available Shopify billing plans.

    Returns all three tiers:
      - Free ($0/mo): no Shopify recurring charge is created for this tier
      - Starter ($29/mo): recurring charge with 14-day free trial
      - Professional ($99/mo): recurring charge with 14-day free trial

    No auth required — this can be called from the embedded app
    before the merchant has logged in, to display pricing.
    """
    # SHOPIFY_PLANS holds all three tiers, Free included. Free has no Shopify
    # subscription — it is listed for display only — so it must not be prepended
    # here as well, or the billing page shows it twice.
    plans = [
        ShopifyPlanInfo(
            tier=plan.tier,
            name=plan.name,
            price_monthly=float(plan.price_amount),
            trial_days=plan.trial_days,
            product_limit=plan.product_limit,
            features=plan.features,
        )
        for plan in SHOPIFY_PLANS.values()
    ]
    return ShopifyPlansListResponse(plans=plans)


# =============================================================================
# AUTHENTICATED ENDPOINTS
# =============================================================================
#
# Each of these hands the billing service the signed-in user's id. The service resolves
# an integration that this user owns and nothing else: `shop_domain` in a request only
# chooses among the caller's own shops (services/integration/shopify_billing.py).
# GET /callback is the one route here without a login: it hands the service the user a
# returnUrl's signed state names instead (see shopify_billing_callback).


@router.post("/subscribe", response_model=ShopifySubscribeResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def create_shopify_subscription(
    request: Request,
    data: ShopifySubscribeRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Create a Shopify recurring subscription.

    Supported paid tiers (both include a 14-day free trial):
      - starter      ($29/mo)
      - professional ($99/mo)

    For the free tier no Shopify charge is created — the subscription is
    activated locally without a confirmationUrl redirect.

    Returns a confirmation_url to redirect the merchant to Shopify's
    billing approval page. After approval, Shopify redirects back to
    the frontend with a charge_id param.

    400 when another of the caller's Shopify stores pays for the plan (BUG-825): it is changed
    in that store, and a paid plan here would be a second charge (BUG-980). The free tier still
    ends a subscription this store has of its own. When the plan was paid through a store that
    is no longer connected here, its message says that Shopify may go on billing that store
    (BUG-986).
    """
    service = ShopifyBillingService(db)
    result = await service.create_subscription(
        tier=data.tier,
        user_id=current_user.id,
        shop_domain=data.shop_domain,
    )

    if not result.success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.message,
        )

    return result


@router.post("/verify", response_model=ShopifyBillingCallbackResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def verify_shopify_charge(
    request: Request,
    data: ShopifyVerifyRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Verify a Shopify charge after the merchant approves it.

    Called by the frontend when the billing page loads with a charge_id
    query param (Shopify redirects back to the app URL after approval).
    Confirms the subscription is ACTIVE via GraphQL and updates
    the local Subscription record.

    status "declined" for a charge Shopify reported not active or does not know in that store and,
    without asking Shopify, for a charge id that cannot be read and for a named store that the account
    has not connected, or has disconnected. A charge that could not be verified is status "error" with
    a fixed text (BUG-507; it was "declined", which the billing page shows as "Subscription Not
    Approved"): reconnect the store when its stored access token cannot be used or its integration is
    in ERROR, name the store when the account has several (BUG-825) or none that is connected, try
    again when Shopify could not be asked or its answer could not be read.
    """
    shop_domain = data.shop_domain
    service = ShopifyBillingService(db)

    # If no shop_domain provided, find it from the user's integration
    if not shop_domain:
        # A charge belongs to one store: any other one answers that it knows no such charge.
        if await service._leaves_the_store_open(user_id=current_user.id, shop_domain=None):
            return ShopifyBillingCallbackResponse(
                success=False,
                status="error",
                message=ShopifyBillingService.NAME_THE_STORE_MESSAGE,
            )
        try:
            integration = await service._get_shopify_integration(user_id=current_user.id)
        except CredentialsInvalidError:  # BillingReconnectRequiredError: their integration is in ERROR
            return ShopifyBillingCallbackResponse(
                success=False,
                status="error",
                message=ShopifyBillingService.RECONNECT_REQUIRED_MESSAGE,
            )
        if integration:
            shop_domain = integration.store_url

    if not shop_domain:
        return ShopifyBillingCallbackResponse(
            success=False,
            status="error",
            message="No shop domain found. Please provide shop_domain.",
        )

    # user_id: the charge is only ever verified on an integration the caller owns.
    try:
        is_active, tier, _gid = await service.verify_subscription(
            charge_id=data.charge_id,
            shop_domain=shop_domain,
            user_id=current_user.id,
        )
    except CredentialsInvalidError:  # BillingReconnectRequiredError: nothing was asked
        return ShopifyBillingCallbackResponse(
            success=False,
            status="error",
            message=ShopifyBillingService.RECONNECT_REQUIRED_MESSAGE,
        )
    except IntegrationError:  # BillingCallFailedError: what Shopify would say is not known
        return ShopifyBillingCallbackResponse(success=False, status="error", message=_VERIFY_FAILED_MESSAGE)

    if is_active:
        return ShopifyBillingCallbackResponse(
            success=True,
            status="active",
            tier=tier,
            message=f"Subscription activated: {tier} plan",
        )
    else:
        return ShopifyBillingCallbackResponse(
            success=False,
            status="declined",
            tier=tier,
            message="Subscription was not approved or is not yet active.",
        )


@router.get("/callback")
@limiter.limit(WRITE_RATE_LIMIT)
async def shopify_billing_callback(
    request: Request,
    charge_id: str,
    shop: str | None = None,
    state: str | None = None,
    db: AsyncSession = Depends(get_session),
):
    """
    Shopify's returnUrl: where the merchant's browser lands after approving a charge
    (create_subscription builds it: ?shop=..&state=.., and Shopify adds charge_id).

    No login (BUG-361). It used to require one (get_current_user), and the browser coming
    back from Shopify may carry no session for this API: the embedded app keeps its
    session inside the Shopify admin's frame, and many browsers block the cookie there. So
    the merchant got 401 right after approving. A session is not looked at now; what the
    request may do comes from its `state`:

      * a state this API signed for the user and the shop, less than an hour old: the
        charge is verified with Shopify, with that shop's stored token, and the local
        subscription activated only if Shopify reports it ACTIVE
        (ShopifyBillingService.complete_billing_return);
      * no state (a returnUrl made before the state existed, or one the state would have
        made longer than Shopify's 255 characters), or one that does not hold (altered,
        expired, another shop's): nothing is looked up or sent.

    Either way the browser is then sent back into the shop's Shopify admin, to the app
    (BUG-601, the return half; _billing_return_target). Without a shop or without
    SHOPIFY_CLIENT_ID it goes to the frontend's billing page with charge_id only. A charge
    this route does not activate is recorded by the app_subscriptions/update webhook or
    GET /status (R9-G), or by POST /verify from a billing page that has charge_id.
    The redirect goes to the admin or to FRONTEND_URL only, with validated values.

    So does a return whose verification failed for another reason (BUG-361 follow-up): a
    stored token that cannot be decrypted (another ENCRYPTION_KEY, Bug 313.01) or a database
    error used to answer 500 to the merchant who had just approved the charge.
    """
    # Validate charge_id: the AppSubscription's number or its GID
    if not _CHARGE_ID_RE.fullmatch(charge_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid charge_id format",
        )

    # Validate shop domain if provided: <name>.myshopify.com, nothing around it
    if shop:
        shop = shop.lower()
        if not is_shop_host(shop):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid shop domain format",
            )

    if state is not None:
        try:
            outcome = await ShopifyBillingService(db).complete_billing_return(
                charge_id=charge_id, shop=shop or None, state=state
            )
        except Exception as exc:
            # The merchant approved a charge on Shopify: whatever failed here (the database,
            # say), they are still sent on as for any return (into the admin, BUG-601), not
            # to a 500 (BUG-361 follow-up); the webhook or GET /status records the charge.
            # The exception's type only: neither its text nor a traceback, whose frames hold
            # the signed state.
            logger.error(
                "Shopify billing return for charge %s failed (%s); sending the browser on",
                charge_id,
                type(exc).__name__,
            )
        else:
            logger.info("Shopify billing return for charge %s: %s", charge_id, outcome)

    return RedirectResponse(url=_billing_return_target(charge_id, shop), status_code=status.HTTP_302_FOUND)


def _billing_return_target(charge_id: str, shop: str | None) -> str:
    """
    Where the browser goes after a billing return (BUG-601, the return half).

    With a shop: the app inside that shop's Shopify admin,
    https://admin.shopify.com/store/<store name>/apps/<SHOPIFY_CLIENT_ID>, as the OAuth
    callback does for a flow Shopify started (oauth.py, _back_into_the_admin). The return used
    to go to FRONTEND_URL/settings/billing at top level, outside the admin, where the
    standalone billing view ignores charge_id. A fixed host and two values the server
    controls: the store name of `shop`, which the caller validated as a lower-case shop host,
    and the app's client ID, escaped as one path segment. Nothing of the request's query.

    No page path and no query are added. The app's address in the admin is the
    application_url of shopify.app.toml, today the backend's install route: whether the admin
    appends a path to it, and whether it passes a query on to the frame, is not documented
    (design 3.9 item 3), and a parameter Shopify did not sign would fail the signature check
    of the install route. Activation does not depend on the landing page: this route, the
    app_subscriptions/update webhook and GET /status record the charge.

    Without a shop (no store name) or without SHOPIFY_CLIENT_ID: the billing page of the
    frontend with charge_id. Not with the shop, which it had until 2026-12-23: App Bridge, which
    every page of the frontend loads, moves a top-level page whose address names a shop into the
    Shopify admin, where charge_id is not known to arrive in the app's frame. Nothing on that
    page reads the shop from its address: the billing view inside the admin has it from the
    verified session, the standalone one does not use it, and POST /verify without a shop takes
    the signed-in user's integration.
    """
    client_id = (settings.SHOPIFY_CLIENT_ID or "").strip()
    if shop and client_id:
        store_name = shop.removesuffix(".myshopify.com")
        return f"https://admin.shopify.com/store/{store_name}/apps/{quote(client_id, safe='')}"
    if shop:
        logger.warning(
            "Shopify billing return: SHOPIFY_CLIENT_ID is not set, so the browser is sent to the "
            "frontend's billing page instead of back into the Shopify admin"
        )
    query = urlencode({"charge_id": charge_id}, quote_via=quote)
    return f"{settings.FRONTEND_URL}/settings/billing?{query}"


@router.get("/status", response_model=ShopifyBillingStatusResponse)
@limiter.limit(READ_RATE_LIMIT)
async def get_shopify_billing_status(
    request: Request,
    shop_domain: str | None = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Check the current Shopify billing status.

    Queries Shopify's activeSubscriptions for the authoritative
    subscription state (not our local DB copy).

    400 with a fixed text asking to reconnect the store when its stored access token cannot
    be used (BUG-507; it was a 500), or its integration is in ERROR (it was "no active
    subscription").

    From the same answer, it records the charge the caller's store started and Shopify lists
    as active when nothing recorded it yet (R9-G: an approval whose browser never came back to
    POST /verify and that the app_subscriptions/update webhook could not confirm). The answer
    is the same either way.

    When this store does not pay for the account's plan, plan_paid_in says who does: another
    store of the account ("another_store", BUG-980), which paying_store names unless several may
    be it and Shopify could not be asked, or one that is no longer connected here
    ("unconnected_store", BUG-986). A plan paid with MNEE is "outside_shopify" (BUG-1114).
    account_tier is the plan that is paid there. All three are null otherwise, and when this
    store could not be asked about it.
    """
    service = ShopifyBillingService(db)
    try:
        return await service.get_subscription_status(
            user_id=current_user.id,
            shop_domain=shop_domain,
        )
    except CredentialsInvalidError:  # BillingReconnectRequiredError: nothing was asked
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ShopifyBillingService.RECONNECT_REQUIRED_MESSAGE,
        ) from None


@router.post("/change-plan", response_model=ShopifySubscribeResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def change_shopify_plan(
    request: Request,
    data: ShopifyPlanChangeRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Change Shopify plan (upgrade or downgrade).

    Supported transitions:
      - Any tier → starter ($29/mo, 14-day free trial)
      - Any tier → professional ($99/mo, 14-day free trial)
      - Any paid tier → free ($0/mo, cancels existing Shopify charge)

    Creates a new subscription with APPLY_IMMEDIATELY replacement
    behavior. Merchant must approve the new charge via Shopify for
    paid tiers (starter/professional).

    400, as for /subscribe, when another of the caller's Shopify stores pays for the plan.
    """
    service = ShopifyBillingService(db)
    result = await service.create_subscription(
        tier=data.new_tier,
        user_id=current_user.id,
        shop_domain=data.shop_domain,
    )

    if not result.success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.message,
        )

    return result


@router.post("/cancel", response_model=ShopifyCancelResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def cancel_shopify_subscription(
    request: Request,
    data: ShopifyCancelRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Cancel the active Shopify subscription.

    Calls Shopify's appSubscriptionCancel mutation and downgrades
    the local subscription to free tier, unless another of the caller's Shopify stores pays
    for the plan (BUG-825) or it is paid with MNEE (BUG-1113): then only this store's
    subscription ends, and the message says so.
    The message also says when Shopify may go on billing a store that paid for the plan and is
    no longer connected here (BUG-986).

    400, as for /subscribe and /change-plan, when the caller has several stores and names none.
    """
    service = ShopifyBillingService(db)
    result = await service.cancel_subscription(
        prorate=data.prorate,
        user_id=current_user.id,
        shop_domain=data.shop_domain,
    )

    if not result.success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.message,
        )

    return result

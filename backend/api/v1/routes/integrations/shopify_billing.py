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
     signed state holds and Shopify reports the charge ACTIVE, then forwards the browser
     to the frontend's billing page with charge_id]
  4. POST /verify        → frontend calls this with charge_id to confirm activation
  5. GET  /status        → check active billing status
  6. POST /change-plan   → upgrade/downgrade between Free, Starter, Professional
  7. POST /cancel        → cancel subscription (downgrades to Free)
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
from services.integration.shopify_auth import is_shop_host
from services.integration.shopify_billing import ShopifyBillingService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/shopify/billing", tags=["shopify-billing"])

# A Shopify charge id is either the bare number or the AppSubscription GID. ASCII digits
# only, matched whole (fullmatch): "\d" also took other scripts' digits, and "$" a trailing
# newline.
_CHARGE_ID_RE = re.compile(r"(?:gid://shopify/AppSubscription/)?[0-9]{1,20}")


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
    """
    shop_domain = data.shop_domain
    service = ShopifyBillingService(db)

    # If no shop_domain provided, find it from the user's integration
    if not shop_domain:
        integration = await service._get_shopify_integration(user_id=current_user.id)
        if integration:
            shop_domain = integration.store_url

    if not shop_domain:
        return ShopifyBillingCallbackResponse(
            success=False,
            status="error",
            message="No shop domain found. Please provide shop_domain.",
        )

    # user_id: the charge is only ever verified on an integration the caller owns.
    is_active, tier, _gid = await service.verify_subscription(
        charge_id=data.charge_id,
        shop_domain=shop_domain,
        user_id=current_user.id,
    )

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

    Either way the browser is then sent to the frontend's billing page with charge_id and
    shop, as before, where a signed-in billing page verifies the charge too (POST /verify):
    that is still how a state that does not hold, or an approval that took longer than an
    hour, completes. The redirect goes to FRONTEND_URL only, with validated values.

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
            # say), they still land on the billing page, which verifies the charge itself
            # (POST /verify), not on a 500 (BUG-361 follow-up). The exception's type only:
            # neither its text nor a traceback, whose frames hold the signed state.
            logger.error(
                "Shopify billing return for charge %s failed (%s); forwarding to the billing page",
                charge_id,
                type(exc).__name__,
            )
        else:
            logger.info("Shopify billing return for charge %s: %s", charge_id, outcome)

    query = {"charge_id": charge_id}
    if shop:
        query["shop"] = shop
    redirect_url = f"{settings.FRONTEND_URL}/settings/billing?{urlencode(query, quote_via=quote)}"

    return RedirectResponse(url=redirect_url, status_code=status.HTTP_302_FOUND)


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
    """
    service = ShopifyBillingService(db)
    return await service.get_subscription_status(
        user_id=current_user.id,
        shop_domain=shop_domain,
    )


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
    the local subscription to free tier.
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

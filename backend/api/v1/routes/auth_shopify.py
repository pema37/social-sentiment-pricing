"""
Sign-in from inside the Shopify admin: POST /api/v1/auth/shopify/session.

FIX (2026-12-15, review F1): inside the Shopify admin the app runs in an iframe, where
cookies are third-party and not reliable, and Shopify requires its ID tokens there. The
frontend used to put App Bridge's ID token in its bearer slot and send it to every route;
core.deps.get_current_user decodes only ActualPrice's own JWT, so every request of the
embedded app answered 401. Now the frontend exchanges the ID token here, for an
ActualPrice access token of the account the shop is linked to, and sends that as its
bearer token (which get_current_user now prefers to any cookie on the request).

  request   Authorization: Bearer <Shopify ID token>. No body; cookies are not read.
  200       {"access_token", "token_type": "bearer", "expires_in": 300, "shop",
             "integration_id", "integration_status", "needs_reconnect",
             "claim_integration_id"}. No cookie is set and there is no refresh token:
            the ID token is the refresh token of an embedded session. App Bridge hands
            out a new one whenever asked, so the frontend comes back here before the
            access token expires, or when a route answers 401.
  errors    detail is {"message": <fixed text>, "error_code": <code>}:
            401 SHOPIFY_SESSION_INVALID      no bearer token, or one that fails verification
            409 SHOP_NOT_LINKED              no account is linked to the shop, or the one that
                                             connected it last has disconnected it; detail
                                             also carries claim_integration_id (an install
                                             that waits for POST /integrations/{id}/claim,
                                             or null)
            409 SHOP_LINK_AMBIGUOUS          more than one account connected the shop, and
                                             their token pairs do not tell which did so last
            403 ACCOUNT_INACTIVE             the linked account was deactivated
            403 ADMIN_ACCOUNT                the linked account is an ActualPrice administrator's:
                                             its session would give the admin routes to every
                                             member of the shop's staff
            503 SHOPIFY_SESSION_UNAVAILABLE  the app's client ID or client secret is not set

Which account a shop is linked to is decided by
services/integration/shopify_session_service.py: of several, the one that holds the shop's
newest token pair, as in the OAuth callback (until 2026-12-23 several were always
ambiguous). Nothing is written here: no account is made for a shop, and none is found by an
e-mail address.

The access token is made like the sign-in routes make theirs (api/v1/routes/auth.py,
_issue_tokens: sub, role, iat, jti), lives SESSION_TOKEN_SECONDS, and also says where it
came from: "src": "shopify", "shop" (the shop host) and "suid" (the Shopify user, when the
ID token names one). It belongs to no refresh session, so it carries no "fid".

Nothing of the ID token is logged or answered: for a refusal, one fixed word. The ID token
is held in a variable named `token` and the access token in none: until 2026-12-15 Sentry
sent the local variables of the frames of an error it reports, scrubbed by exact name only
(BUG-497). core/sentry.py no longer sends them; the naming stays as a second guard.
"""

import logging
import secrets
import time
from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from core.rate_limit import limiter
from core.security import create_access_token
from db.session import get_session

# The API's enum, not the table's (models.integration): two classes of one name in the
# OpenAPI document get module-qualified schema names (tests/test_main_guards.py).
from schemas.integration import IntegrationStatus
from services.integration.shopify_session_service import ShopifySessionService, ShopLinkState
from services.integration.shopify_session_token import (
    ShopifyIdentity,
    ShopifyIdTokenError,
    ShopifyIdTokenNotConfigured,
    verify_shopify_id_token,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/shopify", tags=["auth"])

# How long the access token of an embedded session lives. Short: it cannot be revoked, and
# a new one costs the frontend one request with a fresh ID token.
SESSION_TOKEN_SECONDS = 300

# Per client address. One exchange per SESSION_TOKEN_SECONDS and browser tab is the normal
# pace; the staff of one shop often share an address.
SESSION_RATE_LIMIT = "60/minute"

_SESSION_INVALID = {
    "message": "The Shopify session could not be verified. Reload the app from your Shopify admin.",
    "error_code": "SHOPIFY_SESSION_INVALID",
}
_SESSION_UNAVAILABLE = {
    "message": "Sign-in from the Shopify admin is not available right now. Please try again later.",
    "error_code": "SHOPIFY_SESSION_UNAVAILABLE",
}
_SHOP_NOT_LINKED = {
    "message": "This shop is not connected to an ActualPrice account yet. Sign in or create an account to connect it.",
    "error_code": "SHOP_NOT_LINKED",
}
_SHOP_LINK_AMBIGUOUS = {
    "message": (
        "This shop is connected to more than one ActualPrice account. "
        "In the account you want to use, disconnect it and connect it again, or contact support."
    ),
    "error_code": "SHOP_LINK_AMBIGUOUS",
}
_ACCOUNT_INACTIVE = {
    "message": "This account has been deactivated. Please contact support.",
    "error_code": "ACCOUNT_INACTIVE",
}
_ADMIN_ACCOUNT = {
    "message": (
        "This store is connected to an ActualPrice administrator account, which cannot be used "
        "inside Shopify. Connect the store to another account."
    ),
    "error_code": "ADMIN_ACCOUNT",
}


class ShopifySessionResponse(BaseModel):
    """An ActualPrice session for the account a shop is linked to."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    shop: str
    integration_id: UUID
    integration_status: IntegrationStatus
    needs_reconnect: bool
    claim_integration_id: UUID | None = None


def _bearer_token(request: Request) -> str | None:
    """The token of `Authorization: Bearer <token>`; None without the header, for another scheme, or without a token."""
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    token = credentials.strip()
    return token if scheme.lower() == "bearer" and token else None


def _session_invalid(reason: str) -> HTTPException:
    """The one answer for every ID token that is not accepted; `reason` is a fixed word, for the log only."""
    logger.warning("shopify session refused: %s", reason)
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=_SESSION_INVALID,
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_shopify_identity(request: Request) -> ShopifyIdentity:
    """
    The verified identity of the request's Shopify ID token (``Authorization: Bearer``),
    for every route that accepts one, so that they all answer alike: this route, and the
    embedded install start (POST /api/v1/integrations/shopify/install/session). The token
    is taken from that header only; cookies are not read.

    Raises 401 SHOPIFY_SESSION_INVALID (no bearer token, or one that fails verification;
    the reason word is logged) and 503 SHOPIFY_SESSION_UNAVAILABLE (the app's client ID or
    client secret is not set), with the structured details of the module docstring.

    Call it in the route's body, after the route's own rate limit, not as a FastAPI
    dependency: dependencies run before slowapi's decorator does its check, so refused
    tokens would never count against the limit.
    """
    token = _bearer_token(request)
    if token is None:
        raise _session_invalid("no_bearer_token")
    try:
        return verify_shopify_id_token(token)
    except ShopifyIdTokenNotConfigured:
        logger.error("shopify session unavailable: the Shopify client ID or client secret is not set")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_SESSION_UNAVAILABLE,
        ) from None
    except ShopifyIdTokenError as refusal:
        raise _session_invalid(refusal.reason) from None


@router.post("/session", response_model=ShopifySessionResponse)
@limiter.limit(SESSION_RATE_LIMIT)
async def create_shopify_session(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_session),
) -> ShopifySessionResponse:
    """
    Exchange a Shopify ID token for an ActualPrice access token of the account the shop is
    linked to (see the module docstring for the answers).
    """
    identity = require_shopify_identity(request)

    link = await ShopifySessionService(db).link_for_shop(identity.shop)
    if link.state is ShopLinkState.AMBIGUOUS:
        logger.warning(
            "shopify session refused: more than one account connected shop %s, and their token pairs do not tell "
            "which did so last (integrations %s)",
            identity.shop,
            ", ".join(str(integration_id) for integration_id in link.linking_integration_ids),
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_SHOP_LINK_AMBIGUOUS)
    user = link.user
    if (
        link.state is not ShopLinkState.LINKED
        or user is None
        or link.integration_id is None
        or link.integration_status is None
    ):
        logger.info("shopify session refused: shop %s is not linked to an account", identity.shop)
        claim = link.claim_integration_id
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={**_SHOP_NOT_LINKED, "claim_integration_id": None if claim is None else str(claim)},
        )
    if not user.is_active:
        logger.info(
            "shopify session refused: the account linked to shop %s is inactive (user %s)", identity.shop, user.id
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCOUNT_INACTIVE)
    if user.role == "ADMIN":
        logger.warning(
            "shopify session refused: the account linked to shop %s is an administrator's (user %s)",
            identity.shop,
            user.id,
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ADMIN_ACCOUNT)

    # sub, role, iat and jti as _issue_tokens (api/v1/routes/auth.py) makes them.
    claims = {
        "sub": str(user.id),
        "role": user.role,
        "iat": int(time.time()),
        "jti": secrets.token_urlsafe(16),
        "src": "shopify",
        "shop": identity.shop,
    }
    if identity.shopify_user is not None:
        claims["suid"] = identity.shopify_user

    logger.info(
        "shopify session granted: shop %s, integration %s, user %s", identity.shop, link.integration_id, user.id
    )
    response.headers["Cache-Control"] = "no-store"  # the answer is a credential
    return ShopifySessionResponse(
        access_token=create_access_token(claims, expires_delta=timedelta(seconds=SESSION_TOKEN_SECONDS)),
        expires_in=SESSION_TOKEN_SECONDS,
        shop=identity.shop,
        integration_id=link.integration_id,
        integration_status=IntegrationStatus(link.integration_status.value),
        needs_reconnect=link.needs_reconnect,
        claim_integration_id=link.claim_integration_id,
    )

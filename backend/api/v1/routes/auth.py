# backend/api/v1/routes/auth.py

"""
Authentication Routes.

PATCHED (2025-01-07): Added refresh token support to prevent session timeouts.
- Login now returns both access_token and refresh_token
- New /auth/refresh endpoint to get new access token using refresh token

SECURITY (2026-11-30): a page on another site can no longer sign a browser in.
The session cookies are SameSite=None, and POST /login/oauth took an HTML form, which
any site can submit without a CORS preflight: one visit to such a page signed the
visitor's browser in to an account the page chose (login CSRF). The OAuth callback
decides from that session which account receives a Shopify shop's access token, so the
visitor's next Shopify connection went to that account. Now /login/oauth sets no cookie
(Swagger UI, its only client, uses the bearer token in the answer), and every route that
sets or clears the session cookies refuses a request whose Origin is not one of the
frontend origins (core.deps.refuse_cross_site_origin, which get_current_user also
applies to every request authenticated by the session cookie that may change something).

SECURITY (2026-12-11, follow-up of BUG-385): Sign Out ends the session on the server. Every
token names its session (claim fid, handed on by each refresh); POST /logout puts that
session on a denylist in Redis, and POST /refresh refuses its tokens (core.token_revocation).
Until then a copy of a refresh token outlived Sign Out and could be renewed indefinitely.
Access tokens are not revoked: they stay valid until they expire (60 minutes).
"""

import json
import logging
import secrets
import time
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from jose import JWTError, jwt
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.deps import get_current_user, refuse_cross_site_origin
from core.exception_handlers import http_exception_handler
from core.logging import get_correlation_id
from core.rate_limit import (
    AUTH_RATE_LIMIT,
    PASSWORD_RESET_RATE_LIMIT,
    REGISTER_RATE_LIMIT,
    limiter,
    reset_mail_quota_ok,
)
from core.security import (
    ALGORITHM,
    SECRET_KEY,
    create_access_token,
    create_refresh_token,
    create_reset_token,
    decode_refresh_token,
    decode_reset_token,
    hash_password,
    verify_password,
)
from core.token_revocation import (
    FAMILY_CLAIM,
    RevocationStoreError,
    family_of,
    is_family_revoked,
    is_legacy_family,
    new_family_id,
    revoke_family,
)
from db.session import get_session
from models import User
from schemas.auth import (
    ForgotPasswordRequest,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserResponse,
)
from services.notification.password_reset_email import reset_mail_available, send_password_reset_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

# Cookie settings for httpOnly JWT storage (BUG-001 fix)
_COOKIE_SECURE = settings.ENVIRONMENT != "development"
_COOKIE_SAMESITE: str = "none" if _COOKIE_SECURE else "lax"
_ACCESS_MAX_AGE = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
_REFRESH_MAX_AGE = 7 * 24 * 60 * 60  # 7 days


def _set_auth_cookies(response: Response, access_token: str, refresh_token: str) -> None:
    """Set httpOnly cookies for both tokens on the response."""
    response.set_cookie(
        key="ssp_access_token",
        value=access_token,
        httponly=True,
        secure=_COOKIE_SECURE,
        samesite=_COOKIE_SAMESITE,
        max_age=_ACCESS_MAX_AGE,
        path="/",
    )
    response.set_cookie(
        key="ssp_refresh_token",
        value=refresh_token,
        httponly=True,
        secure=_COOKIE_SECURE,
        samesite=_COOKIE_SAMESITE,
        max_age=_REFRESH_MAX_AGE,
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    """
    Delete the session cookies, with the attributes _set_auth_cookies gives them.

    FIX (2026-12-10): they were deleted with Starlette's defaults (SameSite=Lax, neither
    Secure nor HttpOnly). Outside development the cookies are SameSite=None and Secure,
    and the frontend calls this API from another site; browsers ignore a SameSite=Lax
    cookie in the answer to such a request, so Sign Out left both session cookies in the
    browser, and the refresh cookie kept the session alive for up to 7 days.
    """
    for key in ("ssp_access_token", "ssp_refresh_token"):
        response.delete_cookie(key, path="/", secure=_COOKIE_SECURE, httponly=True, samesite=_COOKIE_SAMESITE)


async def _refuse_refresh(request: Request, status_code: int, detail: str) -> JSONResponse:
    """
    The answer to a refresh token that cannot renew the session: the error body main.py's
    handler gives every HTTPException, and both session cookies deleted.

    Answered, not raised: FastAPI answers an HTTPException with a response of its own, and
    cookies deleted on the route's `response` never reach the browser (until 2026-12-10).
    FIX (2026-12-11): the refusal of a dead token was a bare {"detail"} body while the route's
    other errors had main.py's {detail, error, status_code, correlation_id}; and a token
    without a usable subject, or of an account that is gone or deactivated, left both cookies
    in the browser.
    """
    refused = await http_exception_handler(request, HTTPException(status_code=status_code, detail=detail))
    _clear_auth_cookies(refused)
    return refused


# The answer of POST /refresh when the list of signed-out sessions cannot be read (Redis down).
REFRESH_UNAVAILABLE = "The session could not be refreshed right now. Please try again."


def _refresh_unavailable() -> JSONResponse:
    """
    503 REFRESH_UNAVAILABLE in the error body main.py's handler gives every HTTPException, no
    cookie touched: the session is not refused, only not renewed now.

    Answered, not raised: main.py's handler logs a raised 5xx at ERROR, and that event (like
    the one Sentry's FastAPI integration makes of a raised 5xx) carries the request's body,
    where API clients send their refresh token.
    """
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": REFRESH_UNAVAILABLE,
            "error": REFRESH_UNAVAILABLE,
            "status_code": status.HTTP_503_SERVICE_UNAVAILABLE,
            "correlation_id": get_correlation_id(),
        },
    )


def _issue_tokens(user: User, family_id: str, refresh_lifetime: timedelta | None = None) -> tuple[str, str]:
    """
    An access token and a refresh token for `user`, in the session (family) `family_id`. The
    refresh token lives `refresh_lifetime`, or by default REFRESH_TOKEN_EXPIRE_DAYS.

    Besides sub and role, both carry the session (fid), the time they were issued (iat) and an
    id of their own (jti): before 2026-12-11 two tokens minted for one user in the same second
    were identical. POST /logout revokes the session of a refresh token; the fid of an access
    token is not checked (an access token is valid until it expires).
    """
    claims = {"sub": str(user.id), "role": user.role, FAMILY_CLAIM: family_id, "iat": int(time.time())}
    access_token = create_access_token({**claims, "jti": secrets.token_urlsafe(16)})
    refresh_token = create_refresh_token({**claims, "jti": secrets.token_urlsafe(16)}, expires_delta=refresh_lifetime)
    return access_token, refresh_token


def _remaining_life(token_payload: Mapping[str, Any]) -> timedelta:
    """
    The time a refresh token has left: a refresh token minted to live that long expires with it
    (to the second). python-jose has checked that its exp, which security.py sets on every
    refresh token, is not in the past; a token without one is given no time.
    """
    return timedelta(seconds=int(token_payload.get("exp", 0)) - time.time())


def _refresh_claims(raw_token: str) -> dict[str, Any] | None:
    """
    decode_refresh_token for text taken from a request: the claims of a valid refresh token,
    or None, for any text.

    FIX (2026-12-11): JSON can spell text that has no UTF-8 form (a lone surrogate, "\\ud800"),
    which python-jose encodes before its own error handling: the UnicodeEncodeError went
    through, and POST /refresh and POST /logout answered 500 to such a body (and Sign Out then
    deleted no cookie).
    """
    try:
        return decode_refresh_token(raw_token)
    except UnicodeEncodeError:
        return None


# The largest body POST /logout reads a refresh token from: a larger one is not read.
_LOGOUT_BODY_LIMIT = 16 * 1024

# POST /logout's optional body, for the OpenAPI document: the route reads it itself
# (_refresh_token_in_body), so that no body can make Sign Out fail.
_LOGOUT_BODY = {
    "requestBody": {
        "required": False,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {"refresh_token": {"type": "string", "title": "Refresh Token"}},
                }
            }
        },
    }
}


async def _refresh_token_in_body(request: Request) -> str | None:
    """
    The `refresh_token` of POST /logout's JSON body, or None: when there is no body, when it is
    not a JSON object with a non-empty text `refresh_token`, or when it is larger than
    _LOGOUT_BODY_LIMIT. Never raises: a body Sign Out cannot read signs out all the same.
    """
    body = bytearray()
    try:
        async for chunk in request.stream():
            body += chunk
            if len(body) > _LOGOUT_BODY_LIMIT:
                return None
        document = json.loads(body) if body else None
    except Exception:
        return None
    token = document.get("refresh_token") if isinstance(document, dict) else None
    return token if isinstance(token, str) and token else None


# ───────────────────── Role hierarchy ───────────────────── #

ROLE_HIERARCHY = {
    "ADMIN": 100,
    "USER": 10,
}


# ───────────────────── Current user helpers ───────────────────── #
#
# get_current_user is core.deps.get_current_user (imported above): the session cookie
# first, then the bearer token. Until 2026-12-10 this module had its own bearer-only
# copy, so /me, /user/data, /admin/data and the admin routes of users.py (require_role)
# ignored the cookie: after a page reload the browser, whose access token lives in
# memory only, got a 401 on /me and reached it only by refreshing and retrying.


def require_role(min_role: str) -> Callable[[User], User]:
    """Restrict access based on role hierarchy. ADMIN can access everything."""

    async def role_checker(user: User = Depends(get_current_user)) -> User:
        user_level = ROLE_HIERARCHY.get(user.role, 0)
        required_level = ROLE_HIERARCHY.get(min_role, 0)

        if user_level < required_level:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: insufficient permissions",
            )
        return user

    return role_checker


# ───────────────────────────── Auth Endpoints ───────────────────────────── #


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(REGISTER_RATE_LIMIT)
async def register(
    request: Request,
    payload: RegisterRequest,
    session: AsyncSession = Depends(get_session),
):
    """Create a new user account."""
    email = payload.email.lower()

    result = await session.execute(select(User).where(User.email == email))
    existing = result.scalars().first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User already exists",
        )

    user = User(
        email=email,
        hashed_password=hash_password(payload.password),
        full_name=payload.full_name,
    )

    session.add(user)
    await session.commit()
    await session.refresh(user)

    return user


@router.post("/login", response_model=TokenResponse, dependencies=[Depends(refuse_cross_site_origin)])
@limiter.limit(AUTH_RATE_LIMIT)
async def login(
    request: Request,
    payload: LoginRequest,
    response: Response,
    session: AsyncSession = Depends(get_session),
):
    """Login and receive JWT tokens (JSON body + httpOnly cookies)."""
    email = payload.email.lower()
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalars().first()

    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated",
        )

    access_token, refresh_token = _issue_tokens(user, new_family_id())

    _set_auth_cookies(response, access_token, refresh_token)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
    )


@router.post("/login/oauth", response_model=TokenResponse)
@limiter.limit(AUTH_RATE_LIMIT)
async def login_oauth(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: AsyncSession = Depends(get_session),
):
    """
    Login via OAuth2 form (for Swagger UI): the tokens are in the answer, no cookie is set.

    Swagger UI sends the access token it gets here as a bearer token. The frontend signs
    in with POST /login. A form can be submitted from any site without a CORS preflight,
    so a cookie set here would let any page sign its visitors in to an account of its
    choosing (see the module docstring).
    """
    email = form_data.username.lower()
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalars().first()

    if not user or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated",
        )

    access_token, refresh_token = _issue_tokens(user, new_family_id())

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
    )


@router.post("/refresh", response_model=TokenResponse, dependencies=[Depends(refuse_cross_site_origin)])
@limiter.limit(AUTH_RATE_LIMIT)
async def refresh_tokens(
    request: Request,
    response: Response,
    payload: RefreshRequest | None = Body(default=None),
    session: AsyncSession = Depends(get_session),
):
    """
    Get new access token using a valid refresh token.

    Reads the refresh token from:
      1. httpOnly cookie ``ssp_refresh_token`` (preferred — browser clients)
      2. JSON body ``refresh_token`` field (fallback — API clients)

    A token that is refused, wherever it came from, deletes both session cookies
    (_refuse_refresh): they cannot renew the session any more.

    The new tokens stay in the session of the token presented (its fid, or for a token minted
    before sessions existed, a name derived from it: core.token_revocation.family_of). A token
    of a session that was signed out (POST /logout) is refused like a dead one. When the list
    of signed-out sessions cannot be read (Redis down), 503 REFRESH_UNAVAILABLE and the cookies
    stay: fail closed. It is read last, so the other refusals do not depend on Redis.

    A session started before sessions existed keeps the expiry of the token it started from:
    the new refresh token expires with the token presented, so every such session ends at most
    7 days after the deploy. A session started since gets REFRESH_TOKEN_EXPIRE_DAYS at each
    refresh, as before.

    FIXED (2026-12-11, follow-up of BUG-385): every signed, unexpired refresh token was renewed,
    so a copy of one outlived Sign Out and could be renewed indefinitely.
    """
    # Prefer httpOnly cookie, fall back to request body
    raw_token = request.cookies.get("ssp_refresh_token")
    if not raw_token and payload and payload.refresh_token:
        raw_token = payload.refresh_token

    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No refresh token provided",
        )

    # Decode the refresh token
    token_payload = _refresh_claims(raw_token)

    if token_payload is None:
        return await _refuse_refresh(request, status.HTTP_401_UNAUTHORIZED, "Invalid or expired refresh token")

    user_id = token_payload.get("sub")
    if not user_id:
        return await _refuse_refresh(request, status.HTTP_401_UNAUTHORIZED, "Invalid refresh token payload")

    try:
        user_uuid = UUID(user_id)
    except ValueError:
        return await _refuse_refresh(request, status.HTTP_401_UNAUTHORIZED, "Invalid user ID in token")

    # Verify user still exists and is active
    user = await session.get(User, user_uuid)

    if not user:
        return await _refuse_refresh(request, status.HTTP_401_UNAUTHORIZED, "User not found")

    if not user.is_active:
        return await _refuse_refresh(request, status.HTTP_403_FORBIDDEN, "User account is deactivated")

    # Was the token's session signed out? Never log the token.
    family = family_of(token_payload, raw_token)
    try:
        revoked = await is_family_revoked(family)
    except RevocationStoreError as exc:
        logger.warning("Session refresh answered 503: the signed-out sessions could not be read (%s)", exc)
        return _refresh_unavailable()
    if revoked:
        logger.warning("Refused a refresh token of a signed-out session (user %s)", user.id)
        return await _refuse_refresh(request, status.HTTP_401_UNAUTHORIZED, "Invalid or expired refresh token")

    # Create new tokens, in the same session; a session from before sessions existed is not
    # renewed past the token it started from.
    lifetime = _remaining_life(token_payload) if is_legacy_family(family) else None
    new_access_token, new_refresh_token = _issue_tokens(user, family, refresh_lifetime=lifetime)

    _set_auth_cookies(response, new_access_token, new_refresh_token)

    return TokenResponse(
        access_token=new_access_token,
        refresh_token=new_refresh_token,
    )


@router.post(
    "/logout",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(refuse_cross_site_origin)],
    openapi_extra=_LOGOUT_BODY,
)
async def logout(request: Request, response: Response):
    """
    Sign out: end the session of the refresh token presented, and delete the session cookies.

    The refresh token is read from the ``ssp_refresh_token`` cookie (browsers) and from an
    optional JSON body ``{"refresh_token": ...}`` (API clients). The session of each valid one
    goes on the list of signed-out sessions that POST /refresh reads (core.token_revocation):
    no token of it is renewed any more, wherever a copy of it is. Holding the token is the
    right to end its session: nothing else is asked.

    Best effort: when that list cannot be written (Redis down), a warning is logged and the
    session's refresh tokens stay valid until they expire. The answer is the same either way,
    the cookies are always deleted, and any body is accepted: Sign Out never fails for the
    browser. Not ended: access tokens (valid until they expire, up to 60 minutes) and open
    WebSockets.

    FIXED (2026-12-11, follow-up of BUG-385): only the cookies were deleted, and a copy of the
    refresh token kept renewing the session.
    """
    sessions: dict[str, str] = {}
    for raw_token in (request.cookies.get("ssp_refresh_token"), await _refresh_token_in_body(request)):
        token_payload = _refresh_claims(raw_token) if raw_token else None
        if token_payload is not None:
            sessions[family_of(token_payload, raw_token)] = str(token_payload.get("sub"))

    for family, user_id in sessions.items():
        try:
            await revoke_family(family)
        except RevocationStoreError as exc:
            logger.warning(
                "Sign-out of user %s could not end the session on the server (%s): "
                "its refresh tokens stay valid until they expire",
                user_id,
                exc,
            )
        else:
            logger.info("Sign-out: a session of user %s is ended", user_id)

    _clear_auth_cookies(response)
    return {"message": "Logged out"}


@router.get("/me", response_model=UserResponse)
async def read_me(current_user: User = Depends(get_current_user)):
    """Return the authenticated user's info."""
    return current_user


@router.get("/user/data")
async def get_user_data(current_user: User = Depends(require_role("USER"))):
    """Example endpoint requiring USER role (or higher)."""
    return {"message": f"Hello {current_user.email}! You have USER access."}


@router.get("/admin/data")
async def get_admin_data(current_user: User = Depends(require_role("ADMIN"))):
    """Example endpoint requiring ADMIN role."""
    return {"message": f"Hello {current_user.email}! You have ADMIN access."}


# ───────────────────────────── Password Reset ───────────────────────────── #

# Who a reset token is signed for when the address has no active account.
_NO_ACCOUNT = UUID(int=0)

# The answer of POST /forgot-password when no reset e-mail can be sent: the same for every address.
RESET_MAIL_UNAVAILABLE = "Password reset by e-mail is not available right now. Please contact support."

# Every refusal of POST /reset-password. A 400, never a 401: the frontend's API client answers a
# 401 by refreshing the session and then sending the browser to the login page as "expired".
_RESET_REFUSED = "Invalid or expired reset token"


@router.post("/forgot-password", status_code=status.HTTP_200_OK)
@limiter.limit(PASSWORD_RESET_RATE_LIMIT)
async def forgot_password(
    request: Request,
    payload: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    # Closed when this function returns, before the answer and the e-mail: by default FastAPI
    # ends a dependency with yield only after the background tasks, and the session's
    # connection would wait, idle in a transaction, for as long as SendGrid takes.
    session: AsyncSession = Depends(get_session, scope="function"),
):
    """
    Request a password reset: an active account gets a link by e-mail that sets a new password.

    The answer is the same whether the address belongs to an active account, to an
    inactive one or to nobody, and so is the work done before it: one token signed, one
    per-address quota counted, one line logged and one e-mail task scheduled. The e-mail
    goes out after the answer (a background task), and only to an active account that
    has not had three of them in the last hour.

    503 for every address, before the address is looked at, when no e-mail can be sent
    (SendGrid not configured, or no usable FRONTEND_URL to link to).

    FIXED (2026-12-11, BUG-352): the token was signed and thrown away, and the answer said
    a link had been sent: nothing was ever sent.
    """
    if not reset_mail_available():
        # Answered, not raised: Sentry's FastAPI integration reports every raised 5xx, and
        # main.py's handler logs it at ERROR, which reaches Sentry too. Both events carried
        # the request body, so each request sent the address typed to Sentry. A warning is
        # only a breadcrumb there, and it names no address.
        logger.warning(
            "Password reset e-mail cannot be sent: SendGrid or FRONTEND_URL is not configured (answered 503)"
        )
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": RESET_MAIL_UNAVAILABLE})

    email = payload.email.lower()
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalars().first()
    active = user is not None and user.is_active

    # The same work for every request, whatever the address: work done for one kind of
    # address only would make those answers slower, and the time an answer takes would
    # tell a caller which addresses have an account (BUG-127). Only the values differ:
    # who the token is signed for, and whether there is a recipient. The token is a
    # credential for the account: never print or log it, or the link that holds it.
    account_id = str(user.id if active else _NO_ACCOUNT)
    requested_for = f"user {account_id}" if active else "an address with no active account"
    token = create_reset_token(account_id)
    within_quota = reset_mail_quota_ok(email)
    recipient = user.email if active and within_quota else None
    logger.info(
        "Password reset requested for %s%s",
        requested_for,
        "" if within_quota else " (e-mail quota for the address used up: nothing sent)",
    )
    background_tasks.add_task(send_password_reset_email, recipient, token)

    return {"message": "If that email exists, a reset link has been sent"}


def _issued_at(token: str) -> int | float | None:
    """The `iat` claim of a token decode_reset_token accepted; None when it has none."""
    try:
        issued_at = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM]).get("iat")
    except JWTError:
        return None
    if isinstance(issued_at, bool) or not isinstance(issued_at, int | float) or issued_at <= 0:
        return None
    return issued_at


@router.post("/reset-password", status_code=status.HTTP_200_OK)
@limiter.limit(AUTH_RATE_LIMIT)
async def reset_password(
    request: Request,
    payload: ResetPasswordRequest,
    session: AsyncSession = Depends(get_session),
):
    """
    Reset password using a valid reset token.

    A token works once, for an active account: it is refused when the account has changed
    since the token was signed (users.updated_at later than its iat), which the reset itself
    does (BUG-126). Every refusal is a 400.

    FIXED (2026-12-11, BUG-352): an inactive account could set a new password, and a token
    without iat skipped the check that it had not been used.
    """
    user_id = decode_reset_token(payload.token)

    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_RESET_REFUSED,
        )

    try:
        user_uuid = UUID(user_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid token format",
        ) from exc

    user = await session.get(User, user_uuid)

    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_RESET_REFUSED,
        )

    # Reject reused tokens: if the account (its password included) was changed after the
    # token was issued, the token has already been consumed (BUG-126). iat is in whole
    # seconds and updated_at is not, so a token signed in the same second as a change is
    # refused too: its owner asks for another.
    token_iat = _issued_at(payload.token)
    if token_iat is None or (user.updated_at and user.updated_at.timestamp() > token_iat):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_RESET_REFUSED,
        )

    user.hashed_password = hash_password(payload.new_password)
    session.add(user)
    await session.commit()
    logger.info("Password reset for user %s", user.id)

    return {"message": "Password reset successfully"}

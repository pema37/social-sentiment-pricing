# backend/core/deps.py

"""
FastAPI Dependencies

Common dependencies for authentication and database access.

FIXED (2026-03-21): BUG-001 — get_current_user reads the JWT from the httpOnly
cookie as well as from the Authorization header. This supports the migration
from localStorage to httpOnly cookies on the frontend. (The cookie came first
until 2026-12-15; see below.)

SECURITY (2026-11-30): requests sent by pages of other sites. The session cookies are
SameSite=None (the frontend calls this API from another site), so a browser attaches them
to requests that a page of any site makes it send. An HTML form, or fetch() with a body
that has no content type (which FastAPI read as JSON until 0.132), needs no CORS preflight: the
request is made and acted on, CORS only keeps the answer from the page. One visit to such
a page could make a signed-in merchant's browser cancel the merchant's Shopify plan,
restart OAuth for the merchant's shop, or claim another shop into the merchant's account.
Now a request authenticated by the session cookie that may change something must not come
from a page of another site (refuse_cross_site_origin).

SECURITY (2026-12-01): the same rule for WebSocket handshakes. CORS does not apply to
WebSockets: a page of any site could open /api/v1/ws/prices or /ws/alerts in a signed-in
merchant's browser, which sends the session cookie with the handshake, and read the
merchant's live prices and alerts. A handshake authenticated by the cookie is now accepted
only from the frontend origins (origins_are_allowed, used by
api/v1/routes/websockets.py:authenticate_websocket).

FIX (2026-12-15, review F1): a request that carries a bearer token is authenticated by
that token alone, and the cookie is not read (get_current_user). The cookie used to come
first, so the embedded app inside the Shopify admin, which signs in with a bearer token,
was answered as whichever account the browser's cookie of the standalone site belonged to.

FIXED (2026-12-23, BUG-937): an access token python-jose cannot parse made every signed-in
route answer 500, and a WebSocket handshake fail: it is an invalid token (access_token_claims).
"""

import logging
from typing import Any
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from core.config import settings
from core.security import decode_access_token
from db.session import get_session
from models.user import User

logger = logging.getLogger(__name__)

# OAuth2 scheme for token extraction — auto_error=False so a request without an
# Authorization bearer token reaches get_current_user, which then reads the httpOnly cookie.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login/oauth", auto_error=False)

# The methods a page of another site may make a browser send without consequence.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def origins_are_allowed(headers: Headers) -> bool:
    """
    The rule: False when the request or handshake carries an Origin header that is not in
    settings.cors_origins_list, True otherwise. Every Origin header counts (a browser sends
    one; two are not a browser's request, and one foreign value is enough). Exact
    comparison, as the CORS middleware makes it; "null" (sandboxed frames, some redirects)
    and "" are never accepted, even when the list names them, and "*" in the list is no
    origin either.

    Browsers send Origin with every POST and every WebSocket handshake, so a request
    without one is not a page of another site (curl, server-to-server calls, scripts): it
    is allowed. Sec-Fetch-Site is not looked at: the frontend calls this API from another
    site (NEXT_PUBLIC_API_URL), so its own requests arrive with Sec-Fetch-Site: cross-site.

    Used by refuse_cross_site_origin (HTTP) and by the WebSocket handshakes
    (api/v1/routes/websockets.py:authenticate_websocket): one rule for both.
    """
    allowed = settings.cors_origins_list
    return all(origin and origin != "null" and origin in allowed for origin in headers.getlist("origin"))


def refuse_cross_site_origin(request: Request) -> None:
    """
    403 for a request sent by a page of another site: one that carries an Origin header
    that origins_are_allowed() does not accept.

    Used by get_current_user below, and as a dependency of the routes that set or clear the
    session cookies (api/v1/routes/auth.py: /login, /refresh, /logout).
    """
    if not origins_are_allowed(request.headers):
        # A fixed text: the header is whatever the sender wrote.
        logger.warning("refused a request whose Origin is not an allowed frontend origin")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Origin not allowed",
        )


def access_token_claims(raw_token: str) -> dict[str, Any] | None:
    """
    decode_access_token for text taken from a request: the claims of a valid access token, or
    None, for any text.

    decode_access_token catches python-jose's JWTError only, and python-jose raises more before
    it checks the signature (RecursionError for a header of JSON nested too deep, a few KB that
    anyone can send). Whatever it raises (an Exception, not a BaseException such as a
    cancellation) is taken for an invalid token, with a warning that names the exception's class
    and nothing of the token.

    Used by get_current_user below and by the WebSocket handshakes
    (api/v1/routes/websockets.py:authenticate_websocket).
    """
    try:
        return decode_access_token(raw_token)
    except Exception as exc:
        logger.warning("An access token python-jose cannot parse (%s) is taken for no token", type(exc).__name__)
        return None


async def get_current_user(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_session),
) -> User:
    """
    Get the current authenticated user from JWT token.

    Which token authenticates the request:
      1. ``Authorization: Bearer <token>``, when the request carries one: that token alone.
         The cookie is not read, whether the bearer token is good or not (the embedded
         app inside the Shopify admin, API clients, Swagger UI).
      2. Otherwise the httpOnly cookie ``ssp_access_token`` (set by the login/refresh
         endpoints).

    Raises 401 if that token is not valid or its user does not exist, and when there is
    neither. An invalid or expired bearer token is 401 even when the request also carries a
    valid cookie, and so is ``Authorization: Bearer`` with no token after it. An
    Authorization header of another scheme is not a bearer token: the cookie is used.

    Raises 403 for a request authenticated by the cookie that may change something (any
    method but GET, HEAD and OPTIONS) and comes from a page of another site (see
    refuse_cross_site_origin). A bearer token cannot be attached to such a page's request
    without a CORS preflight, which CORS refuses: requests authenticated by the
    Authorization header are not checked.

    FIX (2026-12-15, review F1): until now the cookie came first and the bearer token was
    read only when there was no cookie. Inside the Shopify admin the app signs in with a
    bearer token (POST /auth/shopify/session, api/v1/routes/auth_shopify.py). A browser that
    still held a session cookie of the standalone site, of whichever account, and sent it
    along (where third-party cookies are allowed) was answered as that account, in the admin
    of another account's shop.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # `token` is None without an Authorization header and for another scheme, and "" for
    # "Bearer" with nothing after it (oauth2_scheme).
    if token is not None:
        jwt_token, from_cookie = token, False
    else:
        jwt_token, from_cookie = request.cookies.get("ssp_access_token"), True
    if not jwt_token:
        raise credentials_exception

    if from_cookie and request.method not in _SAFE_METHODS:
        refuse_cross_site_origin(request)

    # Decode the token
    payload = access_token_claims(jwt_token)
    if payload is None:
        raise credentials_exception

    # Extract user ID from token
    user_id_str: str = payload.get("sub")
    if user_id_str is None:
        raise credentials_exception

    try:
        user_id = UUID(user_id_str)
    except ValueError as exc:
        raise credentials_exception from exc

    # Fetch user from database (async)
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()

    if user is None:
        raise credentials_exception

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user",
        )

    return user


async def get_user_and_release_connection(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> User:
    """
    get_current_user, for a route that then waits for an AI model, a store or another website
    before it reads anything else: the connection that read the user goes back to the pool first.

    FIX (2026-12-23, BUG-722): a request's session is closed when the request is over, for a
    stream after its last event, and until then it kept that connection. The pool has 15
    (db/session.py): with fifteen AI runs open, each for a minute or more, every other request
    of the API waited 30 seconds for a connection and answered 503. A route that reads more
    than the user ends its transaction itself, right before it asks the model.

    get_current_user does not do this for every route: one more checkout costs four round
    trips to the database (the pool's ping, then BEGIN), and the OAuth callback calls it
    inside a transaction that holds the shop's lock (api/v1/routes/integrations/oauth.py).
    """
    await db.commit()  # the user stays readable: expire_on_commit is off
    return current_user


async def require_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """
    Dependency that ensures the current user has ADMIN role.
    Use in routes that should be admin-only.
    """
    if current_user.role != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions",
        )
    return current_user

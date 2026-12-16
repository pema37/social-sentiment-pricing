# backend/core/deps.py

"""
FastAPI Dependencies

Common dependencies for authentication and database access.

FIXED (2026-03-21): BUG-001 — get_current_user now reads JWT from httpOnly
cookie first, falling back to Authorization header. This supports the
migration from localStorage to httpOnly cookies on the frontend.

SECURITY (2026-11-30): requests sent by pages of other sites. The session cookies are
SameSite=None (the frontend calls this API from another site), so a browser attaches them
to requests that a page of any site makes it send. An HTML form, or fetch() with a body
that has no content type (which FastAPI reads as JSON), needs no CORS preflight: the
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
"""

import logging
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

# OAuth2 scheme for token extraction — auto_error=False so we can fall back
# to the httpOnly cookie when no Authorization header is present.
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


async def get_current_user(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_session),
) -> User:
    """
    Get the current authenticated user from JWT token.

    Token resolution order:
      1. httpOnly cookie ``ssp_access_token`` (set by login/refresh endpoints)
      2. Authorization: Bearer header (for API clients / Swagger UI)

    Raises 401 if no valid token is found or user does not exist, and 403 for a request
    authenticated by the cookie that may change something (any method but GET, HEAD and
    OPTIONS) and comes from a page of another site (see refuse_cross_site_origin). A
    bearer token cannot be attached to such a page's request without a CORS preflight,
    which CORS refuses: requests authenticated by the Authorization header are not checked.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # Prefer httpOnly cookie, fall back to Authorization header
    cookie_token = request.cookies.get("ssp_access_token")
    jwt_token = cookie_token or token
    if not jwt_token:
        raise credentials_exception

    if cookie_token and request.method not in _SAFE_METHODS:
        refuse_cross_site_origin(request)

    # Decode the token
    payload = decode_access_token(jwt_token)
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

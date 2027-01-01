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

SECURITY (2026-12-23, BUG-590): a password reset or change ends the account's other sessions.
POST /reset-password and POST /users/me/change-password record the time (store_new_password),
and POST /refresh refuses a refresh token issued before it. Until then whoever had taken a session
over kept it, and its refresh token renewed itself. Access tokens stay valid until they expire,
as after Sign Out.

FIXED (2026-12-23): a password the hasher raises for (a NUL, more than 4096 characters, text with
no UTF-8 form) made /login and /login/oauth answer 500, only for an address that has an account:
it is a wrong password (password_matches). /register and /reset-password refuse it
(password_hash). A 422 of these routes no longer repeats the input, which may be a password or a
token (core.routing.NoInputInErrorsRoute).

NEW (2026-12-29, BUG-914): an address is confirmed with a link before alert e-mails go to it.
POST /register sends one, POST /confirm-email takes its token, and a reset confirms the address its
link went to (services/notification/email_confirmation.py).

SECURITY (2026-12-30, BUG-728): wrong passwords are counted per account too, whatever address they come
from (core/password_attempts.py). A browser or a network that signed in to the account before has a
count of its own: a stranger's guesses do not lock the merchant out there.

FIXED (2026-12-31, BUG-732): a wrong password was refused some tenths of a second sooner when the address
has no account, because there was no hash to compare it with. Whoever measured that learned who has an
account. It is compared with a hash of nobody's now (password_matches). POST /register still tells, on
purpose: it answers "User already exists", at three requests a minute.

FIXED (2026-12-31, BUG-734): the whole application stood still while a password was compared or hashed,
some tenths of a second each time. It goes on now, and the passwords wait for each other (password_turn).
"""

import json
import logging
import math
import secrets
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from jose import JWTError, jwt
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.deps import get_current_user, refuse_cross_site_origin
from core.exception_handlers import http_exception_handler
from core.logging import get_correlation_id
from core.password_attempts import (
    BROWSER_KNOWN_SECONDS,
    browser_cookie,
    count_wrong_password,
    counts_for,
    remember_network,
    seconds_to_wait,
)
from core.rate_limit import (
    AUTH_RATE_LIMIT,
    PASSWORD_RESET_RATE_LIMIT,
    REGISTER_RATE_LIMIT,
    get_client_key,
    limiter,
    reset_mail_quota_ok,
)
from core.routing import NoInputInErrorsRoute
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
    end_sessions,
    family_of,
    is_legacy_family,
    issued_before,
    new_family_id,
    read_marks,
    revoke_family,
)
from db.session import get_session
from models import User
from schemas.auth import (
    ConfirmEmailRequest,
    ForgotPasswordRequest,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserResponse,
)
from services.notification.email_confirmation import (
    address_key_of,
    confirm_address,
    decode_confirmation_token,
    for_address,
    send_confirmation_email,
)
from services.notification.password_reset_email import reset_mail_available, send_password_reset_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"], route_class=NoInputInErrorsRoute)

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


# By this one the account that signed in last knows the browser again (core.password_attempts). It opens
# no session, goes to the sign-in only, and stays after Sign Out.
_BROWSER_COOKIE = "ssp_browser"


def _set_browser_cookie(response: Response, user: User) -> None:
    response.set_cookie(
        key=_BROWSER_COOKIE,
        value=browser_cookie(user),
        httponly=True,
        secure=_COOKIE_SECURE,
        samesite=_COOKIE_SAMESITE,
        max_age=BROWSER_KNOWN_SECONDS,
        path="/api/v1/auth/login",
    )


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

# The answer to a new password when the account's sessions cannot be ended (Redis down).
PASSWORD_NOT_CHANGED = "The password could not be changed right now. Please try again."


def service_unavailable(detail: str) -> JSONResponse:
    """
    503 `detail` in the error body main.py's handler gives every HTTPException, no cookie touched.

    Answered, not raised: main.py's handler logs a raised 5xx at ERROR, and that event (like
    the one Sentry's FastAPI integration makes of a raised 5xx) may carry the request's body,
    where these routes get passwords, tokens and addresses.
    """
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": detail,
            "error": detail,
            "status_code": status.HTTP_503_SERVICE_UNAVAILABLE,
            "correlation_id": get_correlation_id(),
        },
    )


def _issue_tokens(
    user: User, family_id: str, issued_at: float, refresh_lifetime: timedelta | None = None
) -> tuple[str, str]:
    """
    An access token and a refresh token for `user`, in the session (family) `family_id`. The
    refresh token lives `refresh_lifetime`, or by default REFRESH_TOKEN_EXPIRE_DAYS.

    `issued_at` (iat, seconds since the epoch, with their fraction) is the time the caller began
    to check what it issues them on, the password or the marks of the old token, not the time of
    this call: a password reset that ran meanwhile then ends this session too
    (core.token_revocation).

    Besides sub and role, both carry the session (fid), the time they were issued (iat) and an
    id of their own (jti): before 2026-12-11 two tokens minted for one user in the same second
    were identical. POST /logout revokes the session of a refresh token; the fid of an access
    token is not checked (an access token is valid until it expires).
    """
    claims = {"sub": str(user.id), "role": user.role, FAMILY_CLAIM: family_id, "iat": issued_at}
    access_token = create_access_token({**claims, "jti": secrets.token_urlsafe(16)})
    refresh_token = create_refresh_token({**claims, "jti": secrets.token_urlsafe(16)}, expires_delta=refresh_lifetime)
    return access_token, refresh_token


def start_session(request: Request, response: Response, user: User, issued_at: float) -> tuple[str, str]:
    """
    Sign `user` in: tokens of a new session (_issue_tokens), set as the session cookies of `response`.
    The account knows the browser and its network from now on (core.password_attempts).
    """
    access_token, refresh_token = _issue_tokens(user, new_family_id(), issued_at)
    _set_auth_cookies(response, access_token, refresh_token)
    _set_browser_cookie(response, user)
    remember_network(user, get_client_key(request))
    return access_token, refresh_token


# The hasher keeps a processor busy for some tenths of a second with each password. One at a time, so that
# requests sent at once cannot pass a count of wrong passwords together, and in a thread, so that the
# application answers everybody else meanwhile. With so many waiting, the next would wait ten seconds or more.
_ONE_PASSWORD = CapacityLimiter(1)
MAX_PASSWORDS_WAITING = 40


@asynccontextmanager
async def password_turn(session: AsyncSession) -> AsyncIterator[None]:
    """
    The turn of one password: from the look at the counts to the count of a wrong one, or while a new one is
    hashed. Ask the database nothing in it: if it did not answer, nobody else would get a turn. Those that wait
    keep no connection: `session` gives its own back.

    429 when too many wait, and not a 503: a raised 5xx is an event in Sentry, one for each refused request.
    """
    await session.commit()  # what was read stays readable: expire_on_commit is off
    if _ONE_PASSWORD.statistics().tasks_waiting >= MAX_PASSWORDS_WAITING:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many passwords are waiting to be checked. Please try again in a minute.",
            headers={"Retry-After": "60"},
        )
    async with _ONE_PASSWORD:
        yield


# What a password is compared with when the address has no account, so that it takes as long: the hash of
# one that nobody knows, made like those of the accounts.
_HASH_OF_NOBODY = hash_password(secrets.token_urlsafe(32))


async def password_matches(user: User | None, password: str) -> bool:
    """
    Whether `password` is the user's, asked in a password_turn. One the hasher raises a ValueError for (a
    NUL, more than 4096 characters, text with no UTF-8 form) is not: no stored hash can come from it. Nor is
    any when the stored hash cannot be read, or without a user: these take as long to say as another one.
    """
    stored = _HASH_OF_NOBODY if user is None else user.hashed_password
    try:
        return await to_thread.run_sync(verify_password, password, stored) and user is not None
    except ValueError as exc:
        if user is not None:
            logger.warning("The password of user %s could not be checked: %s", user.id, type(exc).__name__)
            await password_matches(None, password)  # for the time it takes
        return False


def too_many_wrong_passwords(seconds: int, whose: str, way_out: str) -> HTTPException:
    """The refusal for `seconds`, with the `way_out` while somebody else is guessing: "" or ", or do this"."""
    minutes = math.ceil(seconds / 60)
    wait = "1 minute" if minutes == 1 else f"{minutes} minutes"
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Too many wrong passwords for this {whose}. Try again in {wait}{way_out}.",
        headers={"Retry-After": str(seconds)},
    )


async def _user_signing_in(
    session: AsyncSession, email: str, password: str, network: str, cookie: str | None = None
) -> User:
    """
    The active account of `email` (lower-cased by the caller) with this password. Otherwise a 401, a 403
    for a deactivated account, or a 429 after too many wrong passwords (core.password_attempts.counts_for,
    which tells the clients the account knows from strangers by `network` and `cookie`).
    """
    user = None
    if "\x00" not in email:  # any text gets to /login/oauth, and the database's driver raises for a NUL
        result = await session.execute(select(User).where(User.email == email))
        user = result.scalars().first()

    async with password_turn(session):
        counts = counts_for(email, user, network, cookie)
        if seconds := seconds_to_wait(counts):
            # The new password starts the counts anew, and the account knows the network it came from.
            reset = ", or reset your password and open the emailed link on this device"
            raise too_many_wrong_passwords(seconds, "email address", reset if reset_mail_available() else "")
        if not await password_matches(user, password) or user is None:
            count_wrong_password(counts, user)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect email or password",
            )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated",
        )
    return user


async def password_hash(session: AsyncSession, password: str) -> str | None:
    """The hash of a new password, or None for one the hasher does not take (see password_matches)."""
    async with password_turn(session):
        try:
            return await to_thread.run_sync(hash_password, password)
        except ValueError:
            return None


async def store_new_password(session: AsyncSession, user: User, hashed_password: str, superseded: str) -> bool:
    """
    Store the hash of a new password of `user` and end the sessions opened before it, for
    refreshing (core.token_revocation.end_sessions). False when they cannot be ended: nothing
    is changed then. Access tokens stay valid until they expire (60 minutes).

    What let the caller in (the old password, a reset token) was checked a while ago: when another
    request has stored a new password since, this one is refused with a 400 `superseded`, and that
    password and the sessions opened with it stay. The row is locked until the commit.

    The time is recorded twice. Before the password is stored, so that a store that cannot be
    written refuses the change. And after it: until then a sign-in with the old password, or a
    refresh that found no record, could still issue a token later than the first record. Their
    tokens are dated before they read the password or the record, so the second one refuses
    them. When just the second cannot be written, the password is changed and the first stands.
    """
    user_id = str(user.id)
    replaced = user.hashed_password
    await session.refresh(user, attribute_names=["hashed_password"], with_for_update={"key_share": True})
    if user.hashed_password != replaced:
        logger.warning("A new password of user %s was refused: another one was stored meanwhile", user_id)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=superseded)

    try:
        await end_sessions(user_id)
    except RevocationStoreError as exc:
        logger.warning("The password of user %s was not changed: its sessions could not be ended (%s)", user_id, exc)
        return False

    user.hashed_password = hashed_password
    session.add(user)
    await session.commit()

    try:
        await end_sessions(user_id)
    except RevocationStoreError as exc:
        logger.warning(
            "The password of user %s was changed, but a session opened or renewed while it was "
            "being stored may not be ended (%s)",
            user_id,
            exc,
        )
    return True


def _remaining_life(token_payload: Mapping[str, Any]) -> timedelta:
    """
    The time a refresh token has left: a refresh token minted to live that long expires with it
    (to the second). python-jose has checked its exp, which security.py sets on every refresh
    token, against the time in whole seconds: in the token's last second the time left is 0 or
    less, and POST /refresh refuses the token (a lifetime of 0 is none to create_refresh_token,
    which then gives 7 days). A token without an exp has no time left.
    """
    return timedelta(seconds=int(token_payload.get("exp", 0)) - time.time())


def _decoded(decode: Callable[[str], Any], raw_token: str, kind: str) -> Any:
    """
    `decode`, a decoder of core.security, for text taken from a request: what it gives for a
    valid `kind` token, or None, for any text. Text python-jose cannot parse is no token:
    whatever it raises (an Exception, not a BaseException such as a cancellation) is taken for
    None, with a warning that names the exception's class and nothing of the token.

    The decoders catch python-jose's JWTError only, and python-jose raises more, before it
    checks the signature: it encodes the token as UTF-8 outside its own error handling
    (UnicodeEncodeError for text with no UTF-8 form, a lone surrogate "\\ud800", which JSON can
    spell), and it json-loads the header catching only ValueError (RecursionError for a header
    of JSON nested too deep: on Python 3.11, fewer than its recursion limit of 1,000 levels,
    1.3 KB of base64).
    """
    try:
        return decode(raw_token)
    except Exception as exc:
        logger.warning("A %s token python-jose cannot parse (%s) is taken for no token", kind, type(exc).__name__)
        return None


def _refresh_claims(raw_token: str) -> dict[str, Any] | None:
    """
    decode_refresh_token for text taken from a request: the claims of a valid refresh token,
    or None, for any text (text python-jose cannot parse is no token: _decoded).

    FIX (2026-12-11): a token with no UTF-8 form went through as UnicodeEncodeError: POST
    /refresh and POST /logout answered 500 to such a body, and Sign Out then deleted no cookie.
    FIX (2026-12-21): only UnicodeEncodeError was caught: a token with a deeply nested header,
    in the body or the cookie, made both routes answer 500 the same way, and in production
    main.py's handler sent an alert (Slack and e-mail) for each such request.
    """
    return _decoded(decode_refresh_token, raw_token, "refresh")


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
# get_current_user is core.deps.get_current_user (imported above): the bearer token when
# the request carries one (since 2026-12-15), else the session cookie. Until 2026-12-10
# this module had its own bearer-only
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
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
):
    """Create a new user account. Its address gets a link that confirms it."""
    email = payload.email.lower()

    result = await session.execute(select(User).where(User.email == email))
    existing = result.scalars().first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User already exists",
        )

    hashed_password = await password_hash(session, payload.password)
    if hashed_password is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password has characters that cannot be used",
        )

    user = User(
        email=email,
        hashed_password=hashed_password,
        full_name=payload.full_name,
    )

    session.add(user)
    # Not refreshed afterwards: the row holds what was just set (expire_on_commit is off), and a
    # read would open a transaction that stays open until the e-mail below has been sent.
    try:
        await session.commit()
    except IntegrityError:  # another request has registered the address since the lookup
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="User already exists") from None

    background_tasks.add_task(send_confirmation_email, user.id, user.email, get_client_key(request))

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
    issued_at = time.time()  # before the password is read (_issue_tokens)
    cookie = request.cookies.get(_BROWSER_COOKIE, "")
    user = await _user_signing_in(session, payload.email.lower(), payload.password, get_client_key(request), cookie)

    access_token, refresh_token = start_session(request, response, user, issued_at)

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
    choosing (see the module docstring). For the same reason every caller is a stranger to the
    account here (BUG-728): such a page could use up the wrong passwords of a visitor it knows.
    """
    issued_at = time.time()  # before the password is read (_issue_tokens)
    user = await _user_signing_in(session, form_data.username.lower(), form_data.password, get_client_key(request))

    access_token, refresh_token = _issue_tokens(user, new_family_id(), issued_at)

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
    of a session that was signed out (POST /logout) is refused like a dead one, and so is one
    issued before the account's password was last reset or changed. When the list of signed-out
    sessions and that time cannot be read (Redis down), 503 REFRESH_UNAVAILABLE and the cookies
    stay: fail closed. They are read after every other check but one, so those refusals do not
    depend on Redis. The one after it refuses a token from before sessions existed that has no
    time left, measured right before the new tokens are made: during an outage such a token
    gets the 503, and within a second python-jose refuses it as expired.

    A session started before sessions existed keeps the expiry of the token it started from:
    the new refresh token expires with the token presented, so every such session ends at most
    7 days after the deploy. Such a token with no time left is refused like a dead one. A
    session started since gets REFRESH_TOKEN_EXPIRE_DAYS at each refresh, as before.

    Text python-jose cannot parse, in the cookie or the body, is refused like a dead token
    (_refresh_claims).

    FIXED (2026-12-11, follow-up of BUG-385): every signed, unexpired refresh token was renewed,
    so a copy of one outlived Sign Out and could be renewed indefinitely.
    FIXED (2026-12-21): at the expiry instant of a token from before sessions existed, the time
    it had left was timedelta(0), and that refresh minted a token of 7 days (in the second
    after, one that had expired already); and a token with a header of JSON nested too deep
    answered 500.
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

    # Was the token's session signed out, or ended by a new password? Never log the token. The
    # new tokens are dated before the store is read: a password changed from now on ends them.
    family = family_of(token_payload, raw_token)
    issued_at = time.time()
    try:
        marks = await read_marks(family, str(user.id))
    except RevocationStoreError as exc:
        logger.warning("Session refresh answered 503: the signed-out sessions could not be read (%s)", exc)
        return service_unavailable(REFRESH_UNAVAILABLE)
    if marks.signed_out:
        logger.warning("Refused a refresh token of a signed-out session (user %s)", user.id)
        return await _refuse_refresh(request, status.HTTP_401_UNAUTHORIZED, "Invalid or expired refresh token")
    if issued_before(token_payload, marks.valid_after):
        logger.warning("Refused a refresh token issued before the last change of the password (user %s)", user.id)
        return await _refuse_refresh(request, status.HTTP_401_UNAUTHORIZED, "Invalid or expired refresh token")

    # Create new tokens, in the same session; a session from before sessions existed is not
    # renewed past the token it started from, and one with no time left is refused like a dead
    # token: create_refresh_token takes a lifetime of 0 for none given (7 days).
    lifetime = _remaining_life(token_payload) if is_legacy_family(family) else None
    if lifetime is not None and lifetime <= timedelta(0):
        return await _refuse_refresh(request, status.HTTP_401_UNAUTHORIZED, "Invalid or expired refresh token")
    new_access_token, new_refresh_token = _issue_tokens(user, family, issued_at, refresh_lifetime=lifetime)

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
    FIXED (2026-12-21): a token python-jose raised other errors on (a header of JSON nested too
    deep), in the body or the cookie, made Sign Out answer 500 before the cookies were deleted
    and anything was revoked; it is taken for no token now (_refresh_claims).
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


# ───────────────────────────── The e-mail address ───────────────────────────── #

# Every refusal of a token by POST /confirm-email: a 400, never a 401, for the reason of _RESET_REFUSED.
_CONFIRMATION_REFUSED = "This confirmation link is not valid any more"


@router.post("/confirm-email", status_code=status.HTTP_200_OK)
@limiter.limit(AUTH_RATE_LIMIT)
async def confirm_email(
    request: Request,
    payload: ConfirmEmailRequest,
    session: AsyncSession = Depends(get_session),
):
    """
    Confirm an account's e-mail address with the token of a confirmation link: alert e-mails go to
    it from then on (BUG-914). Needs no session: the link may be opened on another device.

    The link may be used again, for as long as it is valid and the account has the address.
    """
    link = _decoded(decode_confirmation_token, payload.token, "confirmation")
    user = await session.get(User, link[0]) if link else None

    if user is None or not await confirm_address(session, user, link[1]):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_CONFIRMATION_REFUSED,
        )
    await session.commit()
    logger.info("E-mail address of user %s confirmed", user.id)

    return {"message": "E-mail address confirmed"}


# ───────────────────────────── Password Reset ───────────────────────────── #

# Who a reset token is signed for when the address has no active account.
_NO_ACCOUNT = UUID(int=0)

# The answer of POST /forgot-password when no reset e-mail can be sent: the same for every address.
RESET_MAIL_UNAVAILABLE = "Password reset by e-mail is not available right now. Please contact support."

# Every refusal of a token by POST /reset-password. A 400, never a 401: the frontend's API client
# answers a 401 by refreshing the session and then sending the browser to the login page as "expired".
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
    has not had three of them in the last half hour.

    503 for every address, before the address is looked at, when no e-mail can be sent
    (SendGrid not configured, or no usable FRONTEND_URL to link to).

    FIXED (2026-12-11, BUG-352): the token was signed and thrown away, and the answer said
    a link had been sent: nothing was ever sent.
    """
    if not reset_mail_available():
        # Answered, not raised (service_unavailable): each raised 503 sent the address typed to
        # Sentry, in the request body. A warning is only a breadcrumb there, and it names no address.
        logger.warning(
            "Password reset e-mail cannot be sent: SendGrid or FRONTEND_URL is not configured (answered 503)"
        )
        return service_unavailable(RESET_MAIL_UNAVAILABLE)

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
    token = for_address(create_reset_token(account_id), email)
    within_quota = reset_mail_quota_ok(email)
    recipient = user.email if active and within_quota else None
    logger.info(
        "Password reset requested for %s%s",
        requested_for,
        "" if within_quota else " (e-mail quota for the address used up: nothing sent)",
    )
    background_tasks.add_task(send_password_reset_email, recipient, token)

    return {"message": "If that email exists, a reset link has been sent"}


def _reset_token_subject(raw_token: str) -> str | None:
    """
    decode_reset_token for text taken from a request: the account id of a valid reset token,
    or None, for any text (text python-jose cannot parse is no token: _decoded).

    FIX (2026-12-21): POST /reset-password called decode_reset_token itself, so a token with no
    UTF-8 form or with a header of JSON nested too deep made it answer 500 instead of its 400,
    and in production main.py's handler sent an alert (Slack and e-mail) for each such request.
    """
    return _decoded(decode_reset_token, raw_token, "reset")


def _issued_at(token: str) -> int | float | None:
    """
    The `iat` claim of a token decode_reset_token accepted; None when it has none. Catching
    JWTError is enough here: python-jose has parsed this text and checked its signature already,
    so the only error left is that it has expired since, a JWTError.
    """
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
    does (BUG-126). Every refusal of the token is a 400. A new password that cannot be used is a
    422, whatever is wrong with it: the reset page takes a 400 for a dead link.

    A reset ends the account's sessions: no refresh token issued before it is renewed any more
    (store_new_password). It signs nobody in. Not ended: access tokens, valid until they expire
    (60 minutes). When the sessions cannot be ended (Redis down), 503 PASSWORD_NOT_CHANGED: the
    password stays as it was, and the token can be used again.

    It also confirms the account's address, which the link went to (BUG-914). And whoever had to wait
    after too many wrong passwords can sign in with the new one at once (BUG-728).

    FIXED (2026-12-11, BUG-352): an inactive account could set a new password, and a token
    without iat skipped the check that it had not been used.
    FIXED (2026-12-21): a token python-jose cannot parse (no UTF-8 form, a header of JSON nested
    too deep) answered 500; it is no token now (_reset_token_subject), refused with the 400.
    FIXED (2026-12-23, BUG-590): the account's sessions stayed signed in, a thief's included.
    """
    user_id = _reset_token_subject(payload.token)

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

    hashed_password = await password_hash(session, payload.new_password)
    if hashed_password is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="New password has characters that cannot be used",
        )

    # A link to an address the account no longer has is refused here as well: users.updated_at is
    # taken before a change is stored, and a link asked for in between is newer than it.
    address_key = address_key_of(payload.token)  # None: sent before links named their address
    if address_key is not None and not await confirm_address(session, user, address_key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_RESET_REFUSED,
        )

    if not await store_new_password(session, user, hashed_password, _RESET_REFUSED):
        return service_unavailable(PASSWORD_NOT_CHANGED)
    remember_network(user, get_client_key(request), always=True)
    logger.info("Password reset for user %s", user.id)

    return {"message": "Password reset successfully"}


# Sign-in from inside the Shopify admin (POST /auth/shopify/session) lives in auth_shopify.py.
from api.v1.routes.auth_shopify import router as shopify_session_router  # noqa: E402

router.include_router(shopify_session_router)

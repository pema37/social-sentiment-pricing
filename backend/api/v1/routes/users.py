# backend/api/v1/routes/users.py

"""
User routes: the signed-in user's own account (/users/me), and the administrator's user list.

SECURITY (2026-12-23): a session alone could take the account over. PATCH /me changed the e-mail
address without the account's password, and POST /auth/forgot-password then mailed the reset link
to the new address; DELETE /me deactivated the account. Whoever held a session could do it: a
borrowed browser, a stolen token, and every member of a Shopify shop's staff, who get a session
of the account the shop is linked to by opening the app (POST /auth/shopify/session). Now a new
address and the deactivation need the account's current password, at the pace of a sign-in
(AUTH_RATE_LIMIT), and after a change the old address is told (email_change_notice.py).

FIXED (2026-12-23): POST /me/change-password answered 500 for a password the hasher raises for (a
NUL, more than 4096 characters, text with no UTF-8 form), as the current or the new one. It is a
400 like any other wrong or unusable password. A new one has at most 128 characters, as on
POST /auth/reset-password, and is none that too many people use (2026-12-30, BUG-731).

SECURITY (2026-12-23, BUG-590): POST /me/change-password ends the account's other sessions, as
POST /auth/reset-password does, and signs its caller in anew.

NEW (2026-12-29, BUG-914): alert e-mails go to a confirmed address only. PATCH /me sends a new
address the link that confirms it, POST /me/email-confirmation sends another one, and the answers
say whether the address is confirmed (email_verified).

SECURITY (2026-12-31, BUG-730): wrong current passwords are counted per account, as at the sign-in.
The limit per visitor alone let whoever held a session guess on from one address after the other.
"""

import logging
import re
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr, Field, SecretStr, field_validator
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import select

from api.v1.routes.auth import (
    PASSWORD_NOT_CHANGED,
    password_hash,
    password_matches,
    password_turn,
    require_role,
    service_unavailable,
    start_session,
    store_new_password,
    too_many_wrong_passwords,
)
from core.common_passwords import COMMON_PASSWORD, is_common_password
from core.deps import get_current_user, get_user_and_release_connection
from core.password_attempts import count_wrong_password, counts_for_current_password, seconds_to_wait
from core.rate_limit import AUTH_RATE_LIMIT, WRITE_RATE_LIMIT, get_client_key, limiter
from core.routing import NoInputInErrorsRoute
from db.session import get_session
from models import User
from schemas.auth import StorableText
from schemas.common import PaginatedResponse, PaginationParams
from services.integration.account_closing import clean_up_stores, disconnect_stores
from services.notification.email_change_notice import send_email_change_notice
from services.notification.email_confirmation import Sending, send_confirmation_email
from services.notification.password_reset_email import reset_mail_available

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/users", tags=["users"], route_class=NoInputInErrorsRoute)

_PASSWORD_INCORRECT = "Current password is incorrect"
_PASSWORD_NEEDED_FOR_EMAIL = "Enter your current password to change your e-mail address."
_PASSWORD_NEEDED_TO_DEACTIVATE = "Enter your current password to deactivate your account."
_TOO_MANY_CONFIRMATIONS = "Too many confirmation e-mails were requested. Please try again later."
_CONFIRMATION_NOT_SENT = "The confirmation e-mail could not be sent. Please try again later."

# As schemas/auth.py NewPassword: bcrypt reads the first 72 bytes only.
_NEW_PASSWORD_MAX_LENGTH = 128


# ───────────────────── Schemas ───────────────────── #


class UserUpdateRequest(BaseModel):
    username: StorableText | None = None
    email: EmailStr | None = None
    full_name: StorableText | None = Field(default=None, max_length=255)
    # Needed for a new e-mail address only.
    current_password: SecretStr | None = None


class AccountDeactivationRequest(BaseModel):
    # Optional here, so that a request without it gets the route's own 400.
    current_password: SecretStr | None = None


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(repr=False)
    new_password: str = Field(repr=False)


class WalletUpdateRequest(BaseModel):
    eth_wallet_address: str | None = None
    bsv_wallet_address: str | None = None

    @field_validator("eth_wallet_address")
    @classmethod
    def validate_eth_address(cls, v):
        if v is None:
            return v
        # Ethereum addresses: 0x followed by 40 hex characters
        if not re.match(r"^0x[a-fA-F0-9]{40}$", v):
            raise ValueError("Invalid Ethereum address format")
        return v.lower()  # Normalize to lowercase

    @field_validator("bsv_wallet_address")
    @classmethod
    def validate_bsv_address(cls, v):
        if v is None:
            return v
        # BSV addresses: typically start with 1 or 3, or PayMail format
        # Allow PayMail (email-like) or standard addresses
        if "@" in v:
            # PayMail format (e.g., $pema12@handcash.io)
            return v
        if not re.match(r"^[13][a-km-zA-HJ-NP-Z1-9]{25,34}$", v):
            raise ValueError("Invalid BSV address format")
        return v


class UserDetailResponse(BaseModel):
    id: UUID
    email: str
    username: str | None
    full_name: str | None
    role: str
    is_active: bool
    email_verified: bool
    eth_wallet_address: str | None
    bsv_wallet_address: str | None

    class Config:
        from_attributes = True


class EmailConfirmationResponse(BaseModel):
    status: Literal["sent", "already_confirmed"]


class WalletResponse(BaseModel):
    eth_wallet_address: str | None
    bsv_wallet_address: str | None


# ───────────────────── User Self-Management ───────────────────── #


async def _require_current_password(
    request: Request, session: AsyncSession, user: User, given: SecretStr | None, needed: str
) -> None:
    """
    400 `needed` without a password, 400 "Current password is incorrect" with one that is not `user`'s,
    and 429, whatever it is, after too many of those (core.password_attempts).
    """
    password = "" if given is None else given.get_secret_value()
    if not password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=needed)
    counts = counts_for_current_password(user, get_client_key(request))
    async with password_turn(session):
        if seconds := seconds_to_wait(counts):
            raise too_many_wrong_passwords(seconds, "account", _way_out(own=seconds_to_wait(counts[:1]) > 0))
        if not await password_matches(user, password):
            count_wrong_password(counts, user)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_PASSWORD_INCORRECT)


def _way_out(own: bool) -> str:
    """
    What helps at once against too many wrong passwords: this visitor's `own`, or somebody else's. Those do
    not count for a network the account knows, and it knows one after a sign-in with the password there.
    """
    if not own:
        return ", or sign in again with your password on this device first"
    if reset_mail_available():
        return ', or sign out and reset your password with "Forgot password?"'
    return ""


@router.get("/me", response_model=UserDetailResponse)
async def get_my_profile(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Get current user's profile."""
    return current_user


async def _refuse_if_taken(session: AsyncSession, account_id: UUID, email: str | None, username: str | None) -> None:
    """400 when another account has the address or the user name. None: not asked for."""
    wanted = ((User.email, email, "Email already in use"), (User.username, username, "Username already in use"))
    for column, value, detail in wanted:
        if value is None:
            continue
        others = await session.execute(select(User.id).where(column == value, User.id != account_id))
        if others.scalars().first() is not None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


@router.patch("/me", response_model=UserDetailResponse)
@limiter.limit(AUTH_RATE_LIMIT)
async def update_my_profile(
    request: Request,
    payload: UserUpdateRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """
    Update current user's profile (username, full name, email).

    A new e-mail address needs `current_password`; the stored one, in any case, is no change
    and needs none. A refusal changes nothing. After a change the old address gets a notice, and
    the new one, which is not confirmed, a link that confirms it.
    """
    old_email = current_user.email
    email = payload.email.lower() if payload.email is not None else None
    email_changes = email is not None and email != old_email.lower()

    if email_changes:
        # Before the lookup below, whose answer says which addresses have an account.
        given, needed = payload.current_password, _PASSWORD_NEEDED_FOR_EMAIL
        await _require_current_password(request, session, current_user, given, needed)
    unique = (current_user.id, email if email_changes else None, payload.username)
    await _refuse_if_taken(session, *unique)

    if email_changes:
        current_user.email = email
        current_user.email_verified_at = None
        # Written even if it was NULL when it was read: a link to the old address may have been
        # opened since (BUG-914).
        flag_modified(current_user, "email_verified_at")
    if payload.username is not None:
        current_user.username = payload.username
    if payload.full_name is not None:
        current_user.full_name = payload.full_name

    session.add(current_user)
    # Not refreshed afterwards: the row holds what was just set (expire_on_commit is off), and a
    # read would open a transaction that stays open until the e-mails below have been sent.
    try:
        await session.commit()
    except IntegrityError:  # another account has taken the address since the lookup
        await session.rollback()
        await _refuse_if_taken(session, *unique)
        raise

    if email_changes:
        logger.info("E-mail address of user %s changed", current_user.id)
        background_tasks.add_task(send_email_change_notice, current_user.id, old_email)
        background_tasks.add_task(send_confirmation_email, current_user.id, email, get_client_key(request))

    return current_user


@router.post("/me/email-confirmation", response_model=EmailConfirmationResponse)
@limiter.limit(AUTH_RATE_LIMIT)
async def send_my_email_confirmation(
    request: Request,
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Send the account's address the link that confirms it (POST /auth/confirm-email), unless it is
    confirmed already.

    429 when too many of these e-mails were asked for, 503 when none can be sent.
    """
    if current_user.email_verified:
        return {"status": "already_confirmed"}

    outcome = await send_confirmation_email(current_user.id, current_user.email, get_client_key(request))
    if outcome is Sending.TOO_MANY:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=_TOO_MANY_CONFIRMATIONS)
    if outcome is not Sending.SENT:
        return service_unavailable(_CONFIRMATION_NOT_SENT)
    return {"status": "sent"}


@router.put("/me/wallet", response_model=WalletResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def update_my_wallet(
    request: Request,
    payload: WalletUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Update current user's wallet addresses (ETH and/or BSV)."""

    if payload.eth_wallet_address is not None:
        current_user.eth_wallet_address = payload.eth_wallet_address

    if payload.bsv_wallet_address is not None:
        current_user.bsv_wallet_address = payload.bsv_wallet_address

    session.add(current_user)
    await session.commit()
    await session.refresh(current_user)

    return WalletResponse(
        eth_wallet_address=current_user.eth_wallet_address,
        bsv_wallet_address=current_user.bsv_wallet_address,
    )


@router.get("/me/wallet", response_model=WalletResponse)
async def get_my_wallet(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Get current user's wallet addresses."""
    return WalletResponse(
        eth_wallet_address=current_user.eth_wallet_address,
        bsv_wallet_address=current_user.bsv_wallet_address,
    )


@router.post("/me/change-password", status_code=status.HTTP_200_OK)
@limiter.limit(AUTH_RATE_LIMIT)
async def change_my_password(
    request: Request,
    response: Response,
    payload: PasswordChangeRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """
    Change current user's password.

    The account's sessions end: no refresh token issued before the change is renewed any more
    (store_new_password), and the caller gets the cookies of a new session. Not ended: access
    tokens, valid until they expire (60 minutes). When the sessions cannot be ended (Redis
    down), 503 PASSWORD_NOT_CHANGED: the password and every session stay as they were.
    """

    given = SecretStr(payload.current_password)
    await _require_current_password(request, session, current_user, given, _PASSWORD_INCORRECT)

    if payload.current_password == payload.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be different from current password",
        )

    if len(payload.new_password) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be at least 8 characters",
        )

    if len(payload.new_password) > _NEW_PASSWORD_MAX_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"New password must be at most {_NEW_PASSWORD_MAX_LENGTH} characters",
        )

    if is_common_password(payload.new_password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=COMMON_PASSWORD)

    hashed_password = await password_hash(session, payload.new_password)
    if hashed_password is None:
        # The hasher takes no NUL and no text without a UTF-8 form.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password has characters that cannot be used",
        )

    if not await store_new_password(session, current_user, hashed_password, _PASSWORD_INCORRECT):
        return service_unavailable(PASSWORD_NOT_CHANGED)
    # Dated now, after the time from which the account's refresh tokens are accepted.
    start_session(request, response, current_user, time.time())

    return {"message": "Password changed successfully"}


@router.delete("/me", status_code=status.HTTP_200_OK)
@limiter.limit(AUTH_RATE_LIMIT)
async def delete_my_account(
    request: Request,
    payload: AccountDeactivationRequest | None = None,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """
    Delete current user's account (soft delete - deactivates). Needs `current_password`.

    CHANGED 2026-12-23 (BUG-812): its stores are disconnected with it, and their credentials
    are forgotten. The account is closed whatever a store answers.
    """
    given = payload.current_password if payload is not None else None
    await _require_current_password(request, session, current_user, given, _PASSWORD_NEEDED_TO_DEACTIVATE)

    current_user.is_active = False
    session.add(current_user)
    await disconnect_stores(session, current_user.id)
    await session.commit()
    await clean_up_stores(session, current_user.id, forget_tokens=True)

    return {"message": "Account deactivated successfully"}


# ───────────────────── Admin Endpoints ───────────────────── #


@router.get("/", response_model=PaginatedResponse[UserDetailResponse])
async def list_all_users(
    request: Request,
    pagination: PaginationParams = Depends(),
    current_user: User = Depends(require_role("ADMIN")),
    session: AsyncSession = Depends(get_session),
):
    """List all users (Admin only)."""
    count_query = select(func.count()).select_from(User)
    count_result = await session.execute(count_query)
    total = count_result.scalar_one()

    stmt = select(User).offset(pagination.offset).limit(pagination.page_size)
    result = await session.execute(stmt)
    users = list(result.scalars().all())

    total_pages = (total + pagination.page_size - 1) // pagination.page_size

    return PaginatedResponse(
        items=users,
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        total_pages=total_pages,
    )


@router.get("/{user_id}", response_model=UserDetailResponse)
async def get_user_by_id(
    request: Request,
    user_id: UUID,
    current_user: User = Depends(require_role("ADMIN")),
    session: AsyncSession = Depends(get_session),
):
    """Get a specific user by ID (Admin only)."""
    user = await session.get(User, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    return user


@router.patch("/{user_id}/deactivate", status_code=status.HTTP_200_OK)
@limiter.limit(WRITE_RATE_LIMIT)
async def deactivate_user(
    request: Request,
    user_id: UUID,
    current_user: User = Depends(require_role("ADMIN")),
    session: AsyncSession = Depends(get_session),
):
    """
    Deactivate a user account (Admin only).

    CHANGED 2026-12-23 (BUG-812): its stores are disconnected with it. They keep their credentials,
    and stay disconnected when the account is activated again: the merchant connects them.
    """
    user = await session.get(User, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    if user.id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot deactivate your own account",
        )

    user.is_active = False
    session.add(user)
    await disconnect_stores(session, user.id)
    await session.commit()
    await clean_up_stores(session, user.id, forget_tokens=False)

    return {"message": f"User {user.email} deactivated"}


@router.patch("/{user_id}/activate", status_code=status.HTTP_200_OK)
@limiter.limit(WRITE_RATE_LIMIT)
async def activate_user(
    request: Request,
    user_id: UUID,
    current_user: User = Depends(require_role("ADMIN")),
    session: AsyncSession = Depends(get_session),
):
    """Reactivate a user account (Admin only)."""
    user = await session.get(User, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    user.is_active = True
    session.add(user)
    await session.commit()

    return {"message": f"User {user.email} activated"}

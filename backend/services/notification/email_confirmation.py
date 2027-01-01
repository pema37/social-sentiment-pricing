# backend/services/notification/email_confirmation.py
"""
The confirmation of an account's e-mail address: the link, its token and the e-mail (BUG-914).

An account takes any address, somebody else's too, and alert e-mails carry names its holder has
chosen. So none goes out before the address is confirmed (users.email_verified_at): by the link of
this e-mail (POST /api/v1/auth/confirm-email), or by a password reset with a link that was sent to
it (for_address). Whoever writes users.email clears the mark.

The link goes to settings.FRONTEND_URL + /confirm-email?token=<token>. The token names the account
and, by a keyed hash, the address it was sent to: never the address itself, which could be read in
the link.

The rules of password_reset_email.py hold here too: nothing raises, and neither the address nor the
token or the link is logged. The text is the same for everybody, since it may reach a stranger.
"""

import hashlib
import hmac
import html
import logging
from datetime import UTC, datetime, timedelta
from enum import Enum
from uuid import UUID

from jose import JWTError, jwt
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.rate_limit import (
    confirmation_mail_quota_ok,
    confirmation_reminder_ok,
    take_back_confirmation_mail,
    take_back_confirmation_reminder,
)
from core.security import ALGORITHM, SECRET_KEY
from models.user import User
from services.notification import sendgrid_client
from services.notification.password_reset_email import frontend_base_url

logger = logging.getLogger(__name__)

CONFIRM_PATH = "/confirm-email"
SUBJECT = "Confirm your e-mail address for ActualPrice"
CATEGORY = "email_confirmation"

CONFIRMATION_TOKEN_EXPIRE_DAYS = 3
_TOKEN_TYPE = "email_confirmation"
# The claim that names the address a link was sent to.
_ADDRESS_CLAIM = "adr"


# ───────────────────── The token ───────────────────── #


def _address_key(address: str) -> str:
    """`address` as a token names it. Keyed: a plain hash could be matched against a list of addresses."""
    message = b"email-confirmation\x00" + address.encode()
    return hmac.new(SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()[:32]


def create_confirmation_token(account_id: UUID, address: str) -> str:
    """A token that confirms `address` for the account, and nothing else."""
    claims = {
        "sub": str(account_id),
        _ADDRESS_CLAIM: _address_key(address),
        "type": _TOKEN_TYPE,
        "exp": datetime.now(UTC) + timedelta(days=CONFIRMATION_TOKEN_EXPIRE_DAYS),
    }
    return jwt.encode(claims, SECRET_KEY, algorithm=ALGORITHM)


def decode_confirmation_token(token: str) -> tuple[UUID, str] | None:
    """The account and the address key of a valid confirmation token; None for every other token."""
    try:
        claims = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"require_exp": True})
    except JWTError:
        return None
    if claims.get("type") != _TOKEN_TYPE:
        return None
    try:
        return UUID(claims.get("sub", "")), claims.get(_ADDRESS_CLAIM, "")
    except ValueError:
        return None


def for_address(reset_token: str, address: str) -> str:
    """`reset_token`, signed anew with the address its link is sent to."""
    claims = jwt.get_unverified_claims(reset_token)  # the caller has just made it
    return jwt.encode({**claims, _ADDRESS_CLAIM: _address_key(address)}, SECRET_KEY, algorithm=ALGORITHM)


def address_key_of(reset_token: str) -> str | None:
    """The address key of a reset token that decode_reset_token has accepted; None when it names no address."""
    return jwt.get_unverified_claims(reset_token).get(_ADDRESS_CLAIM)


# ───────────────────── The mark ───────────────────── #


async def confirm_address(session: AsyncSession, user: User, address_key: str) -> bool:
    """
    Mark the address of `user` confirmed, when it is the one `address_key` names. The caller commits.

    False when the account has another address or is closed. The UPDATE looks again: both may change
    after `user` was read, and it waits for a change that is being stored.
    """
    if _address_key(user.email) != address_key:
        return False
    marked = await session.execute(
        update(User)
        .where(User.id == user.id, User.email == user.email, User.is_active.is_(True))
        .values(
            email_verified_at=func.coalesce(User.email_verified_at, datetime.now(UTC)),
            updated_at=User.updated_at,  # kept: a change of the account ends the reset links sent before it
        )
        .execution_options(synchronize_session=False)
    )
    return marked.rowcount == 1


# ───────────────────── The e-mail ───────────────────── #

_ENTERED = "This e-mail address was entered for an ActualPrice account."
_OPEN = "To confirm that it is yours, open this link and press the button on the page:"
_WHY = (
    "ActualPrice sends alert e-mails to a confirmed address only. "
    "Until you confirm this one, the account's alerts are shown in the app."
)
_VALID = "The link works for three days. You can get a new one in the app, under Settings, Notifications."
_NOT_YOU = "If you did not enter this address, ignore this e-mail and do not confirm it: no alerts are sent to you."


def _text(link: str) -> str:
    return f"Hello,\n\n{_ENTERED} {_OPEN}\n\n{link}\n\n{_WHY}\n\n{_VALID}\n\n{_NOT_YOU}\n\nActualPrice\n"


def _html(link: str) -> str:
    href = html.escape(link, quote=True)
    return (
        "<div style=\"font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; "
        'max-width: 560px; color: #1f2937; line-height: 1.5;">'
        f"<p>Hello,</p><p>{_ENTERED} {_OPEN}</p>"
        f'<p><a href="{href}" style="display: inline-block; padding: 10px 18px; background: #2563eb; '
        'color: #ffffff; text-decoration: none; border-radius: 6px;">Confirm this address</a></p>'
        f'<p style="font-size: 13px; color: #6b7280; word-break: break-all;">{href}</p>'
        f"<p>{_WHY}</p><p>{_VALID}</p><p>{_NOT_YOU}</p><p>ActualPrice</p>"
        "</div>"
    )


class Sending(Enum):
    """What became of a confirmation e-mail."""

    SENT = "sent"
    TOO_MANY = "a limit is used up (core/rate_limit.py)"
    REFUSED = "not configured, refused by SendGrid, or no connection to it: it did not go out"
    UNKNOWN = "no answer from SendGrid: it may have gone out"


async def send_confirmation_email(account_id: UUID, address: str, client: str | None = None) -> Sending:
    """
    E-mail `address` a link that confirms it for the account. `client`: the visitor who asked for it
    (core.rate_limit.get_client_key). Never raises: it is a background task too.
    """
    try:
        base_url = frontend_base_url()
        if base_url is None or not sendgrid_client.is_configured():
            logger.warning("Confirmation e-mail not sent: SendGrid or FRONTEND_URL is not configured")
            return Sending.REFUSED
        if not confirmation_mail_quota_ok(account_id, address, client):
            logger.info("Confirmation e-mail of user %s not sent: too many were sent already", account_id)
            return Sending.TOO_MANY
        link = f"{base_url}{CONFIRM_PATH}?token={create_confirmation_token(account_id, address)}"
        result = await sendgrid_client.send_mail(
            to=address,
            subject=SUBJECT,
            text=_text(link),
            html=_html(link),
            categories=[CATEGORY],
            disable_tracking=True,  # click tracking would send the link through SendGrid's redirect host
        )
    except Exception as exc:  # the class name only, and never out of a background task: password_reset_email.py
        logger.warning("Confirmation e-mail not sent: unexpected %s", type(exc).__name__)
        return Sending.UNKNOWN

    if result.success:
        logger.info("Confirmation e-mail sent, message_id=%s", result.message_id)
        return Sending.SENT
    logger.warning("Confirmation e-mail not sent: %s", result.error)
    if result.may_have_gone_out:
        return Sending.UNKNOWN
    take_back_confirmation_mail(account_id, address)
    return Sending.REFUSED


async def remind_to_confirm(account_id: UUID, address: str) -> None:
    """
    The confirmation e-mail in place of an alert e-mail that was held back: once a week for an
    account, however many are held back. Never raises.

    Counted before it is sent, so that two alerts at once send one. One that did not go out does not
    count: the next alert tries again, ten times a day at most (core/rate_limit.py).
    """
    if not confirmation_reminder_ok(account_id):
        return
    if await send_confirmation_email(account_id, address) in (Sending.TOO_MANY, Sending.REFUSED):
        take_back_confirmation_reminder(account_id)

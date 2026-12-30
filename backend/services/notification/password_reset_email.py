# backend/services/notification/password_reset_email.py
"""
The password-reset e-mail.

FIXED (2026-12-11, BUG-352): POST /api/v1/auth/forgot-password signed a reset token and threw it
away, and said a link had been sent: no e-mail was ever sent, so a forgotten password could not
be reset. The route now schedules send_password_reset_email() as a background task for every
request, whatever the address (BUG-127): `recipient` is None when the address has no active
account or its e-mails for the half hour are used up, and nothing is sent then. The answer is complete
before the task runs, so the provider's latency tells a caller nothing.

The link goes to settings.FRONTEND_URL + /reset-password?token=<token> (never to a host taken from
the request). Outside development that must be an https URL of a deployed frontend; when it is
not, or SendGrid is not configured, reset_mail_available() is False and the route answers 503.

The token is a credential for the account. Nothing here raises or logs it, the link or the
address: a failure logs a fixed text and at most an exception's class name. An exception raised
out of a background task would reach Sentry with its frames' local variables, link included.
"""

import html
import logging
from urllib.parse import quote, urlsplit

from core.config import settings
from core.security import RESET_TOKEN_EXPIRE_MINUTES
from services.notification import sendgrid_client

logger = logging.getLogger(__name__)

RESET_PATH = "/reset-password"
SUBJECT = "Reset your ActualPrice password"
CATEGORY = "password_reset"

# Hosts that are this machine: a link to one of them reaches nobody's browser but the server's.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def frontend_base_url() -> str | None:
    """
    settings.FRONTEND_URL without a trailing "/", when a reset link can point at it; None otherwise.

    Outside development: https only (the token is in the link), and not this machine. In
    development, http and localhost too. Never a URL with credentials, a query or a fragment,
    after which "/reset-password" would not be the path.
    """
    value = settings.FRONTEND_URL
    if not isinstance(value, str):
        return None
    value = value.strip()
    development = settings.ENVIRONMENT == "development"
    try:
        parts = urlsplit(value)
        host = parts.hostname
        _ = parts.port  # raises ValueError for a port that is not a number in range
    except ValueError:
        return None
    if parts.scheme not in (("http", "https") if development else ("https",)):
        return None
    if not host or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        return None
    if not development and (host in _LOCAL_HOSTS or host.endswith(".localhost")):
        return None
    return value.rstrip("/")


def reset_mail_available() -> bool:
    """True when a reset e-mail can be sent: SendGrid configured and a usable FRONTEND_URL."""
    return sendgrid_client.is_configured() and frontend_base_url() is not None


def build_reset_link(token: str) -> str | None:
    """The frontend's reset page with `token` in its query string; None without a usable FRONTEND_URL."""
    base_url = frontend_base_url()
    if base_url is None:
        return None
    return f"{base_url}{RESET_PATH}?token={quote(token, safe='')}"


def _text(link: str) -> str:
    return (
        "Hello,\n\n"
        "We received a request to reset the password of your ActualPrice account. "
        "To choose a new password, open this link:\n\n"
        f"{link}\n\n"
        f"The link works once, for {RESET_TOKEN_EXPIRE_MINUTES} minutes.\n\n"
        "If you did not ask to reset your password, ignore this e-mail: your password stays unchanged.\n\n"
        "ActualPrice\n"
    )


def _html(link: str) -> str:
    href = html.escape(link, quote=True)
    return (
        "<div style=\"font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; "
        'max-width: 560px; color: #1f2937; line-height: 1.5;">'
        "<p>Hello,</p>"
        "<p>We received a request to reset the password of your ActualPrice account. "
        "To choose a new password, open this link:</p>"
        f'<p><a href="{href}" style="display: inline-block; padding: 10px 18px; background: #2563eb; '
        'color: #ffffff; text-decoration: none; border-radius: 6px;">Choose a new password</a></p>'
        f'<p style="font-size: 13px; color: #6b7280; word-break: break-all;">{href}</p>'
        f"<p>The link works once, for {RESET_TOKEN_EXPIRE_MINUTES} minutes.</p>"
        "<p>If you did not ask to reset your password, ignore this e-mail: your password stays unchanged.</p>"
        "<p>ActualPrice</p>"
        "</div>"
    )


async def send_password_reset_email(recipient: str | None, token: str) -> None:
    """
    E-mail `recipient` a link that resets their password with `token`. Never raises.

    Nothing is sent when `recipient` is None: no active account for the address, or its reset
    e-mails for the half hour are used up. A failure is logged as a warning, without the address, the
    token or the link.
    """
    if recipient is None:
        return
    try:
        link = build_reset_link(token)
        if link is None:
            logger.warning("Password reset e-mail not sent: FRONTEND_URL is not a usable URL of the frontend")
            return
        result = await sendgrid_client.send_mail(
            to=recipient,
            subject=SUBJECT,
            text=_text(link),
            html=_html(link),
            categories=[CATEGORY],
            disable_tracking=True,  # click tracking would send the link through SendGrid's redirect host
        )
    except Exception as exc:  # never out of a background task: see the module docstring
        logger.warning("Password reset e-mail not sent: unexpected %s", type(exc).__name__)
        return

    if result.success:
        logger.info("Password reset e-mail sent, message_id=%s", result.message_id)
    else:
        logger.warning("Password reset e-mail not sent: %s", result.error)

# backend/services/notification/email_change_notice.py
"""
The notice to an account's old address after its e-mail address was changed.

ADDED (2026-12-23): PATCH /api/v1/users/me (api/v1/routes/users.py) schedules
send_email_change_notice() as a background task once a new address is stored. The new address is
where password resets go from then on, so the old one is the last place where an owner who did
not make the change can learn of it.

A fixed text: it names neither address (whoever reads the old mailbox need not learn the new
one) and holds no link. Nothing here raises or logs an address: the change is made already and
stays, whatever becomes of the notice. Without SendGrid configured nothing is sent, and no more than
core/rate_limit.py allows: an account can take the address of somebody who has none, and leave it again.
"""

import logging
from uuid import UUID

from core.rate_limit import change_notice_quota_ok
from services.notification import sendgrid_client

logger = logging.getLogger(__name__)

# The address the app gives its users elsewhere (services/ai_support_service.py).
SUPPORT_EMAIL = "support@getactualprice.com"

SUBJECT = "The e-mail address of your ActualPrice account was changed"
CATEGORY = "email_change_notice"

_CHANGED = (
    "The e-mail address of your ActualPrice account was changed. "
    "E-mails that reset its password now go to the new address."
)
_YOU = "If you changed it, confirm the new address with the link we sent there."
_ACT = f"If you did not change it, contact support right away: {SUPPORT_EMAIL}"

_TEXT = f"Hello,\n\n{_CHANGED}\n\n{_YOU}\n\n{_ACT}\n\nActualPrice\n"
_HTML = (
    "<div style=\"font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; "
    'max-width: 560px; color: #1f2937; line-height: 1.5;">'
    f"<p>Hello,</p><p>{_CHANGED}</p><p>{_YOU}</p><p>{_ACT}</p><p>ActualPrice</p>"
    "</div>"
)


async def send_email_change_notice(account_id: UUID, old_address: str) -> None:
    """Tell `old_address` that the account's e-mail address was changed. Never raises."""
    if not change_notice_quota_ok(account_id, old_address):
        logger.warning("E-mail change notice of user %s not sent: too many were sent already", account_id)
        return
    try:
        result = await sendgrid_client.send_mail(
            to=old_address,
            subject=SUBJECT,
            text=_TEXT,
            html=_HTML,
            categories=[CATEGORY],
            disable_tracking=True,
        )
    except Exception as exc:  # never out of a background task; the class name only: a message may quote the address
        logger.warning("E-mail change notice not sent: unexpected %s", type(exc).__name__)
        return

    if result.success:
        logger.info("E-mail change notice sent, message_id=%s", result.message_id)
    else:
        logger.warning("E-mail change notice not sent: %s", result.error)

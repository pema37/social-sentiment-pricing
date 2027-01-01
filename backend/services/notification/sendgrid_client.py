# backend/services/notification/sendgrid_client.py
"""
SendGrid's v3 Mail Send API over httpx: the one way e-mail leaves the application.

FIXED (2026-12-11, BUG-353): EmailService (alert e-mails) and AuditEmailService ("Share via
Email") imported the `sendgrid` package, which neither requirements file lists: in any image
built from them they answered "Failed to initialize SendGrid client" and sent nothing. Both now
send through this module, which POSTs to the HTTP API with httpx (already a dependency), and
since 2026-12-23 so does core/alerting.py. No new dependency.

send_mail() never raises and never logs or returns the API key, an address, the subject or a
body: the error text of a SendResult is one of the fixed texts below, and the log lines carry
an HTTP status or an exception's class name only.

Configuration: settings.SENDGRID_API_KEY and settings.SENDGRID_FROM_EMAIL. The From address
must be a verified sender identity (or on an authenticated domain) of the SendGrid account,
or SendGrid answers 403.
"""

import base64
import logging
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from core.config import settings

logger = logging.getLogger(__name__)

SENDGRID_SEND_URL = "https://api.sendgrid.com/v3/mail/send"
_TIMEOUT = httpx.Timeout(10.0)
# Tests put an httpx.MockTransport here. None: httpx's own transport, the network.
_TRANSPORT: httpx.AsyncBaseTransport | None = None

DEFAULT_FROM_NAME = "ActualPrice"
_MAX_FROM_NAME = 64

# The error texts of a failed SendResult: fixed, nothing from the message or the provider.
NOT_CONFIGURED = "Email is not configured"
INVALID_RECIPIENT = "Invalid recipient address"
TIMED_OUT = "Email provider timed out"
UNREACHABLE = "Email provider unreachable"
NOT_SENT = "Email could not be sent"

# Control characters (CR, LF, TAB, NUL, NEL, ...) and the Unicode line and paragraph
# separators: never part of a header.
_LINE_BREAKS_AND_CONTROLS = ("Cc", "Zl", "Zp")
# Never part of a single plain address: white space, list separators, a display name's brackets.
_NOT_IN_AN_ADDRESS = frozenset(",;<>")


@dataclass(frozen=True)
class MailAttachment:
    """A file attached to a message."""

    filename: str
    content: bytes
    mime_type: str
    disposition: str = "attachment"


@dataclass(frozen=True)
class SendResult:
    """
    What became of one message. `error` is one of the fixed texts of this module. A failure with
    `may_have_gone_out` is one after the request was sent, or perhaps sent: nobody knows.
    """

    success: bool
    message_id: str | None = None
    error: str | None = None
    status_code: int | None = None
    may_have_gone_out: bool = False


def is_configured() -> bool:
    """True when an API key and a From address are set: text that is not blank."""
    values = (settings.SENDGRID_API_KEY, settings.SENDGRID_FROM_EMAIL)
    return all(isinstance(value, str) and value.strip() for value in values)


def _one_line(text: str) -> str:
    """`text` as a single line: line breaks and control characters become spaces, runs of white space one space."""
    return " ".join(
        "".join(" " if unicodedata.category(char) in _LINE_BREAKS_AND_CONTROLS else char for char in text).split()
    )


def _plain_address(address: str) -> str | None:
    """`address` without surrounding white space when it is one plain address; None otherwise."""
    if not isinstance(address, str):
        return None
    address = address.strip()
    local, at, domain = address.partition("@")
    if not (local and at and domain) or "@" in domain:
        return None
    if any(
        char.isspace() or char in _NOT_IN_AN_ADDRESS or unicodedata.category(char) in _LINE_BREAKS_AND_CONTROLS
        for char in address
    ):
        return None
    return address


def _payload(
    *,
    to: str,
    subject: str,
    text: str,
    html: str | None,
    from_name: str,
    reply_to: str | None,
    attachments: Iterable[MailAttachment],
    categories: Iterable[str],
    disable_tracking: bool,
) -> dict[str, Any]:
    content = [{"type": "text/plain", "value": text}]  # SendGrid wants text/plain before text/html
    if html:
        content.append({"type": "text/html", "value": html})
    payload: dict[str, Any] = {
        "personalizations": [{"to": [{"email": to}]}],
        "from": {
            "email": settings.SENDGRID_FROM_EMAIL,
            "name": _one_line(from_name)[:_MAX_FROM_NAME].strip() or DEFAULT_FROM_NAME,
        },
        "subject": _one_line(subject),
        "content": content,
    }
    if reply_to:
        payload["reply_to"] = {"email": reply_to}
    files = [
        {
            "content": base64.b64encode(attachment.content).decode("ascii"),
            "filename": _one_line(attachment.filename),
            "type": attachment.mime_type,
            "disposition": attachment.disposition,
        }
        for attachment in attachments
    ]
    if files:
        payload["attachments"] = files
    labels = [_one_line(category) for category in categories]
    if labels:
        payload["categories"] = labels
    if disable_tracking:
        # No link rewritten through the provider's click-tracking domain, no tracking pixel.
        payload["tracking_settings"] = {
            "click_tracking": {"enable": False, "enable_text": False},
            "open_tracking": {"enable": False},
        }
    return payload


async def send_mail(
    *,
    to: str,
    subject: str,
    text: str,
    html: str | None = None,
    from_name: str = DEFAULT_FROM_NAME,
    reply_to: str | None = None,
    attachments: Iterable[MailAttachment] = (),
    categories: Iterable[str] = (),
    disable_tracking: bool = True,
) -> SendResult:
    """
    Send one message to one address. Never raises.

    `from_name` is the display name of the From header (the address is SENDGRID_FROM_EMAIL);
    it and the subject are put on one line, the name cut to 64 characters. `text` is the
    plain-text body; `html`, when given, the HTML alternative. Click and open tracking are off
    unless `disable_tracking` is False.

    Nothing is sent when SendGrid is not configured or `to` is not one plain address.
    """
    if not is_configured():
        logger.warning("E-mail not sent: SendGrid is not configured")
        return SendResult(success=False, error=NOT_CONFIGURED)

    recipient = _plain_address(to)
    if recipient is None:
        logger.warning("E-mail not sent: the recipient is not one plain address")
        return SendResult(success=False, error=INVALID_RECIPIENT)

    try:
        payload = _payload(
            to=recipient,
            subject=subject,
            text=text,
            html=html,
            from_name=from_name,
            reply_to=reply_to,
            attachments=attachments,
            categories=categories,
            disable_tracking=disable_tracking,
        )
        async with httpx.AsyncClient(timeout=_TIMEOUT, transport=_TRANSPORT, follow_redirects=False) as client:
            response = await client.post(
                SENDGRID_SEND_URL,
                json=payload,
                headers={"Authorization": f"Bearer {settings.SENDGRID_API_KEY}"},
            )
    except httpx.TimeoutException as exc:
        logger.warning("E-mail not sent: SendGrid did not answer in time (%s)", type(exc).__name__)
        no_connection = isinstance(exc, httpx.ConnectTimeout | httpx.PoolTimeout)
        return SendResult(success=False, error=TIMED_OUT, may_have_gone_out=not no_connection)
    except httpx.HTTPError as exc:
        logger.warning("E-mail not sent: SendGrid could not be reached (%s)", type(exc).__name__)
        no_connection = isinstance(exc, httpx.ConnectError)
        return SendResult(success=False, error=UNREACHABLE, may_have_gone_out=not no_connection)
    except Exception as exc:  # never into the caller: an alert or a route waits on this
        # The class name only: the message of an exception may quote the address or the key.
        logger.error("E-mail not sent: unexpected %s", type(exc).__name__)
        return SendResult(success=False, error=NOT_SENT, may_have_gone_out=True)

    if response.is_success:
        return SendResult(
            success=True, message_id=response.headers.get("X-Message-Id"), status_code=response.status_code
        )

    # The status only: SendGrid's answer may quote the address.
    logger.warning("E-mail not sent: SendGrid answered HTTP %s", response.status_code)
    return SendResult(
        success=False,
        error=f"Email provider returned HTTP {response.status_code}",
        status_code=response.status_code,
        may_have_gone_out=response.status_code in (502, 504),  # a gateway's: the message may have got through it
    )

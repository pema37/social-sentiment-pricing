"""
Audit Email Delivery Route

POST /api/v1/audit/retrospective/email — Generate audit PDF and send via email

FIXED (2026-12-11, BUG-366): admin-only (core/deps.py require_admin, role "ADMIN"). The mail is
ActualPrice's sales pitch to a prospect ("Book a 15-min Demo"), and any signed-in user could
have it sent, with a note of their own, to any address. The frontend shows the Email button to
admins only; everyone keeps Export PDF. A failure answers a fixed 502 text (it passed on the mail
client's error text), and the log lines no longer carry the recipient's address. The From
header's display name is always "ActualPrice" (services/notification/audit_email_service.py);
the sender's name signs the message off.
"""

import unicodedata

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from core.deps import require_admin
from core.logging import get_logger
from core.rate_limit import EXPORT_RATE_LIMIT, limiter
from db.session import get_session
from models.user import User
from schemas.retrospective_audit import AuditRequest
from services.audit_pdf_generator import generate_audit_pdf
from services.notification.audit_email_service import AuditEmailService
from services.price_text import amount_text
from services.retrospective_audit_service import RetrospectiveAuditService

logger = get_logger(__name__)

router = APIRouter(prefix="/audit", tags=["Retrospective Audit"])

# Control characters (CR, LF, TAB, NUL, NEL, ...) and the Unicode line and paragraph
# separators: what must never travel on into an e-mail header.
_LINE_BREAKS_AND_CONTROLS = ("Cc", "Zl", "Zp")


def _breaks_a_line(char: str) -> bool:
    return unicodedata.category(char) in _LINE_BREAKS_AND_CONTROLS


def _on_one_line(text: str) -> str:
    """`text` as a single line without control characters, runs of white space collapsed."""
    return " ".join("".join(" " if _breaks_a_line(char) else char for char in text).split())


class AuditEmailRequest(BaseModel):
    """Request to email an audit PDF."""

    to_email: EmailStr
    lookback_days: int = Field(default=90, ge=7, le=365)
    store_name: str | None = Field(default=None, max_length=255)
    personal_note: str | None = Field(
        default=None, max_length=1000, description="Optional personal message included in the email body"
    )

    @field_validator("to_email", mode="before")
    @classmethod
    def _recipient_is_one_line(cls, value: object) -> object:
        # EmailStr strips white space from both ends before it checks the address, and a
        # line break counts as white space: "prospect@example.com\r\n" would be accepted.
        # The recipient is one plain address, so a line break or control character anywhere
        # in it is refused here, before EmailStr sees it. Plain spaces around it still pass.
        if isinstance(value, str) and any(_breaks_a_line(char) for char in value):
            raise ValueError("must be one address without line breaks or control characters")
        return value

    @field_validator("store_name")
    @classmethod
    def _store_name_is_one_line(cls, value: str | None) -> str | None:
        # A name, not a text. The mail service documents it "for subject line": no line
        # break in it may get that far.
        if value is not None and any(_breaks_a_line(char) for char in value):
            raise ValueError("must be a single line without control characters")
        return value


class AuditEmailResponse(BaseModel):
    success: bool
    message: str
    message_id: str | None = None


# What a caller is told when the mail did not go out: never the mail client's own text.
EMAIL_NOT_SENT = "The e-mail could not be sent. Please try again later."


# Every call renders a PDF and sends one e-mail to an address of the caller's choosing:
# the export tier, not the write tier. (slowapi finds the request by the name `request`,
# so the body is `payload`.) Admins only: see the module docstring.
@router.post("/retrospective/email", response_model=AuditEmailResponse)
@limiter.limit(EXPORT_RATE_LIMIT)
async def email_audit_pdf(
    request: Request,
    payload: AuditEmailRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(require_admin),
):
    """
    Generate a retrospective audit and email the PDF to a prospect. Admins only.

    This is the "Share via Email" button on the audit dashboard.
    Generates a fresh audit, builds the branded PDF, and sends it
    via SendGrid with the big red headline number in the email body.
    """
    # Generate the audit
    audit_request = AuditRequest(lookback_days=payload.lookback_days)
    service = RetrospectiveAuditService(session, str(current_user.id))
    audit = await service.generate_audit(audit_request)

    if audit.summary.total_products_analyzed == 0:
        raise HTTPException(status_code=422, detail="No products with competitor data to audit.")

    await session.commit()  # the connection goes back to the pool while the mail is made and sent (BUG-726)

    # Build PDF (CPU-bound: on a worker thread, not on the event loop)
    pdf_bytes = await run_in_threadpool(generate_audit_pdf, audit)

    # Format headline number
    headline = amount_text(audit.summary.total_estimated_impact, audit.summary.currency, decimals=0)

    # Send email. The sender's name signs the message off (the From header's display name is
    # always "ActualPrice"), and it is whatever the user typed into their profile: one line, no
    # control characters.
    email_service = AuditEmailService()
    sender_name = _on_one_line(getattr(current_user, "full_name", None) or "") or "ActualPrice"

    result = await email_service.send_audit_pdf(
        to_email=payload.to_email,
        pdf_bytes=pdf_bytes,
        assumed_daily_units=audit.summary.assumed_daily_units,
        store_name=payload.store_name,
        headline_impact=headline,
        lookback_days=payload.lookback_days,
        sender_name=sender_name,
        personal_note=payload.personal_note,
    )

    # The logs name who sent it, never to whom. result.error is one of the mail client's fixed
    # texts (services/notification/sendgrid_client.py), never the provider's answer.
    if result.success:
        logger.info(f"Audit email sent by user {current_user.id}, message_id={result.message_id}")
        return AuditEmailResponse(
            success=True,
            message=f"Audit sent to {payload.to_email}",
            message_id=result.message_id,
        )
    else:
        logger.error(f"Audit email not sent for user {current_user.id}: {result.error}")
        raise HTTPException(status_code=502, detail=EMAIL_NOT_SENT)

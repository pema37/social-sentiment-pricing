"""
Audit Email Delivery Service

Sends retrospective audit PDFs to prospects or team members via SendGrid
(services/notification/sendgrid_client.py: settings.SENDGRID_API_KEY and SENDGRID_FROM_EMAIL).

Usage:
    service = AuditEmailService()
    result = await service.send_audit_pdf(
        to_email="prospect@store.com",
        pdf_bytes=pdf_bytes,
        store_name="Cool Store",
        headline_impact="$12,400",
    )

FIXED (2026-12-11, BUG-353): it imported the `sendgrid` package, which neither requirements
file lists, so it never sent anything ("Failed to initialize SendGrid client"). It now sends
through SendGrid's v3 HTTP API with httpx (sendgrid_client). A failure's error text is one of
the client's fixed texts: it was the exception's own text.
FIXED (2026-12-11, BUG-366): the display name of the From header was `sender_name`, free text
from the sender's profile, in a mail sent under our brand to an address of the sender's
choosing. It is always "ActualPrice" now; `sender_name` signs the message off (escaped in the
HTML). The logs no longer carry the recipient's address.
"""

import html
import logging
from dataclasses import dataclass

from services.notification import sendgrid_client

logger = logging.getLogger(__name__)

# The display name of the From header (the address is settings.SENDGRID_FROM_EMAIL), whoever sends.
FROM_NAME = "ActualPrice"


@dataclass
class AuditEmailResult:
    """Result of an audit email send attempt."""

    success: bool
    message_id: str | None = None
    error: str | None = None


class AuditEmailService:
    """Sends audit PDF reports via SendGrid."""

    @property
    def is_configured(self) -> bool:
        return sendgrid_client.is_configured()

    async def send_audit_pdf(
        self,
        to_email: str,
        pdf_bytes: bytes,
        assumed_daily_units: int,
        store_name: str | None = None,
        headline_impact: str = "$0",
        lookback_days: int = 90,
        sender_name: str | None = None,
        personal_note: str | None = None,
    ) -> AuditEmailResult:
        """
        Send a pricing audit PDF via email.

        Args:
            to_email: Recipient email
            pdf_bytes: Raw PDF file bytes
            store_name: Prospect's store name (for subject line)
            assumed_daily_units: Sales a day of each product that the big number assumes
            headline_impact: The big number, e.g. "$12,400"
            lookback_days: Audit period
            sender_name: Your name for the sign-off (the From header's display name is always FROM_NAME)
            personal_note: Optional personal message above the CTA

        Never raises: on failure the result carries one of sendgrid_client's fixed texts.
        """
        if not self.is_configured:
            logger.warning("SendGrid not configured — skipping audit email")
            return AuditEmailResult(success=False, error=sendgrid_client.NOT_CONFIGURED)

        try:
            store_label = store_name or "your store"
            subject = f"Your Free Pricing Audit: an estimated {headline_impact} left on the table"

            html_content = self._build_html(
                store_name=store_label,
                headline_impact=headline_impact,
                assumed_daily_units=assumed_daily_units,
                lookback_days=lookback_days,
                sender_name=sender_name,
                personal_note=personal_note,
            )

            plain_content = self._build_plain(
                store_name=store_label,
                headline_impact=headline_impact,
                assumed_daily_units=assumed_daily_units,
                lookback_days=lookback_days,
                sender_name=sender_name,
                personal_note=personal_note,
            )

            # Attach the PDF
            attachment = sendgrid_client.MailAttachment(
                filename=f"pricing-audit-{lookback_days}d.pdf",
                content=pdf_bytes,
                mime_type="application/pdf",
            )
        except Exception as e:
            # The class name only: the message may quote what the sender typed.
            logger.error("Audit email not built: %s", type(e).__name__)
            return AuditEmailResult(success=False, error=sendgrid_client.NOT_SENT)

        result = await sendgrid_client.send_mail(
            to=to_email,
            subject=subject,
            text=plain_content,
            html=html_content,
            from_name=FROM_NAME,
            attachments=(attachment,),
            categories=("audit",),
        )
        if not result.success:
            # sendgrid_client has logged why (a status or an exception's class name).
            return AuditEmailResult(success=False, error=result.error)

        message_id = result.message_id or "unknown"
        logger.info("Audit email sent, message_id=%s", message_id)
        return AuditEmailResult(success=True, message_id=message_id)

    def _build_html(
        self,
        store_name: str,
        headline_impact: str,
        assumed_daily_units: int,
        lookback_days: int,
        sender_name: str | None,
        personal_note: str | None,
    ) -> str:
        # The store name, the note and the sender's name are typed by a signed-in user
        # and end up in markup that is mailed to a third party under our brand. All of
        # it is escaped, so that none of it can add markup (a tag, an image, styling).
        # A URL typed as plain text still arrives as text, and most mail clients make
        # it clickable: escaping does not stop that.
        store_name = html.escape(store_name)
        headline_impact = html.escape(headline_impact)

        note_section = ""
        if personal_note:
            note_section = f"""
            <p style="color: #374151; line-height: 1.6; margin: 16px 0; padding: 12px 16px;
                      background: #f9fafb; border-left: 3px solid #1e40af; border-radius: 4px;">
                {html.escape(personal_note)}
            </p>
            """

        sign_off = html.escape(sender_name or "The ActualPrice Team")

        return f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
             background-color: #f3f4f6; margin: 0; padding: 20px;">
    <div style="max-width: 600px; margin: 0 auto; background: white; border-radius: 8px;
                box-shadow: 0 1px 3px rgba(0,0,0,0.1); overflow: hidden;">

        <!-- Brand Header -->
        <div style="background: linear-gradient(135deg, #1e40af, #1e3a8a); padding: 24px;">
            <h1 style="color: white; margin: 0; font-size: 20px; font-weight: 700;">
                ActualPrice — Pricing Intelligence
            </h1>
        </div>

        <!-- Body -->
        <div style="padding: 24px;">
            <p style="color: #374151; line-height: 1.6; font-size: 16px;">
                Hi there,
            </p>

            <p style="color: #374151; line-height: 1.6;">
                I ran a free pricing analysis on <strong>{store_name}</strong> covering the
                last {lookback_days} days. Here's what I found:
            </p>

            <!-- Headline Number -->
            <div style="background: linear-gradient(135deg, #fef2f2, #fff7ed); border: 1px solid #fecaca;
                        border-radius: 12px; padding: 24px; text-align: center; margin: 20px 0;">
                <p style="color: #dc2626; font-size: 14px; text-transform: uppercase;
                          letter-spacing: 1px; margin: 0 0 8px 0; font-weight: 600;">
                    Estimated Money Left on the Table
                </p>
                <p style="color: #b91c1c; font-size: 42px; font-weight: 900; margin: 0;">
                    {headline_impact}
                </p>
                <p style="color: #6b7280; font-size: 14px; margin: 8px 0 0 0;">
                    Over the last {lookback_days} days, assuming {assumed_daily_units} sales a day of each product
                </p>
            </div>

            <p style="color: #374151; line-height: 1.6;">
                The full breakdown is attached as a PDF — it shows every product,
                how many days each was over or underpriced, and the estimated
                revenue impact.
            </p>

            {note_section}

            <!-- CTA -->
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://cal.com/actualprice/demo"
                   style="display: inline-block; padding: 14px 32px; background: #1e40af;
                          color: white; text-decoration: none; border-radius: 8px;
                          font-weight: 600; font-size: 16px;">
                    Book a 15-min Demo
                </a>
                <p style="color: #9ca3af; font-size: 12px; margin-top: 8px;">
                    See how ActualPrice can automate this for you 24/7
                </p>
            </div>

            <p style="color: #374151; line-height: 1.6;">
                Best,<br>
                <strong>{sign_off}</strong>
            </p>
        </div>

        <!-- Footer -->
        <div style="background: #f9fafb; padding: 16px 24px; border-top: 1px solid #e5e7eb;">
            <p style="color: #9ca3af; font-size: 11px; margin: 0; text-align: center;">
                ActualPrice — AI-powered pricing intelligence for e-commerce merchants
            </p>
        </div>
    </div>
</body>
</html>
        """

    def _build_plain(
        self,
        store_name: str,
        headline_impact: str,
        assumed_daily_units: int,
        lookback_days: int,
        sender_name: str | None,
        personal_note: str | None,
    ) -> str:
        lines = [
            "Hi there,",
            "",
            f"I ran a free pricing analysis on {store_name} covering the last {lookback_days} days.",
            "",
            f"Estimated money left on the table: {headline_impact}",
            f"(assuming {assumed_daily_units} sales a day of each product)",
            "",
            "The full breakdown is attached as a PDF — it shows every product,",
            "how many days each was over or underpriced, and the estimated revenue impact.",
            "",
        ]

        if personal_note:
            lines.extend([personal_note, ""])

        lines.extend(
            [
                "Want to see how ActualPrice can automate this for you?",
                "Book a demo: https://cal.com/actualprice/demo",
                "",
                "Best,",
                sender_name or "The ActualPrice Team",
                "",
                "---",
                "ActualPrice — AI-powered pricing intelligence for e-commerce merchants",
            ]
        )

        return "\n".join(lines)

# backend/services/notification/email_service.py
"""
Email notification service using SendGrid.

SendGrid Free Tier: 100 emails/day (shared by every sender of the account).

FIXED (2026-12-11, BUG-353): it imported the `sendgrid` package, which neither requirements
file lists: every alert e-mail ended as "Failed to initialize SendGrid client". It now sends
through SendGrid's v3 HTTP API with httpx (services/notification/sendgrid_client.py), and its
logs no longer carry the recipient's address. A failure's error text is one of the client's
fixed texts, never an exception's. The footer names the product, ActualPrice.
"""

import html as html_mod
import logging
from dataclasses import dataclass
from typing import Any

from services.notification import sendgrid_client

logger = logging.getLogger(__name__)

# The display name of the From header (the address is settings.SENDGRID_FROM_EMAIL).
FROM_NAME = "ActualPrice Alerts"


@dataclass
class EmailResult:
    """Result of an email send attempt."""

    success: bool
    message_id: str | None = None
    error: str | None = None


class EmailService:
    """
    SendGrid email service for alert notifications.

    Usage:
        service = EmailService()
        result = await service.send_alert_email(
            to_email="user@example.com",
            subject="Price Alert",
            alert_title="Sentiment Drop Detected",
            alert_message="Product X sentiment dropped 25%...",
            alert_data={"product": "X", "change": -0.25}
        )
    """

    @property
    def is_configured(self) -> bool:
        """Check if SendGrid is properly configured (an API key and a From address)."""
        return sendgrid_client.is_configured()

    async def send_alert_email(
        self,
        to_email: str,
        subject: str,
        alert_title: str,
        alert_message: str,
        alert_data: dict[str, Any] | None = None,
        severity: str = "medium",
    ) -> EmailResult:
        """
        Send an alert notification email.

        Args:
            to_email: Recipient email address
            subject: Email subject line
            alert_title: Alert title/headline
            alert_message: Main alert message
            alert_data: Optional structured data to include
            severity: Alert severity (low, medium, high, critical)

        Returns:
            EmailResult with success status and, on failure, a fixed error text. Never raises.
        """
        if not self.is_configured:
            logger.warning("SendGrid not configured - skipping email notification")
            return EmailResult(success=False, error=sendgrid_client.NOT_CONFIGURED)

        try:
            # Build HTML content
            html_content = self._build_alert_html(
                alert_title=alert_title,
                alert_message=alert_message,
                alert_data=alert_data,
                severity=severity,
            )

            # Build plain text fallback
            plain_content = self._build_alert_plain(
                alert_title=alert_title,
                alert_message=alert_message,
                alert_data=alert_data,
            )
        except Exception as e:
            # The class name only: the message may quote the alert's text.
            logger.error("Alert email not built: %s", type(e).__name__)
            return EmailResult(success=False, error=sendgrid_client.NOT_SENT)

        result = await sendgrid_client.send_mail(
            to=to_email,
            subject=subject,
            text=plain_content,
            html=html_content,
            from_name=FROM_NAME,
            categories=("alert",),
        )
        if not result.success:
            # sendgrid_client has logged why (a status or an exception's class name).
            return EmailResult(success=False, error=result.error)

        message_id = result.message_id or "unknown"
        logger.info("Alert email sent, message_id=%s", message_id)
        return EmailResult(success=True, message_id=message_id)

    def _build_alert_html(
        self,
        alert_title: str,
        alert_message: str,
        alert_data: dict[str, Any] | None,
        severity: str,
    ) -> str:
        """Build HTML email content for alert."""
        severity_colors = {
            "low": "#6B7280",  # Gray
            "medium": "#F59E0B",  # Amber
            "high": "#EF4444",  # Red
            "critical": "#DC2626",  # Dark Red
        }
        color = severity_colors.get(severity.lower(), "#6B7280")

        # HTML-escape all user-controlled values to prevent XSS/injection
        safe_title = html_mod.escape(alert_title)
        safe_message = html_mod.escape(alert_message)
        safe_severity = html_mod.escape(severity)

        data_section = ""
        if alert_data:
            data_items = "".join(
                f"<tr><td style='padding: 4px 8px; border-bottom: 1px solid #eee;'><strong>{html_mod.escape(str(k))}:</strong></td>"
                f"<td style='padding: 4px 8px; border-bottom: 1px solid #eee;'>{html_mod.escape(str(v))}</td></tr>"
                for k, v in alert_data.items()
            )
            data_section = f"""
            <table style='width: 100%; margin-top: 16px; font-size: 14px;'>
                {data_items}
            </table>
            """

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

        <!-- Header -->
        <div style="background-color: {color}; padding: 16px 24px;">
            <h1 style="color: white; margin: 0; font-size: 18px; font-weight: 600;">
                ⚠️ {safe_title}
            </h1>
            <span style="color: rgba(255,255,255,0.8); font-size: 12px; text-transform: uppercase;">
                {safe_severity.upper()} PRIORITY
            </span>
        </div>

        <!-- Body -->
        <div style="padding: 24px;">
            <p style="color: #374151; line-height: 1.6; margin: 0 0 16px 0; white-space: pre-wrap;">
                {safe_message}
            </p>

            {data_section}
        </div>

        <!-- Footer -->
        <div style="background-color: #f9fafb; padding: 16px 24px; border-top: 1px solid #e5e7eb;">
            <p style="color: #6b7280; font-size: 12px; margin: 0;">
                This alert was generated by ActualPrice.
            </p>
        </div>
    </div>
</body>
</html>
        """

    def _build_alert_plain(
        self,
        alert_title: str,
        alert_message: str,
        alert_data: dict[str, Any] | None,
    ) -> str:
        """Build plain text email content for alert."""
        lines = [
            f"=== {alert_title} ===",
            "",
            alert_message,
            "",
        ]

        if alert_data:
            lines.append("Details:")
            for k, v in alert_data.items():
                lines.append(f"  - {k}: {v}")
            lines.append("")

        lines.extend(
            [
                "---",
                "This alert was generated by ActualPrice.",
            ]
        )

        return "\n".join(lines)

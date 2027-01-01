# backend/services/notification/slack_service.py
"""
Slack notification service using webhooks.

Simple webhook integration - user provides their webhook URL.
No Slack app installation required.

SECURITY (2026-12-01): only Slack's own webhook hosts are posted to, through core.safe_fetch.
Before: any URL a user stored was checked once (a blocking lookup on the event loop), the
client resolved the name again when it connected, and the whole answer of any non-200
status went into the error and the log. Now the URL must be https on SLACK_WEBHOOK_HOSTS
(Slack's incoming webhooks, workflow webhooks and GovSlack), the request goes through
safe_fetch.PinnedTransport (the name looked up once, public addresses only, the
connection made to the address checked), is never redirected and has one deadline; of a
non-200 answer at most MAX_SLACK_ERROR_BYTES are read, and only an error code Slack
documents (SLACK_ERROR_CODES) is reported with the status. SlackResult.error is one of
the fixed messages below.

(Not fetch(): it never reads the body of a non-2xx answer, and Slack names the problem
there. With the hosts limited to Slack's own, reading that much of it is safe.)
"""

import asyncio
import html
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from core import safe_fetch
from core.config import settings
from services.notification.alert_rules import clip

logger = logging.getLogger(__name__)

SLACK_WEBHOOK_HOSTS = frozenset({"hooks.slack.com", "hooks.slack-gov.com"})
MAX_SLACK_HEADER_CHARS = 150  # Block Kit, header block; Slack refuses a longer one (invalid_blocks)
MAX_SLACK_SECTION_CHARS = 3000  # Block Kit, the text of a section
MAX_SLACK_FIELD_CHARS = 1900  # a field takes 2000, with its name
MAX_SLACK_URL_LENGTH = 2048  # Slack's webhook URLs are under 100 characters
MAX_SLACK_ERROR_BYTES = 64  # longer than any code below
# The errors Slack's incoming webhooks answer with, in the body of a 400/403/404/410/500.
SLACK_ERROR_CODES = frozenset(
    {
        "action_prohibited",
        "channel_is_archived",
        "channel_not_found",
        "invalid_blocks",
        "invalid_blocks_format",
        "invalid_payload",
        "invalid_token",
        "missing_text_or_fallback_or_attachments",
        "no_service",
        "no_service_id",
        "no_team",
        "no_text",
        "posting_to_general_channel_denied",
        "rollup_error",
        "team_disabled",
        "too_many_attachments",
        "user_not_found",
    }
)
# Lookups of Slack's hosts on threads of their own (the shared pool serves the other fetches).
_SLACK_LOOKUPS = safe_fetch.LookupPool(2, "slack-dns")

# What SlackResult.error says. Nothing from the URL, the remote (beyond a code above) or an exception.
NO_URL = "No Slack webhook URL configured"
NOT_A_SLACK_URL = "Invalid webhook URL: not a Slack webhook URL (https://hooks.slack.com/...)"
HOST_UNRESOLVED = "Invalid webhook URL: the host name could not be resolved"
ADDRESS_REFUSED = "Invalid webhook URL: the host is not a public internet address"
TIMED_OUT = "Slack webhook request timed out"
RESPONSE_REFUSED = "Slack send failed: the answer was refused"
NETWORK_ERROR = "Slack send failed: network error"
UNEXPECTED = "Slack send failed: unexpected network error"


class _NotASlackWebhookUrlError(Exception):
    """The URL is not https on one of SLACK_WEBHOOK_HOSTS (nothing was looked up or sent)."""


def _slack_webhook_url(url: object) -> str:
    """
    `url` if it is a Slack webhook URL: ASCII, https, host in SLACK_WEBHOOK_HOSTS (any
    case), default port, no credentials. Checked as httpx reads it, before httpx is
    handed it for a request (PinnedTransport then checks the host again, and every
    address it resolves to).
    """
    if not isinstance(url, str) or len(url) > MAX_SLACK_URL_LENGTH or not url.isascii():
        raise _NotASlackWebhookUrlError
    try:
        parsed = httpx.URL(url.strip())
        host = parsed.raw_host.decode("ascii")
    except (httpx.InvalidURL, ValueError, UnicodeError):
        raise _NotASlackWebhookUrlError from None
    host = host[:-1] if host.endswith(".") else host
    if parsed.scheme != "https" or host not in SLACK_WEBHOOK_HOSTS or parsed.userinfo or parsed.port is not None:
        raise _NotASlackWebhookUrlError
    return str(parsed)


def is_slack_webhook_url(url: object) -> bool:
    """Whether alerts can be sent to `url`: what it refuses is refused when it is saved (schemas/alert.py)."""
    try:
        _slack_webhook_url(url)
    except _NotASlackWebhookUrlError:
        return False
    return True


async def _slack_error_code(response: httpx.Response) -> str | None:
    """
    The error code a non-200 answer from Slack names, if it is one of SLACK_ERROR_CODES:
    at most MAX_SLACK_ERROR_BYTES + 1 bytes are read, and none of a compressed answer
    (identity was asked for; a compressed piece would be inflated whole).
    """
    if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
        return None
    head = bytearray()
    async for chunk in response.aiter_bytes():
        head += chunk[: MAX_SLACK_ERROR_BYTES + 1 - len(head)]
        if len(head) > MAX_SLACK_ERROR_BYTES:
            return None
    code = bytes(head).strip().decode("ascii", "replace")
    return code if code in SLACK_ERROR_CODES else None


@dataclass
class SlackResult:
    """Result of a Slack webhook send attempt."""

    success: bool
    error: str | None = None


class SlackService:
    """
    Slack webhook service for alert notifications.

    Usage:
        service = SlackService()
        result = await service.send_alert(
            webhook_url="https://hooks.slack.com/services/T.../B.../xxx",
            alert_title="Sentiment Drop Detected",
            alert_message="Product X sentiment dropped 25%...",
            severity="high"
        )
    """

    def __init__(self):
        self.default_webhook_url = settings.SLACK_WEBHOOK_URL
        self.timeout = 10.0  # seconds

    async def send_alert(
        self,
        alert_title: str,
        alert_message: str,
        severity: str = "medium",
        webhook_url: str | None = None,
        alert_data: dict[str, Any] | None = None,
    ) -> SlackResult:
        """
        Send an alert to Slack via webhook.

        Args:
            alert_title: Alert title/headline
            alert_message: Main alert message
            severity: Alert severity (low, medium, high, critical)
            webhook_url: Slack webhook URL (uses default if not provided)
            alert_data: Optional extra data to include

        Returns:
            SlackResult with success status and any error message (a fixed message of
            this module, with Slack's error code when Slack names a documented one)
        """
        url = webhook_url or self.default_webhook_url

        if not url:
            logger.warning("No Slack webhook URL configured - skipping notification")
            return SlackResult(success=False, error=NO_URL)

        # Build Slack message payload
        payload = self._build_payload(
            alert_title=alert_title,
            alert_message=alert_message,
            severity=severity,
            alert_data=alert_data,
        )

        try:
            status_code, slack_error = await self._post(url, payload)
        except _NotASlackWebhookUrlError:
            logger.warning("Slack webhook URL refused: not https on a Slack webhook host")
            return SlackResult(success=False, error=NOT_A_SLACK_URL)
        except safe_fetch.UnsafeUrlError as e:
            logger.warning("Slack webhook URL refused (%s)", e.category)
            unresolved = isinstance(e, safe_fetch.UnresolvableHostError)
            return SlackResult(success=False, error=HOST_UNRESOLVED if unresolved else ADDRESS_REFUSED)
        except (TimeoutError, httpx.TimeoutException):
            logger.error(TIMED_OUT)
            return SlackResult(success=False, error=TIMED_OUT)
        except safe_fetch.ResponseRefusedError as e:
            logger.error("Slack send failed: answer refused (%s)", e)
            return SlackResult(success=False, error=RESPONSE_REFUSED)
        except httpx.InvalidURL:
            # httpx reads the Location of a redirect it does not follow too, and raises this
            # (no httpx.HTTPError) when it cannot build the URL it names. PinnedTransport
            # refuses the Locations known to do that first ("http:127.0.0.1/", answered
            # above as a refused answer); any other is a refused answer all the same.
            logger.error("Slack send failed: answer refused (a Location httpx cannot read)")
            return SlackResult(success=False, error=RESPONSE_REFUSED)
        except (httpx.HTTPError, OSError) as e:
            logger.error("Slack send failed (%s)", type(e).__name__)
            return SlackResult(success=False, error=NETWORK_ERROR)
        except Exception:
            logger.exception("Slack send error")
            return SlackResult(success=False, error=UNEXPECTED)

        if status_code == 200:
            logger.info("Slack notification sent: %r", alert_title)
            return SlackResult(success=True)
        error_msg = f"Slack returned status {status_code}" + (f": {slack_error}" if slack_error else "")
        logger.error("Slack send failed: %s", error_msg)
        return SlackResult(success=False, error=error_msg)

    async def _post(self, url: str, payload: dict[str, Any]) -> tuple[int, str | None]:
        """POST `payload` as JSON to the Slack webhook `url`: (status, Slack's error code or None)."""
        target = _slack_webhook_url(url)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": safe_fetch.DEFAULT_USER_AGENT,
            "Accept-Encoding": "identity",
        }
        transport = safe_fetch.PinnedTransport(allowed_hosts=SLACK_WEBHOOK_HOSTS, lookups=_SLACK_LOOKUPS)
        async with (
            asyncio.timeout(self.timeout),
            httpx.AsyncClient(
                transport=transport,
                cookies=safe_fetch.IgnoredCookies(),
                follow_redirects=False,
                timeout=self.timeout,
                trust_env=False,
            ) as client,
            client.stream("POST", target, content=body, headers=headers) as response,
        ):
            if response.status_code == 200:
                return 200, None
            return response.status_code, await _slack_error_code(response)

    @staticmethod
    def _as_text(text: str, limit: int) -> str:
        """
        `text` for a field that Slack reads as mrkdwn, where <!channel> calls everybody and
        <https://...|...> is a link: a product can have any name. At most `limit` characters.
        """
        escaped = html.escape(text, quote=False)  # &, < and >, as Slack asks for
        return escaped if len(escaped) <= limit else html.escape(clip(text, limit // 5), quote=False)

    @staticmethod
    def _names_as_they_are(text: str) -> dict[str, Any]:
        """
        A mrkdwn text object in which Slack makes nothing of plain text: without "verbatim" an address
        in a product's name becomes a link, and #general or @here may too. Our own *bold* stays.
        """
        return {"type": "mrkdwn", "text": text, "verbatim": True}

    def _build_payload(
        self,
        alert_title: str,
        alert_message: str,
        severity: str,
        alert_data: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Build Slack Block Kit payload."""

        severity_emoji = {
            "low": "ℹ️",
            "medium": "⚠️",
            "high": "🔴",
            "critical": "🚨",
        }
        emoji = severity_emoji.get(severity.lower(), "⚠️")

        headline = f"{emoji} {alert_title}"
        header = clip(headline, MAX_SLACK_HEADER_CHARS)
        # The full title comes with the message when the header had to be cut.
        message = alert_message if header == headline else f"{alert_title}\n{alert_message}"

        blocks = [
            {"type": "header", "text": {"type": "plain_text", "text": header, "emoji": True}},
            {"type": "section", "text": self._names_as_they_are(self._as_text(message, MAX_SLACK_SECTION_CHARS))},
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": f"*Severity:* {severity.upper()} | *Source:* ActualPrice"}],
            },
        ]

        # Add data fields if provided
        if alert_data:
            fields = [
                self._names_as_they_are(f"*{k}:*\n{self._as_text(str(v), MAX_SLACK_FIELD_CHARS)}")
                for k, v in list(alert_data.items())[:10]  # Slack limit
            ]
            blocks.insert(2, {"type": "section", "fields": fields})

        # Add divider at the end
        blocks.append({"type": "divider"})

        return {
            "blocks": blocks,
            "text": self._as_text(f"{headline}: {alert_message}", MAX_SLACK_SECTION_CHARS),  # Fallback text
        }

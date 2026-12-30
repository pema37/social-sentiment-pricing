# backend/services/notification/webhook_service.py
"""
Generic webhook notification service.

Sends alerts to user-defined webhook URLs with HMAC signature support.

SECURITY (2026-12-01): the POST goes through core.safe_fetch, the guarded fetch for URLs
a user chooses. Before: the URL was checked once (a blocking lookup on the event loop) and
the client resolved the name again when it connected, the whole answer was read, and its
first 200 characters, or the connection error's text, went into the result. Now the name
is looked up once and the request sent to the very address that was checked (public
addresses only, a name that does not resolve is refused), never redirected, within one
deadline per attempt, with at most MAX_RESPONSE_BYTES of a 2xx answer read (and
discarded); WebhookResult.error is one of the fixed messages below.
"""

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from core import safe_fetch
from core.sentry import address_origin

logger = logging.getLogger(__name__)

# A receiver's answer is not used: a 2xx body is read up to this and dropped. More is
# refused, and the alert counted as not sent (it is not sent again: it may have arrived).
MAX_RESPONSE_BYTES = 1024 * 1024
# Lookups of webhook hosts, which users choose, on threads of their own.
_WEBHOOK_LOOKUPS = safe_fetch.LookupPool(2, "webhook-dns")

# What WebhookResult.error says. Nothing from the URL, the remote or an exception.
NO_URL = "No webhook URL provided"
URL_REFUSED = "Invalid webhook URL: not a public http(s) address"
SECRET_REFUSED = "Invalid webhook secret: it must be text"
HOST_UNRESOLVED = "Invalid webhook URL: the host name could not be resolved"
TIMED_OUT = "Request timed out"
CONNECTION_FAILED = "Connection failed"
RESPONSE_REFUSED = "Webhook response refused (too large, compressed or malformed)"
UNEXPECTED = "Webhook send failed: unexpected error"


def _usable_secret(secret: object) -> bool:
    """Whether `secret` can key the HMAC: a str that encodes as UTF-8 (no lone surrogate)."""
    if not isinstance(secret, str):
        return False
    try:
        secret.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@dataclass
class WebhookResult:
    """Result of a webhook send attempt."""

    success: bool
    status_code: int | None = None
    error: str | None = None


class WebhookService:
    """
    Generic webhook service for alert notifications.

    Sends JSON payloads to user-defined URLs with optional HMAC signing.

    Usage:
        service = WebhookService()
        result = await service.send_alert(
            webhook_url="https://myserver.com/alerts",
            webhook_secret="my-secret-key",  # optional
            alert_title="Sentiment Drop Detected",
            alert_message="Product X sentiment dropped 25%...",
            severity="high",
            alert_data={"product_id": "123", "score": -0.45}
        )
    """

    def __init__(self):
        self.timeout = 10.0  # seconds
        self.max_retries = 2

    async def send_alert(
        self,
        webhook_url: str,
        alert_title: str,
        alert_message: str,
        severity: str = "medium",
        alert_type: str | None = None,
        alert_id: str | None = None,
        webhook_secret: str | None = None,
        alert_data: dict[str, Any] | None = None,
    ) -> WebhookResult:
        """
        Send an alert to a webhook URL.

        Args:
            webhook_url: Target URL to POST to
            alert_title: Alert title/headline
            alert_message: Main alert message
            severity: Alert severity (low, medium, high, critical)
            alert_type: Type of alert (sentiment_drop, price_recommendation, etc.)
            alert_id: Unique alert ID for deduplication
            webhook_secret: Optional secret for HMAC-SHA256 signature
            alert_data: Optional extra data to include

        Returns:
            WebhookResult with success status, status code, and any error (a fixed
            message of this module: never the remote's answer or an exception's text)

        Retried (max_retries more attempts, pauses of 1 s, 2 s, ...): a non-2xx status, a
        timeout, a failed connection, an unexpected error. Not retried: a URL safe_fetch
        refuses, and an answer it refuses to read (the alert may have been delivered).
        Nothing is sent for a URL or a secret that is not text (both come from the
        channel's free-form settings).
        """
        if not webhook_url:
            return WebhookResult(success=False, error=NO_URL)
        if not isinstance(webhook_url, str):  # channel_settings is a free-form dict
            return WebhookResult(success=False, error=URL_REFUSED)
        if webhook_secret is not None and not _usable_secret(webhook_secret):  # the same dict
            logger.warning("Webhook secret refused: not text")
            return WebhookResult(success=False, error=SECRET_REFUSED)

        # Build payload
        payload = self._build_payload(
            alert_id=alert_id,
            alert_title=alert_title,
            alert_message=alert_message,
            alert_type=alert_type,
            severity=severity,
            alert_data=alert_data,
        )

        # Serialize payload once so HMAC and body use identical bytes
        payload_bytes = json.dumps(payload, sort_keys=True).encode("utf-8")

        # Build headers (HMAC computed over payload_bytes). The User-Agent is the fetch's own.
        headers = self._build_headers(payload_bytes, webhook_secret)
        user_agent = headers.pop("User-Agent")

        # Send with retries
        last_error = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await safe_fetch.fetch(
                    webhook_url,
                    method="POST",
                    content=payload_bytes,
                    headers=headers,
                    user_agent=user_agent,
                    max_bytes=MAX_RESPONSE_BYTES,
                    deadline=self.timeout,
                    lookups=_WEBHOOK_LOOKUPS,
                )

                if response.status_code in (200, 201, 202, 204):
                    logger.info(
                        "Webhook sent successfully",
                        extra={
                            "webhook_url": self._mask_url(webhook_url),
                            "alert_title": alert_title,
                            "status_code": response.status_code,
                        },
                    )
                    return WebhookResult(
                        success=True,
                        status_code=response.status_code,
                    )
                else:
                    last_error = f"HTTP {response.status_code}"
                    logger.warning(
                        "Webhook returned non-success status",
                        extra={
                            "webhook_url": self._mask_url(webhook_url),
                            "status_code": response.status_code,
                            "attempt": attempt + 1,
                        },
                    )

            except safe_fetch.UnsafeUrlError as e:
                # Nothing was sent; the same URL is refused again on a retry.
                logger.warning("Webhook URL refused (%s)", e.category)
                error = HOST_UNRESOLVED if isinstance(e, safe_fetch.UnresolvableHostError) else URL_REFUSED
                return WebhookResult(success=False, error=error)
            except safe_fetch.ResponseRefusedError as e:
                logger.warning("Webhook response refused (%s), attempt %d", e, attempt + 1)
                return WebhookResult(success=False, error=RESPONSE_REFUSED)
            except safe_fetch.FetchTimeoutError:
                last_error = TIMED_OUT
                logger.warning(f"Webhook timeout, attempt {attempt + 1}")
            except safe_fetch.FetchFailedError as e:
                last_error = CONNECTION_FAILED
                logger.warning("Webhook connection error, attempt %d: %s", attempt + 1, type(e.__cause__).__name__)
            except Exception:
                last_error = UNEXPECTED
                logger.exception(f"Webhook send error, attempt {attempt + 1}")

            # Wait before retry (exponential backoff)
            if attempt < self.max_retries:
                await self._sleep(2**attempt)

        logger.error(
            f"Webhook failed after {self.max_retries + 1} attempts",
            extra={
                "webhook_url": self._mask_url(webhook_url),
                "error": last_error,
            },
        )
        return WebhookResult(success=False, error=last_error)

    def _build_payload(
        self,
        alert_id: str | None,
        alert_title: str,
        alert_message: str,
        alert_type: str | None,
        severity: str,
        alert_data: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Build webhook JSON payload."""
        payload = {
            "event": "alert",
            "timestamp": int(time.time()),
            "alert": {
                "id": alert_id,
                "title": alert_title,
                "message": alert_message,
                "type": alert_type,
                "severity": severity,
            },
            "source": "social-sentiment-pricing",
        }

        if alert_data:
            payload["alert"]["data"] = alert_data

        return payload

    def _build_headers(
        self,
        payload_bytes: bytes,
        secret: str | None,
    ) -> dict[str, str]:
        """Build request headers with optional HMAC signature."""
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "SSP-Webhook/1.0",
        }

        if secret:
            # Create HMAC-SHA256 signature over the exact bytes being sent
            signature = hmac.new(
                secret.encode("utf-8"),
                payload_bytes,
                hashlib.sha256,
            ).hexdigest()
            headers["X-SSP-Signature"] = f"sha256={signature}"
            headers["X-SSP-Timestamp"] = str(int(time.time()))

        return headers

    def _mask_url(self, url: str) -> str:
        """The scheme, host and port of a webhook URL, for logging: the rest can be its secret (BUG-1015)."""
        return address_origin(url)

    async def _sleep(self, seconds: float) -> None:
        """Async sleep for retry backoff."""
        import asyncio

        await asyncio.sleep(seconds)

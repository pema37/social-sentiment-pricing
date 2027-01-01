# backend/services/integration/exceptions.py
"""
Typed exceptions for integration service layer.

Using typed exceptions instead of generic ValueError/RuntimeError lets
callers (routes, Celery tasks) distinguish credential failures from
network failures and surface the right message to the merchant.
"""

import httpx


class IntegrationError(Exception):
    """Base class for all integration errors."""


class CredentialsInvalidError(IntegrationError):
    """
    Raised when a store refuses the credentials stored for it (HTTP 401), or they cannot be
    read: a Shopify token or WooCommerce keys. The message is for the server's log; the
    merchant reads the code (DEFAULT_MESSAGE), which the frontend turns into a sentence.

    Callers should:
      1. Set integration.status = IntegrationStatus.ERROR
      2. Set integration.error_message = CREDENTIALS_INVALID_RECONNECT_REQUIRED
      3. Surface a reconnect CTA to the merchant (not a generic 500)

    The integration OAuth flow already allows reconnect from ERROR state
    (see _RECONNECTABLE_STATUSES in oauth.py), so no other changes are needed.
    """

    DEFAULT_MESSAGE = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"

    def __init__(
        self,
        store_url: str,
        integration_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        self.store_url = store_url
        self.integration_id = integration_id
        self.detail = detail or self.DEFAULT_MESSAGE
        super().__init__(
            f"Store credentials invalid for {store_url} "
            f"(integration_id={integration_id}): {self.detail}. "
            "The merchant must reconnect the store."
        )


# What a store in ERROR asks the merchant for a reconnect with: the code above, and the health
# check's two texts for the same state, which it writes over the code (connection_health.py). A
# change of them there fails tests/integration_security/test_r3b_sync_c_refused_store.py.
RECONNECT_TEXTS = (
    CredentialsInvalidError.DEFAULT_MESSAGE,
    "Shopify access token was revoked. Reconnect your store.",
    "Stored credentials are invalid. Please reconnect.",
)


class RateLimitedError(IntegrationError):
    """Raised when the platform returns HTTP 429. Caller should back off."""

    def __init__(self, store_url: str, retry_after: int = 60) -> None:
        self.store_url = store_url
        self.retry_after = retry_after
        super().__init__(f"Rate limited by Shopify for {store_url}. Retry after {retry_after}s.")


class ProductFetchError(IntegrationError):
    """
    A store could not be asked for one product, which it may well have. Raised by
    fetch_single_product(raise_on_failure=True) only.

    `temporary`: the same request may work some minutes later. The store gave no answer, was busy
    or broken (408, 429, 5xx), or Shopify throttled the request or failed on its side. Otherwise it
    would end the same way: a refused address or token, an answer that cannot be read.
    The message is the failure's type, for the server's log.
    """

    def __init__(self, failure: Exception) -> None:
        if isinstance(failure, httpx.HTTPStatusError):
            status = failure.response.status_code
            self.temporary = status in (408, 429) or status >= 500
        else:
            self.temporary = (
                isinstance(failure, httpx.RequestError | RateLimitedError)
                or "INTERNAL_SERVER_ERROR" in getattr(failure, "codes", ())  # ShopifyGraphQLError
            )
        super().__init__(type(failure).__name__)


class ItemNotLinkedError(IntegrationError):
    """
    A store item is not linked to a product by hand (ProductSyncService.look_up_store_item):
    what the routes answer. detail is a fixed text for the merchant.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class SyncError(IntegrationError):
    """Raised when a sync operation fails for a recoverable reason."""

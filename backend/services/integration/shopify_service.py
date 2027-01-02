# backend/services/integration/shopify_service.py
"""
Shopify Integration Service.

MIGRATED (2026-02-15): REST Admin API → GraphQL Admin API
Shopify requires all new apps to use GraphQL as of April 2025.
https://shopify.dev/docs/apps/build/graphql/migrate

PATCHED (2025-01-07): Added price verification after push to detect
when Shopify silently rejects or modifies price updates.

FIXED (2026-02-16): _graphql() now routes through RetryableClient
instead of bypassing it via raw httpx.AsyncClient. This restores
retry, rate limiting, and circuit breaker protections.

MODULARIZED (2026-02-17): Split into mixins for maintainability.
  - shopify_products.py  → Product fetching + parsing
  - shopify_pricing.py   → Price updates + verification
  - shopify_orders.py    → Orders API for outcome measurement
  - shopify_webhooks.py  → Webhook registration + verification

All downstream callers unchanged: ShopifyService().method() still works.

FIXED (2026-03-20): generate_oauth_url now uses admin.shopify.com/store/{name}
format instead of {shop}.myshopify.com/admin/oauth/authorize. Shopify's unified
admin intercepts the old format and routes based on active browser session,
causing installs to land on the wrong store. The explicit store path format
forces Shopify to use the correct store regardless of session state.

DEBUG (2026-03-21): Added detailed logging to exchange_oauth_code to capture
the exact Shopify error response when token exchange fails.

SECURITY (2026-11-30): that logging is gone again. exchange_oauth_code logs the
HTTP status, the answer's OAuth error code (see _token_request) and the exception
class only, returns fixed error codes, and no longer
logs a prefix of the authorization code: the response body and exception text used
to reach the log, integrations.error_message and the redirect URL.

SECURITY (2026-11-30): requests go to <name>.myshopify.com and nowhere else.
_get_shop_domain() used to pass any value containing a dot through unchanged, so a
store_url such as "attacker.example" received the client secret (code exchange) and
the access token (every GraphQL call). It now raises InvalidShopDomainError for
anything that is not a shop host; _graphql_url() and the code exchange build their
URL with the same check. A refused store_url ends in the failure each public method
already returns for a store it cannot reach (see "Shop host guard" below).

SECURITY (2026-12-10): the code exchange is sent on http_client.store_api_client, the
client of every Admin API call (core.safe_fetch.PinnedTransport). It used a plain httpx
client, which looked the shop's host up again itself to connect: the host was a shop
host, but the address the client secret went to was never checked. Now it goes to an
address its own lookup checked as public; a host with any other address, or with none,
is sent nothing and the result is OAUTH_ERROR_UNREACHABLE.

FIXED (2026-12-10): BUG-463. Shopify does not refuse a request for an API version that is
not available (any more): it answers from another version it supports, with a normal 200,
and names that version only in the X-Shopify-API-Version response header, which nothing
read. _graphql() now logs a WARNING naming the shop, the requested and the served version
when they differ, once per shop and served version per process. API_VERSION is unchanged:
which version to request is the owner's decision.

FIXED (2026-12-11): BUG-471. _graphql() took every answer for a JSON object with a list of
error objects and returned its "data" as it was: a body that was a list, a string or null,
an "errors" that was text or held anything but objects, or a "data" that was not an object
raised AttributeError or TypeError (here or in the caller), which no caller's except clause
expects (they catch ValueError and httpx errors): an unreadable 500 or a crashed task. An
answer with neither data nor errors came back as null ("data": null) or as {} (no "data"),
which a caller that takes a missing payload for success took for one. Now each such answer
raises ValueError with a fixed message (GRAPHQL_*), and every answer that could be read is
handled as before.

FIXED (2026-12-11): BUG-472. The GraphQL Admin API limits by query cost: each answer reports
the store's cost bucket in extensions.cost.throttleStatus, and a request the bucket cannot
pay for comes back as a GraphQL error with extensions.code "THROTTLED" (HTTP 200). Nothing
read either, so rapid or parallel requests emptied the bucket and failed as generic GraphQL
errors. _graphql() now updates the store's rate-limit state from every answer's cost (the
state RetryableClient consults before each request: a nearly empty bucket makes the next
request wait until it has refilled), and raises ShopifyThrottledError for THROTTLED: a
ValueError, as before, and a RateLimitedError, with the seconds to wait.

FIXED (2026-12-14): BUG-470 and BUG-472 follow-up. An answer with errors raised a plain
ValueError, which dropped the errors' extensions.code: the product push could not tell a
productCreate Shopify refused before running it (ACCESS_DENIED, SHOP_INACTIVE,
MAX_COST_EXCEEDED) from one that may have run (INTERNAL_SERVER_ERROR), and warned that the
product might exist after either. It is now a ShopifyGraphQLError (a ValueError, with the
same message) that keeps the codes; ShopifyThrottledError is one too. A MAX_COST_EXCEEDED
answer's requested cost no longer sets a wait for the store's next request (the query was
refused, and ran nothing). fetch_product_cursors() for a store URL that is not a shop raises
the ProductCursorEnumerationError a store it cannot reach gives (BUG-467 follow-up): it
returned [None], one chunk of a store that has products, which the sync then fetched and
failed.

FIXED (2026-03-29): AP-002 — Added validate_token_or_raise().
Previously, operations (sync, price push) called the Shopify API directly
without first checking if the stored token was still accepted. A revoked
or expired token produced a generic 401 deep inside a mixin, which was
either swallowed or surfaced as an opaque 500. Now:
  - validate_token_or_raise() runs a lightweight { shop { id } } GraphQL call
  - On 401 → raises CredentialsInvalidError (typed, not ValueError)
  - Callers (sync_service, price_push_service, Celery health check) catch
    CredentialsInvalidError and set integration.status = ERROR with
    error_message = CREDENTIALS_INVALID_RECONNECT_REQUIRED
  - Frontend IntegrationCard.tsx shows reconnect CTA when status == ERROR
  - OAuth init already allows reconnect from ERROR state (oauth.py line ~60)
"""

import base64
import hashlib
import hmac
import logging
import math
import re
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx
from celery.exceptions import SoftTimeLimitExceeded

from core.config import settings

from .base import EcommerceService
from .exceptions import CredentialsInvalidError, ProductFetchError, RateLimitedError
from .http_client import RetryableClient, retry_after_seconds
from .rate_limit import DEFAULT_BACKOFF_SECONDS, graphql_cost_wait_seconds, rate_limit_tracker
from .retry import RetryConfig, execute_with_retry
from .schemas import (
    ConnectionStatus,
    OAuthResult,
    PriceUpdateResponse,
    PriceUpdateResult,
    ProductSyncResult,
    WebhookRegistration,
)
from .shopify_auth import InvalidShopDomainError, normalize_shop_domain, shop_url
from .shopify_orders import ShopifyOrdersMixin
from .shopify_pricing import ShopifyPricingMixin
from .shopify_products import ProductCursorEnumerationError, ShopifyProductsMixin
from .shopify_webhooks import ShopifyWebhooksMixin

if TYPE_CHECKING:
    from .schemas import ExternalProduct, PriceUpdateRequest

logger = logging.getLogger(__name__)

# OAuthResult.error values of ShopifyService.exchange_oauth_code(). Fixed codes on
# purpose: the result is stored on the integration and travels back to the browser in
# the redirect, so it must not carry anything the remote host said.
OAUTH_ERROR_REJECTED = "token_exchange_rejected"  # the shop answered with an HTTP error status
OAUTH_ERROR_UNREACHABLE = "token_exchange_unreachable"  # no answer: connection error or timeout
OAUTH_ERROR_BAD_RESPONSE = "token_exchange_bad_response"  # an answer without a usable access token
OAUTH_ERROR_INVALID_SHOP = "invalid_shop_domain"  # the store URL is not <name>.myshopify.com: nothing was sent
# SHOPIFY_CLIENT_ID or SHOPIFY_CLIENT_SECRET is not set: nothing was sent (any token request).
OAUTH_ERROR_NOT_CONFIGURED = "token_request_not_configured"
# Only from refresh_access_token() and migrate_to_expiring_token(): Shopify answered that the
# token sent is dead (unknown, replaced, expired, revoked, app uninstalled), in the words it
# documents for that grant (_DEAD_REFRESH_TOKEN, _DEAD_SUBJECT_TOKEN). Final: retrying cannot
# help, the merchant has to reconnect.
OAUTH_ERROR_TOKEN_DEAD = "token_dead"
# Only from those two: any other 400 or 401 (invalid_client, an unexpected error code, no
# code). Not an answer about the shop's token but about the request: the app's client id or
# secret, its configuration, the request's shape. Nothing is marked; the same token is tried
# again later. (FIXED 2026-12-15: until then every 400/401 counted as a dead token, so a wrong
# client secret would have set every Shopify integration to "reconnect required".)
OAUTH_ERROR_REFUSED = "token_request_refused"
# Only from those two: any other 4xx but 408 and 429 (402 a frozen shop, 403, 404 no such
# shop, 423 a locked one). An answer about this shop or this request: sent again it gets
# the same, and Shopify was reached, so the token migration does not count it as a sign
# that Shopify is down (FIXED 2026-12-16).
OAUTH_ERROR_DECLINED = "token_request_declined"
# Any other failure (no answer, 408, 429, 5xx, an unreadable answer) keeps one of the codes
# above it and may be retried later with the same token.

# (HTTP status, OAuth `error`) answers that mean the token sent is dead. A refresh token:
# 401 invalid_grant is what Shopify documents (2026-12-23); its pages said 401 invalid_request
# before. A migration's old token: 400 invalid_subject_token. invalid_grant is OAuth's own code
# for a bad grant (RFC 6749, 5.2). A wrong client secret gets 400 invalid_request and an unknown
# client id 400 application_cannot_be_found (statuses measured by other developers:
# https://github.com/xorbitsai/xagent/pull/3940), so neither reads as a dead token. The id and
# secret of another valid app are expected to get invalid_grant: every store with a refresh
# token then reads as "reconnect required" until they are put right.
_DEAD_REFRESH_TOKEN = frozenset({(401, "invalid_request"), (400, "invalid_grant"), (401, "invalid_grant")})
_DEAD_SUBJECT_TOKEN = frozenset({(400, "invalid_subject_token"), (400, "invalid_grant"), (401, "invalid_grant")})

# The shape of an OAuth error code (RFC 6749, 5.2): the only part of an error answer that is
# read or logged.
_OAUTH_ERROR_CODE = re.compile(r"[a-z_]{1,64}")


def _oauth_error_code(response: httpx.Response) -> str | None:
    """The `error` field of a JSON error answer, when it has the shape of an OAuth error code."""
    try:
        data = response.json()
    except SoftTimeLimitExceeded:
        raise  # a Celery task's time is up (BUG-819): an Exception, but not an unreadable answer
    except Exception:  # not JSON, or a body that was not read
        return None
    code = data.get("error") if isinstance(data, dict) else None
    return code if isinstance(code, str) and _OAUTH_ERROR_CODE.fullmatch(code) else None


# Expiring offline access tokens (required for public apps from 2027-01-01): every token
# request asks for one. The access token lives 1 hour, the refresh token 90 days.
# https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens
TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
OFFLINE_TOKEN_TYPE = "urn:shopify:params:oauth:token-type:offline-access-token"
# The longest access-token lifetime read from an answer (Shopify's is an hour). A larger
# expires_in is unusable, as a missing one is (FIXED 2026-12-16: past about 2.5e11 seconds,
# now + expires_in raised OverflowError, which a caller such as the health poll took for
# credentials that cannot be read, "reconnect").
MAX_EXPIRES_IN_SECONDS = 366 * 24 * 60 * 60

# A refresh runs while its caller waits, holding the shop's lock and a database connection
# (token_manager), so a refresh or a migration is sent at most twice (10 s each), not four
# times with up to 30 s pauses: it starts 5 minutes before the token expires, and the next
# call tries again. Sending either again is safe: the refresh token stays usable until the
# new one is used, and a repeated migration answers with the same pair.
_TOKEN_GRANT_RETRY = RetryConfig(max_retries=1, base_delay=0.5, max_delay=2.0)

# RateLimitedError.retry_after when a 429 carries no usable Retry-After (the value the
# error has always defaulted to).
DEFAULT_RETRY_AFTER_SECONDS = 60

# The response header in which Shopify names the API version that served a request (BUG-463).
API_VERSION_HEADER = "X-Shopify-API-Version"
# The (shop, served version) pairs ShopifyService._graphql() has reported, so that each is
# logged once per process; no more than MAX_API_VERSION_MISMATCHES_REMEMBERED of them. The
# served version is the remote's text: only its first _API_VERSION_TEXT_LIMIT characters
# are kept and logged.
MAX_API_VERSION_MISMATCHES_REMEMBERED = 10_000
_API_VERSION_TEXT_LIMIT = 40
_api_version_mismatches: set[tuple[str, str]] = set()
_api_version_mismatches_lock = threading.Lock()

# The ValueError messages of ShopifyService._graphql() for an answer it cannot read (BUG-471).
# Fixed texts: they never carry what the answer held. Errors that cannot be read are still
# errors, and keep the "GraphQL error" prefix of the messages Shopify's errors give.
GRAPHQL_ANSWER_NOT_AN_OBJECT = "GraphQL answer cannot be read: it is not a JSON object"
GRAPHQL_DATA_NOT_AN_OBJECT = "GraphQL answer cannot be read: its data is not a JSON object"
# A GraphQL answer has data, or errors that say why it has none (GraphQL spec, 7.1.1-7.1.2):
# an answer with neither, its "data" null or missing, tells nothing, a success least of all.
GRAPHQL_NO_DATA = "GraphQL answer cannot be read: it has no data and no errors"
GRAPHQL_ERRORS_UNREADABLE = "GraphQL error: the answer's errors cannot be read (not a list of objects)"
# The ValueError message for an answer with errors: "GraphQL error: <their messages>".
GRAPHQL_ERROR_PREFIX = "GraphQL error: "
# The extensions.code of the GraphQL error by which Shopify refuses a request that its cost
# bucket for the store cannot pay for (BUG-472).
THROTTLED_ERROR_CODE = "THROTTLED"
# ... and of the one by which it refuses a query that asks for more than a single query may
# (1,000 points), before running it: admin-graphql/2026-01, "Status and error codes", and
# apps/build/apis/graphql-admin/rate-limits, "Single query limit" (BUG-472 follow-up).
MAX_COST_EXCEEDED_ERROR_CODE = "MAX_COST_EXCEEDED"


class ShopifyGraphQLError(ValueError):
    """
    A GraphQL Admin API answer with errors (top-level "errors"): ShopifyService._graphql()
    raises it with the message it has always raised for them, "GraphQL error: <Shopify's
    messages>" (GRAPHQL_ERRORS_UNREADABLE for errors that are not a list of objects). A
    ValueError, as that error was: every caller that catches ValueError catches this one.

    `codes`: the errors' extensions.code values (Shopify's THROTTLED, ACCESS_DENIED,
    SHOP_INACTIVE, MAX_COST_EXCEEDED, INTERNAL_SERVER_ERROR, ...), in the errors' order and
    each once; () when none has one. `has_codeless_error`: an error of the answer has no code
    (no extensions object, no code, or a code that is not text), or the errors cannot be read,
    so the codes do not say all that went wrong. A caller that decides by the codes (the
    product push: did Shopify refuse a mutation before running it?) decides nothing from an
    error without one (BUG-470 follow-up). The codes are Shopify's text: they are compared,
    never logged. Never carries the access token.
    """

    def __init__(self, message: str, *, codes: tuple[str, ...] = (), has_codeless_error: bool = False) -> None:
        ValueError.__init__(self, message)
        self.codes = tuple(codes)
        self.has_codeless_error = has_codeless_error


class ShopifyThrottledError(ShopifyGraphQLError, RateLimitedError):
    """
    Shopify throttled a GraphQL Admin API request (BUG-472): the app's cost bucket for the
    store could not pay for it, and the answer's errors carry extensions.code "THROTTLED".
    This is how the GraphQL Admin API reports its rate limit: with HTTP 200, not with a 429.

    Retryable: Shopify checks the bucket before it runs a request, so nothing was run, a
    mutation neither, and the same request can be sent again once the bucket has refilled,
    after `retry_after` seconds (whole seconds, at least 1). ShopifyService._graphql() has
    already marked the store as rate limited for that long, so the store's next request
    through RetryableClient waits for it first (at most rate_limit.MAX_WAIT_SECONDS).

    A ShopifyGraphQLError, like every other answer with errors _graphql() raises for: a
    ValueError, so a caller that catches ValueError catches this one, and the message is the
    one it had ("GraphQL error: Throttled"); its codes include THROTTLED. Code that tests for
    ValueError itself (type(e) is ValueError) does not take it for one: such code has to name
    ShopifyThrottledError. Also a RateLimitedError, the error validate_token_or_raise() raises
    for a 429: a caller that backs off for Shopify's rate limit does so for both. `store_url`
    is the store's key in the rate-limit tracker (the shop host for a client without one).
    Never carries the access token.
    """

    def __init__(
        self,
        message: str = GRAPHQL_ERROR_PREFIX + "Throttled",
        *,
        store_url: str | None = None,
        retry_after: float | None = None,
        codes: tuple[str, ...] = (THROTTLED_ERROR_CODE,),
        has_codeless_error: bool = False,
    ) -> None:
        # Not RateLimitedError.__init__, whose message is another one: the callers' message stays.
        ShopifyGraphQLError.__init__(self, message, codes=codes, has_codeless_error=has_codeless_error)
        seconds = DEFAULT_BACKOFF_SECONDS
        if isinstance(retry_after, (int, float)) and math.isfinite(retry_after) and retry_after > 0:
            seconds = retry_after
        self.store_url = store_url
        self.retry_after = max(1, math.ceil(seconds))


def _graphql_error_text(errors: object) -> str | None:
    """
    An answer's errors as _graphql() has always put them in its ValueError: their messages,
    "; " between them, after GRAPHQL_ERROR_PREFIX. An error without a message, or whose
    message is not text, adds "" (a message that was not text raised TypeError). None when
    `errors` is not a list of objects (BUG-471).
    """
    if not isinstance(errors, list) or not all(isinstance(error, dict) for error in errors):
        return None
    messages = (error.get("message") for error in errors)
    return GRAPHQL_ERROR_PREFIX + "; ".join(message if isinstance(message, str) else "" for message in messages)


def _graphql_error_codes(errors: object) -> tuple[tuple[str, ...], bool]:
    """
    An answer's errors' extensions.code values, in the errors' order and each once, and
    whether an error has none (ShopifyGraphQLError.codes and .has_codeless_error). A code is
    non-empty text; an error that is not an object, or whose extensions is not an object,
    has none. Errors that are not a list cannot be read: (), True.
    """
    if not isinstance(errors, list):
        return (), True
    codes: list[str] = []
    codeless = False
    for error in errors:
        extensions = error.get("extensions") if isinstance(error, dict) else None
        code = extensions.get("code") if isinstance(extensions, dict) else None
        if not isinstance(code, str) or not code:
            codeless = True
        elif code not in codes:
            codes.append(code)
    return tuple(codes), codeless


class ShopifyService(
    ShopifyProductsMixin,
    ShopifyPricingMixin,
    ShopifyOrdersMixin,
    ShopifyWebhooksMixin,
    EcommerceService,
):
    """
    Shopify GraphQL Admin API integration.

    Migrated from REST to GraphQL per Shopify requirement (April 2025).
    All admin calls go to: POST /admin/api/{version}/graphql.json

    Rate Limits: 1,000 cost points per second (throttled query cost)

    Methods are organized into mixins by domain:
    - Products:  fetch_products, fetch_single_product
    - Pricing:   update_price (with verification)
    - Orders:    fetch_product_sales_data (for outcome measurement)
    - Webhooks:  register_webhooks, unregister_webhooks, verify_webhook_signature
    """

    API_VERSION = "2025-10"
    REQUIRED_SCOPES = ["read_products", "write_products", "read_orders"]
    WEBHOOK_TOPICS = [
        "products/create",
        "products/update",
        "products/delete",
        "app/subscriptions_update",
        "app/uninstalled",
    ]
    WEBHOOK_TOPICS_GQL = [
        "PRODUCTS_CREATE",
        "PRODUCTS_UPDATE",
        "PRODUCTS_DELETE",
        "APP_SUBSCRIPTIONS_UPDATE",
        "APP_UNINSTALLED",
    ]

    # Price verification tolerance (rounding: $19.999 -> $20.00)
    PRICE_VERIFICATION_TOLERANCE = Decimal("0.02")

    def __init__(self, retry_config: RetryConfig | None = None):
        config = retry_config or RetryConfig(
            max_retries=3,
            base_delay=1.0,
            max_delay=30.0,
        )
        super().__init__(config)

    @property
    def platform_name(self) -> str:
        return "shopify"

    # ================================================================
    # GraphQL core (used by all mixins)
    # ================================================================

    def _graphql_url(self, shop_domain: str) -> str:
        """
        Single endpoint for ALL Shopify Admin API calls.

        Raises InvalidShopDomainError (a ValueError) unless shop_domain names a shop:
        the access token is never addressed to another host, whatever the caller passes.
        """
        return shop_url(shop_domain, f"admin/api/{self.API_VERSION}/graphql.json")

    async def _graphql(
        self,
        rc: RetryableClient,
        shop_domain: str,
        access_token: str,
        query: str,
        variables: dict | None = None,
    ) -> dict:
        """
        One GraphQL Admin API request: the answer's data, a dict.

        Besides what RetryableClient raises (httpx errors, StoreUrlNotAllowedError, ...):
          * ShopifyThrottledError (a ShopifyGraphQLError) when Shopify throttled the request
            (BUG-472);
          * ShopifyGraphQLError("GraphQL error: <Shopify's messages>"), a ValueError with the
            errors' codes, for any other answer with errors; its message is
            GRAPHQL_ERRORS_UNREADABLE when they are not a list of objects;
          * ValueError with a fixed GRAPHQL_* message for an answer that cannot be read: not a
            JSON object, data that is not an object, neither data nor errors (its "data" null
            or missing: GRAPHQL_NO_DATA) (BUG-471). An answer that is not JSON raises what
            response.json() raises (json.JSONDecodeError, a ValueError), as before.

        Every answer's extensions.cost updates the store's rate-limit state (BUG-472), with
        or without errors: see _update_rate_limit. The requested cost of a query Shopify
        refused for it (MAX_COST_EXCEEDED) sets no wait.
        """
        payload: dict = {"query": query}
        if variables:
            payload["variables"] = variables

        response = await rc.post(
            self._graphql_url(shop_domain),
            headers=self._auth_headers(access_token),
            json=payload,
        )
        # Before the body is read: a field the served version lacks is a GraphQL error.
        self._warn_if_served_by_another_version(shop_domain, response)
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError(GRAPHQL_ANSWER_NOT_AN_OBJECT)

        errors = body.get("errors")
        codes, codeless = _graphql_error_codes(errors) if errors else ((), False)
        throttled = THROTTLED_ERROR_CODE in codes
        wait = await self._update_rate_limit(
            rc, body, throttled, max_cost_exceeded=MAX_COST_EXCEEDED_ERROR_CODE in codes
        )
        if throttled:
            logger.warning(
                "Shopify throttled a GraphQL request for shop %s (its cost bucket could not pay for it): "
                "the store's next request waits %.1fs",
                shop_domain,
                wait,
            )
            raise ShopifyThrottledError(
                _graphql_error_text(errors) or GRAPHQL_ERROR_PREFIX + "Throttled",
                store_url=self._rate_limit_key(rc) or shop_domain,
                retry_after=wait,
                codes=codes,
                has_codeless_error=codeless,
            )
        if errors:
            raise ShopifyGraphQLError(
                _graphql_error_text(errors) or GRAPHQL_ERRORS_UNREADABLE, codes=codes, has_codeless_error=codeless
            )

        data = body.get("data")
        if data is None:
            # Not {}: a caller that takes a missing payload for success would take this for one
            # (cancel_subscription downgraded the merchant, register_webhooks reported every
            # topic registered).
            raise ValueError(GRAPHQL_NO_DATA)
        if not isinstance(data, dict):
            raise ValueError(GRAPHQL_DATA_NOT_AN_OBJECT)
        return data

    @staticmethod
    def _rate_limit_key(rc: RetryableClient) -> str | None:
        """
        The key of the store's state in the rate-limit tracker: the store URL RetryableClient
        consults the tracker with before each of its requests (wait_if_needed). None for a
        client without one (a stand-in), which has no state to update.
        """
        store_url = getattr(rc, "store_url", None)
        return store_url if isinstance(store_url, str) else None

    async def _update_rate_limit(
        self, rc: RetryableClient, body: dict, throttled: bool, *, max_cost_exceeded: bool = False
    ) -> float:
        """
        Update the store's rate-limit state from the answer's extensions.cost (BUG-472) and
        return the wait the answer calls for, in seconds (0.0 for none): while the bucket is
        nearly empty, or after THROTTLED, the store is rate limited until the bucket has
        refilled, so its next request through RetryableClient waits for it instead of being
        throttled (rate_limit.graphql_cost_wait_seconds; MAX_WAIT_SECONDS at most). An answer
        without a cost that can be read changes nothing; a throttled one without such a cost
        waits DEFAULT_BACKOFF_SECONDS. `max_cost_exceeded` (the answer's errors carry
        MAX_COST_EXCEEDED): the query's requested cost sets no wait, Shopify refused the query.
        """
        extensions = body.get("extensions")
        cost = extensions.get("cost") if isinstance(extensions, dict) else None
        key = self._rate_limit_key(rc)
        if key is None:
            return graphql_cost_wait_seconds(cost, throttled=throttled, max_cost_exceeded=max_cost_exceeded)
        return await rate_limit_tracker.update_from_graphql_cost(
            key, cost, throttled=throttled, max_cost_exceeded=max_cost_exceeded
        )

    def _warn_if_served_by_another_version(self, shop_domain: str, response: object) -> None:
        """
        Log a WARNING when Shopify answered from another API version than API_VERSION
        (BUG-463), once per (shop, served version) per process.

        For a version that is not available (any more) Shopify serves the request from
        another version it supports, with a normal 200, and names that version only in the
        X-Shopify-API-Version response header: fields and behaviour then differ from those
        this code was written for, without any error. This only reports; which version to
        request is the owner's decision (API_VERSION, and api_version in shopify.app.toml).

        The header is matched in any letter case (httpx.Headers). An answer without it, or
        with an empty one, says nothing; neither does a stand-in response without httpx
        headers. Never raises: the answer is used as before.
        """
        headers = getattr(response, "headers", None)
        if not isinstance(headers, httpx.Headers):
            return
        served = (headers.get(API_VERSION_HEADER) or "").strip()[:_API_VERSION_TEXT_LIMIT]
        if not served or served == self.API_VERSION:
            return
        # shop_domain is the shop host every caller got from _get_shop_domain(), and
        # _graphql_url() has just accepted it.
        with _api_version_mismatches_lock:
            if (shop_domain, served) in _api_version_mismatches:
                return
            if len(_api_version_mismatches) >= MAX_API_VERSION_MISMATCHES_REMEMBERED:
                return
            _api_version_mismatches.add((shop_domain, served))
        logger.warning(
            "Shopify API version mismatch for shop %s: requested %s, served %r. Shopify answers a request "
            "for a version that is not available (any more) from another one, so queries may behave "
            "differently; review ShopifyService.API_VERSION. Logged once per shop and served version.",
            shop_domain,
            self.API_VERSION,
            served,
        )

    # ================================================================
    # GID helpers (used by all mixins)
    # ================================================================

    @staticmethod
    def _gid(resource: str, numeric_id: str) -> str:
        """Build Shopify Global ID → gid://shopify/Product/123"""
        return f"gid://shopify/{resource}/{numeric_id}"

    @staticmethod
    def _numeric_id(gid: str) -> str:
        """Extract '123' from gid://shopify/Product/123"""
        return gid.rsplit("/", 1)[-1] if gid else gid

    # ================================================================
    # OAuth
    # ================================================================

    def generate_oauth_url(self, store_url: str, state: str, redirect_uri: str) -> str:
        """Raises InvalidShopDomainError (a ValueError) if store_url is not a Shopify shop."""
        shop_domain = self._get_shop_domain(store_url)
        store_name = shop_domain.replace(".myshopify.com", "")
        params = {
            "client_id": settings.SHOPIFY_CLIENT_ID,
            "scope": ",".join(self.REQUIRED_SCOPES),
            "redirect_uri": redirect_uri,
            "state": state,
        }
        # FIXED (2026-03-20): Use admin.shopify.com/store/{name} format.
        return f"https://admin.shopify.com/store/{store_name}/oauth/authorize?{urlencode(params)}"

    async def exchange_oauth_code(self, store_url: str, code: str, redirect_uri: str) -> OAuthResult:
        """
        Exchange the authorization code for an access token.

        This request carries the app's client secret. On failure OAuthResult.error is
        one of the fixed OAUTH_ERROR_* codes: what the remote host answered and the
        text of an exception are never copied into the result (it is stored on the
        integration and sent back in the redirect) and never logged, but for the HTTP
        status and the answer's OAuth error code in the log (see _token_request).
        Neither is any part of the authorization code.

        The secret is posted to https://<name>.myshopify.com/admin/oauth/access_token
        and to no other host: for any other store_url nothing is sent and the result
        is OAUTH_ERROR_INVALID_SHOP. It goes out on the client of every Shopify request
        (http_client.store_api_client): the shop's host is looked up once and the post
        is sent to one of the addresses that lookup gave, all of them checked public,
        with the name in the Host header, in TLS SNI and in the certificate check. A
        host with an address that is not public, or with no address, is never sent
        anything, and the result is OAUTH_ERROR_UNREACHABLE. Redirects are not followed.

        It asks for an expiring offline token (expiring=1, required for public apps from
        2027-01-01): the result carries refresh_token and expires_at, which the caller
        stores with the access token (token_manager.store_token_pair).

        Sent once (FIXED 2026-12-15): a code can be used only once, and an exchange Shopify
        has processed retires every other refresh token of the shop. Sending it again after
        a timeout or a 5xx could only be refused, after Shopify may already have issued a
        pair nobody stored. Only a connection that was never made is tried once more.
        """
        try:
            shop_domain = self._get_shop_domain(store_url)
            token_url = shop_url(shop_domain, "admin/oauth/access_token")
        except InvalidShopDomainError:
            logger.warning("OAuth exchange refused: the store URL is not a Shopify shop domain")
            return OAuthResult(success=False, error=OAUTH_ERROR_INVALID_SHOP)

        logger.info("OAuth exchange starting — shop=%s redirect_uri=%s", shop_domain, redirect_uri)
        result, _status, _error_code = await self._token_request(
            shop_domain,
            token_url,
            {"code": code, "expiring": "1"},
            operation_name="shopify_oauth",
            label="OAuth exchange",
            one_time=True,
        )
        if result.success:
            logger.info("OAuth exchange succeeded for shop=%s", shop_domain)
        return result

    async def refresh_access_token(self, store_url: str, refresh_token: str) -> OAuthResult:
        """
        Trade a refresh token for a new expiring access token and a new refresh token.

        Shopify rotates both on every refresh, and using the new refresh token retires the
        old one: the caller must store the pair it gets back, in one write, before anything
        else refreshes this shop (services/integration/token_manager.py holds the per-shop
        lock). On failure the error is OAUTH_ERROR_TOKEN_DEAD when Shopify answered that the
        refresh token is dead (invalid_grant, or 401 invalid_request: reconnect needed),
        OAUTH_ERROR_REFUSED for any other 400/401 (the app's credentials or configuration,
        not the token), another OAUTH_ERROR_* code when the refresh may simply be tried
        again later. In every case but the first the refresh token is still the shop's.
        """
        return await self._token_grant(
            store_url,
            {"grant_type": "refresh_token", "refresh_token": refresh_token},
            operation_name="shopify_token_refresh",
            label="Token refresh",
            dead_answers=_DEAD_REFRESH_TOKEN,
        )

    async def migrate_to_expiring_token(self, store_url: str, access_token: str) -> OAuthResult:
        """
        Swap a non-expiring offline access token for an expiring one (token exchange).

        Shopify permanently invalidates the old token for Admin API calls once this
        succeeds, so the caller must store the returned pair before using the shop again.
        If storing fails, repeating this call with the same old token within seven days
        returns the same pair (Shopify's documented recovery). Errors as for
        refresh_access_token(); OAUTH_ERROR_TOKEN_DEAD (400 invalid_subject_token, or
        invalid_grant) means Shopify did not take the old token: not active, not an
        offline token of this app and shop, or already expiring.
        """
        return await self._token_grant(
            store_url,
            {
                "grant_type": TOKEN_EXCHANGE_GRANT,
                "subject_token": access_token,
                "subject_token_type": OFFLINE_TOKEN_TYPE,
                "requested_token_type": OFFLINE_TOKEN_TYPE,
                "expiring": "1",
            },
            operation_name="shopify_token_migration",
            label="Token migration",
            dead_answers=_DEAD_SUBJECT_TOKEN,
        )

    async def _token_grant(
        self,
        store_url: str,
        fields: dict[str, str],
        *,
        operation_name: str,
        label: str,
        dead_answers: frozenset[tuple[int, str]],
    ) -> OAuthResult:
        """
        refresh_access_token() and migrate_to_expiring_token(). An error answer listed in
        `dead_answers` is OAUTH_ERROR_TOKEN_DEAD; any other 400/401 is OAUTH_ERROR_REFUSED;
        any other 4xx but 408 and 429 is OAUTH_ERROR_DECLINED.
        """
        try:
            shop_domain = self._get_shop_domain(store_url)
            token_url = shop_url(shop_domain, "admin/oauth/access_token")
        except InvalidShopDomainError:
            logger.warning("%s refused: the store URL is not a Shopify shop domain", label)
            return OAuthResult(success=False, error=OAUTH_ERROR_INVALID_SHOP)

        result, status_code, error_code = await self._token_request(
            shop_domain, token_url, fields, operation_name=operation_name, label=label
        )
        if not result.success and (status_code, error_code) in dead_answers:
            return OAuthResult(success=False, error=OAUTH_ERROR_TOKEN_DEAD)
        if not result.success and status_code in (400, 401):
            logger.error(
                "%s for shop=%s was refused (HTTP %s, %s), not as a dead token: check "
                "SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET and the app's configuration",
                label,
                shop_domain,
                status_code,
                error_code or "no OAuth error code",
            )
            return OAuthResult(success=False, error=OAUTH_ERROR_REFUSED)
        if (
            not result.success
            and status_code is not None
            and 400 <= status_code < 500
            and status_code not in (408, 429)
        ):
            return OAuthResult(success=False, error=OAUTH_ERROR_DECLINED)
        if result.success and (result.refresh_token is None or result.expires_at is None):
            # Asked for an expiring token and got one that does not expire: storing it as
            # an expiring pair would be wrong, and so would keeping the old one.
            logger.error("%s for shop=%s returned no refresh token or no expiry", label, shop_domain)
            return OAuthResult(success=False, error=OAUTH_ERROR_BAD_RESPONSE)
        return result

    async def _token_request(
        self,
        shop_domain: str,
        token_url: str,
        fields: dict[str, str],
        *,
        operation_name: str,
        label: str,
        one_time: bool = False,
    ) -> tuple[OAuthResult, int | None, str | None]:
        """
        POST the client credentials plus `fields` to the shop's token endpoint, form-encoded
        as Shopify documents it, and read the token answer.

        It asks for a JSON answer. FIXED 2026-12-23 (BUG-823): without the Accept header
        Shopify answers a 4xx with an HTML page, in which no error code is found. A dead
        token then counted as OAUTH_ERROR_REFUSED: three dead non-expiring tokens stopped
        every migration run, and a dead refresh token never set its integration to ERROR
        (reconnect required).

        Returns the result and, when the shop answered with an HTTP error status, that
        status and the answer's OAuth error code (its `error` field, when it has the shape
        of one), None otherwise. The request carries the app's client secret and a
        merchant credential: none of what is sent, an exception's text, or anything the
        remote host answered other than the status and that code, is logged or copied into
        the result (fixed OAUTH_ERROR_* codes). Nothing is sent when the client id or
        secret is not set (OAUTH_ERROR_NOT_CONFIGURED). The post goes out on
        http_client.store_api_client (see exchange_oauth_code).

        A refresh or a migration is sent again as _TOKEN_GRANT_RETRY allows. A `one_time`
        request (the code exchange) is sent again only when its connection was never made.
        """
        # Imported here, not with RetryableClient above: tests/test_shopify_service.py
        # imports this module on a stand-in http_client that defines only the two names
        # imported there.
        from .http_client import StoreUrlNotAllowedError, store_api_client

        if not settings.SHOPIFY_CLIENT_ID or not settings.SHOPIFY_CLIENT_SECRET:
            logger.error(
                "%s not sent for shop=%s: SHOPIFY_CLIENT_ID or SHOPIFY_CLIENT_SECRET is not set", label, shop_domain
            )
            return OAuthResult(success=False, error=OAUTH_ERROR_NOT_CONFIGURED), None, None

        body = {
            "client_id": settings.SHOPIFY_CLIENT_ID,
            "client_secret": settings.SHOPIFY_CLIENT_SECRET,
            **fields,
        }

        async def _post():
            async with store_api_client("shopify", timeout=10.0) as client:
                response = await client.post(token_url, data=body, headers={"Accept": "application/json"})
                response.raise_for_status()
                return response.json()

        async def _post_unless_sent():
            try:
                return await _post()
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # No connection, so nothing reached Shopify: the code is still unused. (Also
                # the shop host without an address: ShopLookupFailedError is a ConnectError.)
                return await _post()

        try:
            if one_time:
                data = await _post_unless_sent()
            else:
                data = await execute_with_retry(_post, config=_TOKEN_GRANT_RETRY, operation_name=operation_name)
        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code
            error_code = _oauth_error_code(e.response)
            logger.error(
                "%s failed for shop=%s: HTTP %s (%s)",
                label,
                shop_domain,
                status_code,
                error_code or "no OAuth error code",
            )
            return OAuthResult(success=False, error=OAUTH_ERROR_REJECTED), status_code, error_code
        except httpx.RequestError as e:
            # Also the shop host without an address (ShopLookupFailedError, a ConnectError,
            # retried as one) and a redirect whose Location is not read (StoreAnswerRefusedError).
            logger.error("%s request error for shop=%s: %s", label, shop_domain, type(e).__name__)
            return OAuthResult(success=False, error=OAUTH_ERROR_UNREACHABLE), None, None
        except StoreUrlNotAllowedError:
            # The shop host's lookup gave an address that is not public (or more addresses
            # than are checked): nothing was sent, the transport logged why (a fixed text),
            # and it is not retried.
            logger.error("%s refused for shop=%s: the addresses of its host were refused", label, shop_domain)
            return OAuthResult(success=False, error=OAUTH_ERROR_UNREACHABLE), None, None
        except SoftTimeLimitExceeded:
            # FIXED 2026-12-21 (BUG-819): Celery's soft time limit, raised while this code
            # ran, is an Exception. Read as an unreadable answer, a refresh or migration
            # failed and the task went on until the hard limit killed it.
            raise
        except Exception as e:
            logger.error("%s unexpected error for shop=%s: %s", label, shop_domain, type(e).__name__)
            return OAuthResult(success=False, error=OAUTH_ERROR_BAD_RESPONSE), None, None

        return self._read_token_answer(data, shop_domain, label), None, None

    @staticmethod
    def _read_token_answer(data: object, shop_domain: str, label: str) -> OAuthResult:
        """
        The OAuthResult of a token answer: access_token (required), scope, and for an
        expiring token refresh_token and expires_at (now + expires_in seconds). A
        refresh_token without a usable expires_in (a whole number of seconds from 1 to
        MAX_EXPIRES_IN_SECONDS), or the reverse, is read as a non-expiring token: neither
        is kept.
        """
        access_token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(access_token, str) or not access_token:
            logger.error("%s for shop=%s returned no access token", label, shop_domain)
            return OAuthResult(success=False, error=OAUTH_ERROR_BAD_RESPONSE)
        scope = data.get("scope")
        refresh_token = data.get("refresh_token")
        expires_in = data.get("expires_in")
        expiring = (
            isinstance(refresh_token, str)
            and bool(refresh_token)
            and isinstance(expires_in, int)
            and not isinstance(expires_in, bool)
            and 0 < expires_in <= MAX_EXPIRES_IN_SECONDS
        )
        return OAuthResult(
            success=True,
            access_token=access_token,
            refresh_token=refresh_token if expiring else None,
            expires_at=datetime.now(UTC) + timedelta(seconds=expires_in) if expiring else None,
            scope=scope if isinstance(scope, str) else None,
        )

    # ================================================================
    # AP-002: Token validation — call before any sync/push operation
    # ================================================================

    async def validate_token_or_raise(
        self,
        store_url: str,
        access_token: str,
        integration_id: str | None = None,
    ) -> None:
        """
        Validate that the stored token is still accepted by Shopify.

        Runs a minimal { shop { id } } GraphQL query — cheapest possible call
        (1 cost point). On success, returns None. On failure, raises a typed
        exception so the caller can update integration.status and surface a
        reconnect CTA to the merchant instead of a generic 500.

        Call this at the start of any operation that requires a valid token:
          - sync_service.py: before starting a product sync
          - price_push_service.py: before pushing a price update
          - Celery health check: already called via health_check(), see below

        Raises:
            CredentialsInvalidError: token rejected by Shopify (HTTP 401), or
                store_url is not a Shopify shop domain (nothing is sent then).
                Caller must set integration.status = ERROR and
                error_message = CREDENTIALS_INVALID_RECONNECT_REQUIRED.
            RateLimitedError: Shopify returned HTTP 429, or throttled the
                request (ShopifyThrottledError, also a ValueError: the GraphQL
                Admin API reports its rate limit as a THROTTLED error, not as
                429). Caller should reschedule the operation.
            httpx.RequestError: network failure. Caller may retry.

        Example usage in sync_service.py:
            from services.integration.exceptions import CredentialsInvalidError

            try:
                await service.validate_token_or_raise(
                    store_url=integration.store_url,
                    access_token=decrypted_token,
                    integration_id=str(integration.id),
                )
            except CredentialsInvalidError:
                integration.status = IntegrationStatus.ERROR
                integration.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
                db.add(integration)
                await db.commit()
                return  # caller surfaces reconnect CTA via ERROR status
        """
        try:
            shop_domain = self._get_shop_domain(store_url)
        except InvalidShopDomainError as e:
            # No token can be valid for a store that is not a Shopify shop, and none is
            # sent to it. Same outcome as a revoked token: the callers mark the
            # integration ERROR and the merchant reconnects with a real shop domain.
            logger.warning(
                "validate_token_or_raise: store URL of integration_id=%s is not a Shopify shop domain",
                integration_id,
            )
            raise CredentialsInvalidError(
                store_url=store_url,
                integration_id=integration_id,
                detail="store URL is not a Shopify shop domain",
            ) from e
        query = "{ shop { id } }"

        try:
            async with RetryableClient(store_url, "shopify", RetryConfig(max_retries=1), timeout=10.0) as rc:
                await self._graphql(rc, shop_domain, access_token, query)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
                logger.warning(
                    f"validate_token_or_raise: 401 from Shopify for "
                    f"store={store_url} integration_id={integration_id}. "
                    "Token is revoked or expired — merchant must reconnect."
                )
                raise CredentialsInvalidError(
                    store_url=store_url,
                    integration_id=integration_id,
                ) from e
            if e.response.status_code == 429:
                # The header is the shop's text: "2.0" (what Shopify sends), a date or
                # anything else made int() raise ValueError instead of this error. A value
                # that is not a usable number of seconds counts as missing.
                seconds = retry_after_seconds(e.response.headers.get("Retry-After"))
                retry_after = DEFAULT_RETRY_AFTER_SECONDS if seconds is None else math.ceil(seconds)
                raise RateLimitedError(store_url=store_url, retry_after=retry_after) from e
            # Other HTTP errors (500, 503, etc.) — let caller handle
            raise
        except ValueError as e:
            # GraphQL-level error on a { shop { id } } query is unusual —
            # log it but don't treat as a credential failure
            # The type only (R10-F): the text is Shopify's error messages.
            logger.warning("validate_token_or_raise: GraphQL error for store=%s: %s", store_url, type(e).__name__)
            raise

    # ================================================================
    # Verify credentials (used by WooCommerce connect flow + PATCH endpoint)
    # ================================================================

    async def verify_credentials(self, store_url: str, access_token: str) -> bool:
        """
        Boolean credential check for use in connect/update flows.

        For runtime operation guards, prefer validate_token_or_raise() which
        raises a typed exception with context instead of returning bool.
        """
        if not self._is_shop(store_url, "verify_credentials"):
            return False
        shop_domain = self._get_shop_domain(store_url)
        query = "{ shop { name } }"
        try:
            async with RetryableClient(store_url, "shopify", self.retry_config, 10.0) as rc:
                await self._graphql(rc, shop_domain, access_token, query)
                return True
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError):
            return False

    # ================================================================
    # Health check (called by Celery check_all_integration_health task)
    # ================================================================

    async def health_check(self, store_url: str, access_token: str) -> ConnectionStatus:
        """
        Lightweight liveness check: every 30 minutes (check_all_integration_health) and for
        GET /integrations/{id}/health.

        Returns ConnectionStatus.UNAUTHORIZED when the token is revoked. What a result does to
        the store's status is in connection_health.py: UNAUTHORIZED is ERROR, and the frontend's
        IntegrationCard.tsx then offers to reconnect. The OAuth init allows that from ERROR (see
        _RECONNECTABLE_STATUSES in oauth.py).
        """
        if not self._is_shop(store_url, "health_check"):
            return ConnectionStatus.UNHEALTHY
        shop_domain = self._get_shop_domain(store_url)
        query = "{ shop { name } }"
        try:
            async with RetryableClient(store_url, "shopify", RetryConfig(max_retries=1), 10.0) as rc:
                await self._graphql(rc, shop_domain, access_token, query)
                return ConnectionStatus.HEALTHY
        except httpx.HTTPStatusError as e:
            status_map = {
                401: ConnectionStatus.UNAUTHORIZED,
                429: ConnectionStatus.RATE_LIMITED,
            }
            return status_map.get(e.response.status_code, ConnectionStatus.UNHEALTHY)
        except ShopifyThrottledError:
            # Shopify's rate limit (BUG-472), as a 429 is: not a store that cannot be reached.
            return ConnectionStatus.RATE_LIMITED
        except (httpx.RequestError, ValueError):
            return ConnectionStatus.UNHEALTHY

    async def shop_currency(self, store_url: str, access_token: str) -> object:
        """
        The code of the currency the store sells in, for a store no product sync has read since 2026-12-23
        (a sync gets it with the products). Raises what _graphql raises.
        """
        shop_domain = self._get_shop_domain(store_url)
        async with RetryableClient(store_url, "shopify", RetryConfig(max_retries=1), 10.0) as rc:
            shop = (await self._graphql(rc, shop_domain, access_token, "{ shop { currencyCode } }")).get("shop")
        return shop.get("currencyCode") if isinstance(shop, dict) else None

    # ================================================================
    # Internal helpers
    # ================================================================

    def _get_shop_domain(self, store_url: str) -> str:
        """
        The shop host, <name>.myshopify.com, for a stored store URL (a bare store name
        is completed). Raises InvalidShopDomainError, a ValueError, for anything else:
        a custom domain, another host, an address, a port, a path.
        """
        return normalize_shop_domain(store_url)

    # ================================================================
    # Shop host guard for the methods that live in the mixins
    # ================================================================
    #
    # Every mixin method starts with self._get_shop_domain(store_url), outside its own
    # try block, and that call now raises for a store_url that is not a shop host. The
    # callers (routes, sync and price-push services, Celery tasks that loop over all
    # integrations) expect the result the method already returns for a store it cannot
    # reach, not an exception. The overrides below give them exactly that, and send
    # nothing.

    def _is_shop(self, store_url: str, operation: str) -> bool:
        try:
            self._get_shop_domain(store_url)
        except InvalidShopDomainError:
            logger.warning(
                "%s refused: the integration's store URL is not a Shopify shop domain (%.100r)", operation, store_url
            )
            return False
        return True

    async def fetch_products(
        self,
        store_url: str,
        access_token: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> ProductSyncResult:
        if not self._is_shop(store_url, "fetch_products"):
            return ProductSyncResult(success=False, error=InvalidShopDomainError.MESSAGE)
        return await super().fetch_products(store_url, access_token, cursor, limit)

    async def fetch_product_cursors(
        self,
        store_url: str,
        access_token: str,
        page_size: int = 100,
        *,
        product_ids: set[str] | None = None,
        skus: set[str] | None = None,
    ) -> list[str | None]:
        if not self._is_shop(store_url, "fetch_product_cursors"):
            # What a store whose pages cannot be listed raises (BUG-467 follow-up). [None], what
            # this returned, read as one page of a store that has products, and callers then
            # failed later in fetch_products (the sync orchestrator stops earlier, at
            # validate_token_or_raise, for a URL that is not a shop).
            raise ProductCursorEnumerationError(
                f"Shopify product pages could not be listed (page 1): {InvalidShopDomainError.MESSAGE}",
                reason=ProductCursorEnumerationError.REQUEST_FAILED,
            )
        return await super().fetch_product_cursors(
            store_url, access_token, page_size, product_ids=product_ids, skus=skus
        )

    async def fetch_single_product(
        self,
        store_url: str,
        access_token: str,
        external_product_id: str,
        *,
        raise_on_failure: bool = False,
    ) -> "ExternalProduct | None":
        if not self._is_shop(store_url, "fetch_single_product"):
            if raise_on_failure:  # nothing was asked: not a product that is gone (BUG-674)
                raise ProductFetchError(InvalidShopDomainError())
            return None
        return await super().fetch_single_product(
            store_url, access_token, external_product_id, raise_on_failure=raise_on_failure
        )

    async def update_price(
        self,
        store_url: str,
        access_token: str,
        request: "PriceUpdateRequest",
    ) -> PriceUpdateResponse:
        if not self._is_shop(store_url, "update_price"):
            return PriceUpdateResponse(
                result=PriceUpdateResult.FAILED,
                external_product_id=request.external_product_id,
                error=InvalidShopDomainError.MESSAGE,
            )
        return await super().update_price(store_url, access_token, request)

    async def fetch_product_sales_data(
        self,
        store_url: str,
        access_token: str,
        external_product_id: str,
        created_at_min: str,
        created_at_max: str,
    ) -> dict | None:
        if not self._is_shop(store_url, "fetch_product_sales_data"):
            return None
        return await super().fetch_product_sales_data(
            store_url, access_token, external_product_id, created_at_min, created_at_max
        )

    async def register_webhooks(
        self,
        store_url: str,
        access_token: str,
        callback_url: str,
    ) -> list[WebhookRegistration]:
        if not self._is_shop(store_url, "register_webhooks"):
            return [
                WebhookRegistration(success=False, topic=topic, error=InvalidShopDomainError.MESSAGE)
                for topic in self.WEBHOOK_TOPICS
            ]
        return await super().register_webhooks(store_url, access_token, callback_url)

    async def unregister_webhooks(
        self,
        store_url: str,
        access_token: str,
        webhook_ids: list[str],
    ) -> bool:
        if not self._is_shop(store_url, "unregister_webhooks"):
            return False
        return await super().unregister_webhooks(store_url, access_token, webhook_ids)

    def verify_webhook_signature(self, payload: bytes, signature: str, secret: str) -> bool:
        """
        The mixin's check (base64 HMAC-SHA256 of the body, optionally prefixed "sha256="),
        with the digests compared as bytes: hmac.compare_digest() raises TypeError for a
        str with non-ASCII characters, so such an X-Shopify-Hmac-Sha256 header on
        POST /webhooks/shopify/{id} was a 500 instead of a 401.
        """
        if not isinstance(signature, str) or not isinstance(secret, str):
            return False
        if signature.startswith("sha256="):
            signature = signature[7:]
        computed = base64.b64encode(hmac.new(secret.encode(), payload, hashlib.sha256).digest())
        return hmac.compare_digest(computed, signature.encode("utf-8", "surrogatepass"))

    def _auth_headers(self, access_token: str) -> dict:
        return {
            "X-Shopify-Access-Token": access_token,
            "Content-Type": "application/json",
        }

    def _parse_datetime(self, date_str: str | None) -> datetime | None:
        if not date_str:
            return None
        try:
            return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        except ValueError:
            return None

# backend/services/integration/http_client.py

"""
HTTP client with built-in retry, rate limiting, and circuit breaker.

SECURITY (2026-11-30): every request is checked before it is sent. The URLs come from
integrations.store_url, which a user typed, and the requests carry that store's
credentials. (ensure_request_allowed, the form and the addresses at once, is what the
routes call before a URL is stored; requests are checked as described below.)

SECURITY (2026-12-01): every request goes through core.safe_fetch.PinnedTransport (see
store_api_client). It looks the store's host up once, refuses unless every address it
gets is public, and connects to one of those addresses, with the name in the Host header,
in TLS SNI and in the certificate check. The check used to resolve the name on its own
and httpx resolved it again to connect: a DNS server that answered the second lookup with
an internal address got the request, with the merchant's API keys or access token
(BUG-343, "Remaining"). The form of a URL is still checked first, before any lookup
(ensure_request_shape).
"""

import ipaddress
import logging
import math
import re
from urllib.parse import urlsplit

import httpx

from core import safe_fetch

from .circuit_breaker import CircuitBreaker, circuit_breaker_registry
from .rate_limit import rate_limit_tracker
from .retry import DEFAULT_RETRY_CONFIG, RetryConfig, execute_with_retry
from .shopify_auth import is_shop_request_url

logger = logging.getLogger(__name__)

# ── What a store URL may look like (WooCommerce and any platform without a fixed host) ──
#
# Kept: plain http (WooCommerce stores without TLS exist and were accepted before), any
# port, and a path, because WordPress is often installed in a sub-directory
# (https://example.com/shop).
MAX_STORE_URL_LENGTH = 2048
# Printable ASCII without the space. No control characters, and nothing httpx would
# IDNA- or percent-encode into a different request than the one that was checked.
_URL_CHARACTERS = re.compile(r"[!-~]+")
# host or host:port and nothing else: no "user:password@", no empty port.
_AUTHORITY = re.compile(r"(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_.-]+)(?::(?P<port>[0-9]{1,5}))?")
# Host names made only of these characters are looked up identically by the validator
# (urllib + getaddrinfo) and by httpx (the rule of services/prospect_audit_service.py).
_PLAIN_HOSTNAME = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?\.?")
# A host whose last label is a number (decimal, or hex after "0x") is an IPv4 address to
# some readers and a name to others: WHATWG URL parsers read "127.0.0.1.", "0x7f.1" and
# "2130706433" as 127.0.0.1, while getaddrinfo() looks "127.0.0.1." up in DNS, where it
# does not resolve, so the address check passes it. Only the canonical dotted quad means
# the same to all of them; any other host ending in a number is refused.
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")
# getaddrinfo() has no timeout of its own: a lookup of a store's host (for a request, or
# for a store URL that is about to be saved) is given up after this.
DNS_CHECK_TIMEOUT_SECONDS = 10.0
# A Retry-After longer than a day is not a rate limit; such a value is dropped.
LONGEST_RETRY_AFTER_SECONDS = 86_400.0

# The threads that look store hosts up. A lookup that does not come back holds its thread
# until the system resolver gives up, tens of seconds, and a merchant chooses the DNS
# server of a WooCommerce store's host: so these lookups have threads of their own, apart
# from the event loop's default pool and from core.safe_fetch's shared pool, which other
# features use. Shopify hosts (<name>.myshopify.com, answered by Shopify's DNS) have their
# own again, so that lookups a WooCommerce host keeps busy do not hold up Shopify requests.
_STORE_LOOKUPS = safe_fetch.LookupPool(4, "store-api-dns")
_SHOPIFY_LOOKUPS = safe_fetch.LookupPool(4, "shopify-api-dns")


def _lookups_for(platform: str) -> safe_fetch.LookupPool:
    return _SHOPIFY_LOOKUPS if platform == "shopify" else _STORE_LOOKUPS


class StoreUrlNotAllowedError(ValueError):
    """
    A request was not sent, because its URL is not one that requests for this platform
    may go to: its form (ensure_request_shape), or what its host gave the lookup whose
    answer the connection would have used (the transport, see store_api_client): an
    address that is not public, more addresses than are checked, or no address at all (a
    Shopify host that gives none raises ShopLookupFailedError instead).

    A ValueError: the services already answer a ValueError from a store call with their
    usual failure result. The message is fixed and never contains the URL.
    """

    MESSAGE = "Store URL is not allowed"

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)


class ShopLookupFailedError(httpx.ConnectError):
    """
    Shopify only: the shop's host (<name>.myshopify.com) gave no address, because the
    lookup failed or did not finish in time. Nothing was sent.

    Shopify's DNS answers for every shop host, so this is a failure on the way, as it was
    when httpx looked the host up itself and raised ConnectError: an httpx.ConnectError,
    retried as one (execute_with_retry), counted by the circuit breaker as one, and
    answered by the services as one. A WooCommerce host that gives no address is refused
    instead (StoreUrlNotAllowedError), as it was by the check before every request. The
    message is fixed.
    """

    MESSAGE = "The shop's host name could not be resolved"

    def __init__(self, request: httpx.Request | None = None) -> None:
        super().__init__(self.MESSAGE, request=request)


class StoreAnswerRefusedError(httpx.RemoteProtocolError):
    """
    The store answered, and the answer was refused unread: a redirect whose Location
    core.safe_fetch.PinnedTransport does not let httpx read (too long, too much of it not
    ASCII, naming a host too long to be one, or one httpx cannot read).

    An httpx.RequestError, like any answer that breaks the protocol: the services answer
    it with their usual failure ("Could not reach the store" and the like),
    execute_with_retry does not retry it (it retries connection errors and timeouts only),
    and the store's circuit breaker counts it as a failure of the store. The message is
    fixed.
    """

    MESSAGE = "The store's answer was refused"

    def __init__(self, request: httpx.Request | None = None) -> None:
        super().__init__(self.MESSAGE, request=request)


def _is_ambiguous_ipv4(host: str) -> bool:
    """True for a host that ends in a number (see _NUMERIC_LABEL) and is not a canonical dotted-quad IPv4 address."""
    labels = host.split(".")
    if len(labels) > 1 and labels[-1] == "":
        labels.pop()  # one trailing dot
    if _NUMERIC_LABEL.fullmatch(labels[-1]) is None:
        return False
    try:
        return str(ipaddress.IPv4Address(host)) != host
    except ValueError:  # trailing dot, fewer than four parts, hex, leading zeros, out of range
        return True


def store_url_shape_problem(url: object) -> str | None:
    """
    What is wrong with the form of a store URL or of a request URL built from one, or
    None. No I/O.

    Allowed: http:// or https://, a host name of plain ASCII characters or an IP
    literal, optionally a port, optionally a path. Refused: any other scheme,
    credentials in the URL, a query string or a fragment (a stored
    "http://internal-host/x?y=" would otherwise cut off the /wp-json/... path the
    service appends and choose the request's path itself), a backslash, whitespace,
    control and non-ASCII characters (an internationalised domain has to be entered in
    its xn-- form), and an IPv4 address in any spelling but the dotted quad
    ("127.0.0.1." with a trailing dot, "0x7f.1", "2130706433", "127.1", "0177.0.0.1").
    """
    if not isinstance(url, str) or not url:
        return "empty"
    if len(url) > MAX_STORE_URL_LENGTH:
        return "too long"
    if not _URL_CHARACTERS.fullmatch(url) or "\\" in url:
        return "unusual characters"
    if "?" in url or "#" in url:
        return "query or fragment"
    if not url.startswith(("http://", "https://")):
        return "scheme"
    try:
        netloc = urlsplit(url).netloc
    except ValueError:  # malformed brackets
        return "malformed"
    authority = _AUTHORITY.fullmatch(netloc)
    if authority is None:
        return "host"
    if authority["port"] is not None and not 0 < int(authority["port"]) <= 65535:
        return "port"
    host = authority["host"].lower()
    if host.startswith("["):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return "host"
    elif not _PLAIN_HOSTNAME.fullmatch(host) or _is_ambiguous_ipv4(host):
        return "host"
    return None


async def store_url_problem(url: object) -> str | None:
    """
    Why no request may be sent to this store URL, or None: its form (see
    store_url_shape_problem), or a host that is, or resolves to, a private, loopback,
    link-local or otherwise non-public address ("not a public address"), or that gives no
    address to judge ("could not be checked").

    For a store URL that is about to be saved (ensure_request_allowed). The address check
    is core.safe_fetch.check_url, the one the transport applies to every request: same
    reading of the URL, same address rules, on the same lookup threads, at most
    DNS_CHECK_TIMEOUT_SECONDS. It says nothing about a later lookup; every request is
    checked again by its transport.
    """
    problem = store_url_shape_problem(url)
    if problem is not None:
        return problem
    try:
        await safe_fetch.check_url(url, lookup_timeout=DNS_CHECK_TIMEOUT_SECONDS, lookups=_STORE_LOOKUPS)
    except safe_fetch.UnresolvableHostError:  # no answer, a failed lookup, or none in time
        return "could not be checked"
    except safe_fetch.UnsafeUrlError:
        return "not a public address"
    except Exception as exc:  # not expected; fail closed all the same
        logger.warning("Store URL check did not complete: %s", type(exc).__name__)
        return "could not be checked"
    return None


def ensure_request_shape(platform: str, url: str) -> None:
    """
    Raise StoreUrlNotAllowedError unless `url` has the form a `platform` request may
    have. No I/O: refused before anything is looked up.

    shopify: https and a shop host, <name>.myshopify.com, only. The requests carry the
    merchant's access token, and the stored store_url decides where they go.

    Every other platform (WooCommerce): see store_url_shape_problem().

    RetryableClient applies this to every request, whoever built the URL, and the product
    push to its own; their transport then judges the host's addresses (store_api_client).
    """
    if platform == "shopify":
        if not is_shop_request_url(url):
            raise StoreUrlNotAllowedError
        return

    problem = store_url_shape_problem(url)
    if problem is not None:
        logger.warning("%s request refused: store URL %s", platform, problem)
        raise StoreUrlNotAllowedError


async def ensure_request_allowed(platform: str, url: str) -> None:
    """
    Raise StoreUrlNotAllowedError unless `url` may be saved as a `platform` store URL.

    For the route that saves a store URL (POST /woocommerce/connect), before it saves it:
    the form (ensure_request_shape) and, for every platform but Shopify, a host that is a
    public address now (store_url_problem). Nothing is saved that no request could be sent
    to, and the route answers with its fixed text. (POST /oauth/init takes Shopify shops
    only, whose names its request schema checks.)

    Requests do not use this. Their transport looks the host up and judges its addresses
    on the very lookup whose answer the connection uses; a check here as well would be a
    second lookup of its own, which would say nothing about the address connected to.
    """
    ensure_request_shape(platform, url)
    if platform == "shopify":
        return

    problem = await store_url_problem(url)
    if problem is not None:
        logger.warning("%s request refused: store URL %s", platform, problem)
        raise StoreUrlNotAllowedError


class _StoreTransport(safe_fetch.PinnedTransport):
    """
    core.safe_fetch.PinnedTransport, on the platform's own lookup threads, whose refusals
    become the errors the callers of RetryableClient already handle. Nothing was sent in
    the first two cases:

      * UnsafeUrlError (an address that is not public, more addresses than are checked,
        or, for every platform but Shopify, no address at all): StoreUrlNotAllowedError,
        the refusal. Not retried (execute_with_retry retries httpx's connection errors and
        timeouts only), and not counted by the circuit breaker (_RefusalsAreNotFailures);
      * UnresolvableHostError for a Shopify request: ShopLookupFailedError, a connection
        error as before (see there);
      * ResponseRefusedError (a redirect whose Location is not read): StoreAnswerRefusedError,
        not retried either.

    The log lines quote SafeFetchError messages, which are fixed: never the URL, never
    remote text.
    """

    def __init__(self, platform: str) -> None:
        super().__init__(lookup_timeout=DNS_CHECK_TIMEOUT_SECONDS, lookups=_lookups_for(platform))
        self._platform = platform

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await super().handle_async_request(request)
        except safe_fetch.UnresolvableHostError as exc:
            if self._platform == "shopify":
                logger.warning("shopify request failed: %s", exc)
                raise ShopLookupFailedError(request) from None
            logger.warning("%s request refused: %s", self._platform, exc)
            raise StoreUrlNotAllowedError from None
        except safe_fetch.UnsafeUrlError as exc:
            logger.warning("%s request refused: %s", self._platform, exc)
            raise StoreUrlNotAllowedError from None
        except safe_fetch.ResponseRefusedError as exc:
            logger.warning("%s request failed: %s", self._platform, exc)
            raise StoreAnswerRefusedError(request) from None


def store_api_client(platform: str, timeout: float) -> httpx.AsyncClient:
    """
    The httpx client for requests to a store of `platform` (RetryableClient, and the
    WooCommerce product push, which is not retried).

    Every request it sends goes through PinnedTransport (_StoreTransport): one lookup on
    the platform's lookup threads, refused unless every address is public, sent to one of
    those addresses. Redirects are not followed: the requests carry the merchant's
    credentials. No cookie a store sets is kept or sent back (safe_fetch.IgnoredCookies):
    WooCommerce authenticates with the API keys and Shopify with the access token, and a
    client's own jar parses every cookie a remote sends, on the event loop. Environment
    proxies do not apply to a client with a transport of its own.
    """
    return httpx.AsyncClient(
        timeout=timeout,
        transport=_StoreTransport(platform),
        cookies=safe_fetch.IgnoredCookies(),
        follow_redirects=False,
    )


def retry_after_seconds(header: str | None) -> float | None:
    """
    The Retry-After header of a 429 answer as a number of seconds, or None when there
    is none or it cannot be used: not a number (an HTTP date, any other text), not
    finite, not positive, or longer than LONGEST_RETRY_AFTER_SECONDS.

    The remote store writes that header. This used to be int(header), which raised
    ValueError for "2.0" or "soon" and so replaced the 429 by an unrelated error. How
    long a call then waits is the rate-limit tracker's decision (rate_limit.py).
    """
    if not header:
        return None
    try:
        seconds = float(header)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(seconds) or not 0 < seconds <= LONGEST_RETRY_AFTER_SECONDS:
        return None
    return seconds


class _RefusalsAreNotFailures:
    """
    A store's circuit breaker around one call, except for a request its transport refused
    before sending it (StoreUrlNotAllowedError): that counts neither as a failure nor as a
    success of the store, as when every refusal came before the breaker. Otherwise five
    refused requests would open the breaker, and the store's next calls would end in
    CircuitOpenError instead of their usual result for a URL that is not allowed.

    "Not found" (404, 410) counts as a success: the store has answered, and only what was asked
    for is gone, such as a product deleted there. Five of those in a row opened the breaker of a
    healthy store, and for 30 s every other call to it failed unsent (BUG-831).
    """

    def __init__(self, breaker: CircuitBreaker) -> None:
        self._breaker = breaker

    async def __aenter__(self):
        await self._breaker.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None and issubclass(exc_type, StoreUrlNotAllowedError):
            return False
        if isinstance(exc_val, httpx.HTTPStatusError) and exc_val.response.status_code in (404, 410):
            exc_type = exc_val = exc_tb = None
        return await self._breaker.__aexit__(exc_type, exc_val, exc_tb)


class RetryableClient:
    """
    HTTP client with retry, rate limit, and circuit breaker.

    Usage:
        async with RetryableClient(store_url, "shopify") as client:
            response = await client.get(url, headers=headers)

    A request to a URL the platform's requests may not go to raises
    StoreUrlNotAllowedError, and nothing is sent: its form is checked first, and its
    host's addresses by the transport (store_api_client), which connects only to an
    address it has just checked.
    """

    def __init__(
        self,
        store_url: str,
        platform: str,
        retry_config: RetryConfig | None = None,
        timeout: float = 30.0,
        use_circuit_breaker: bool = True,
    ):
        self.store_url = store_url
        self.platform = platform
        self.retry_config = retry_config or DEFAULT_RETRY_CONFIG
        self.timeout = timeout
        self.use_circuit_breaker = use_circuit_breaker
        self._client: httpx.AsyncClient | None = None
        self._circuit_breaker: CircuitBreaker | None = None

    async def __aenter__(self):
        self._client = store_api_client(self.platform, self.timeout)
        if self.use_circuit_breaker:
            self._circuit_breaker = await circuit_breaker_registry.get(self.store_url)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._client:
            await self._client.aclose()

    async def _request(self, method: str, url: str, operation_name: str = "request", **kwargs) -> httpx.Response:
        """Make request with retry, rate limit, and circuit breaker"""

        # The form, before the circuit breaker: a refused URL is not a failure of the
        # store. The host's addresses are judged by the transport, on the lookup whose
        # answer the connection uses; its refusals do not count either.
        ensure_request_shape(self.platform, url)

        if self._circuit_breaker:
            async with _RefusalsAreNotFailures(self._circuit_breaker):
                return await self._do_request_with_retry(method, url, operation_name, **kwargs)
        else:
            return await self._do_request_with_retry(method, url, operation_name, **kwargs)

    async def _do_request_with_retry(self, method: str, url: str, operation_name: str, **kwargs) -> httpx.Response:
        """Internal: handles retry and rate limiting"""

        await rate_limit_tracker.wait_if_needed(self.store_url)

        async def _do_request():
            response = await self._client.request(method, url, **kwargs)

            # items(), not dict(response.headers): that looks every name up again in the
            # whole field list, in time quadratic in the number of fields; a store answering
            # 13,000 header fields held the event loop for 7.5 s per answer. Same result.
            headers = dict(response.headers.items())
            await rate_limit_tracker.update_from_response(self.store_url, headers, self.platform)

            if response.status_code == 429:
                retry_after = retry_after_seconds(response.headers.get("Retry-After"))
                await rate_limit_tracker.mark_rate_limited(self.store_url, retry_after)

            response.raise_for_status()
            return response

        return await execute_with_retry(_do_request, config=self.retry_config, operation_name=operation_name)

    async def get(self, url: str, **kwargs) -> httpx.Response:
        return await self._request("GET", url, f"GET {url}", **kwargs)

    async def post(self, url: str, **kwargs) -> httpx.Response:
        return await self._request("POST", url, f"POST {url}", **kwargs)

    async def put(self, url: str, **kwargs) -> httpx.Response:
        return await self._request("PUT", url, f"PUT {url}", **kwargs)

    async def delete(self, url: str, **kwargs) -> httpx.Response:
        return await self._request("DELETE", url, f"DELETE {url}", **kwargs)

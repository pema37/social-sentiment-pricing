"""
Shopify request authenticity and shop addressing.

Rules that several entry points must apply in exactly the same way, kept here so that
there is one copy of each:

  * which host names are Shopify shops. The app's client secret (code exchange) and a
    merchant's access token (every Admin API call) may be sent to such a host and to
    no other;
  * how the HMAC that Shopify puts on its browser redirects (app install, OAuth
    callback) is verified, and how recent the `timestamp` it signs must be
    (is_fresh_shopify_timestamp);
  * which stored integration of a shop a Shopify-signed request continues, whether an
    integration already holds a token, whether it links the shop to its owner's account,
    and which of two holds the newer token pair (see choose_shop_integration,
    links_its_shop and holds_newer_pair).

Pure functions: no I/O, no settings, no database. Used by the OAuth callback, install,
GDPR and billing code (api/v1/routes/integrations/oauth.py, shopify_install.py,
shopify_gdpr.py; services/integration/shopify_billing.py), by the Shopify client and
the product push (shopify_service.py, product_sync_service.py), by RetryableClient
(http_client.py) and by the request schema of POST /oauth/init (schemas/integration.py).
"""

import hashlib
import hmac
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

# Shopify's documented rule for a shop host: letters, digits and hyphens, not starting
# with a hyphen, directly under myshopify.com. Lower case only: callers lower-case first.
# A DNS label holds at most 63 characters, so a longer name cannot be a shop either.
# Always used with fullmatch(): "$" would also accept a trailing newline.
_SHOP_HOST = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.myshopify\.com")
# A bare store name, as merchants type it ("my-store"), which may be completed.
_SHOP_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_SHOP_SUFFIX = ".myshopify.com"


class InvalidShopDomainError(ValueError):
    """
    The value does not name a Shopify shop (<name>.myshopify.com).

    A ValueError, so code that already treats ValueError as "this store cannot be
    used" keeps working. The message is fixed and never contains the refused value.
    """

    MESSAGE = "Store URL is not a Shopify shop domain (expected <store>.myshopify.com)"

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)


def is_shop_host(value: object) -> bool:
    """True only for a lower-case `<name>.myshopify.com` host name and nothing around it."""
    return isinstance(value, str) and _SHOP_HOST.fullmatch(value) is not None


def normalize_shop_domain(store_url: object) -> str:
    """
    The shop host (`<name>.myshopify.com`) a stored or typed Shopify store URL stands for.

    Accepted, in any letter case and with surrounding whitespace:
      my-store                              (a bare store name is completed)
      my-store.myshopify.com
      https://my-store.myshopify.com        (also http://, also with trailing slashes)

    Everything else raises InvalidShopDomainError: another domain, a custom storefront
    domain, an IP address, a port, credentials, a path, a query, a fragment. The result
    is the only thing a request carrying the client secret or an access token may be
    addressed to.
    """
    if not isinstance(store_url, str):
        raise InvalidShopDomainError
    value = store_url.strip().lower()
    for scheme in ("https://", "http://"):
        if value.startswith(scheme):
            value = value[len(scheme) :]
            break
    value = value.rstrip("/")
    if _SHOP_NAME.fullmatch(value):
        value += _SHOP_SUFFIX
    if not is_shop_host(value):
        raise InvalidShopDomainError
    return value


def shop_url(store_url: object, path: str) -> str:
    """
    `https://<shop host>/<path>` for a Shopify store URL.

    The one place where the address of a request that carries the client secret or an
    access token is put together: the code exchange, every Admin GraphQL call and the
    product push all build their URL here. Raises InvalidShopDomainError unless
    `store_url` names a shop, so such a request cannot be addressed to any other host.
    """
    return f"https://{normalize_shop_domain(store_url)}/{path.lstrip('/')}"


def is_shop_request_url(url: object) -> bool:
    """
    True if `url` is an https URL whose host is a shop host: what RetryableClient checks
    before it sends a Shopify request, whoever built the URL.

    Judged on the text itself, without a URL parser: the host is everything between
    "https://" and the next "/", and it has to be a shop host as it stands. A port,
    credentials ("user@"), a backslash or a missing path are therefore refused, and
    there is nothing two parsers could read differently.
    """
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    host, slash, _path = url[len("https://") :].partition("/")
    return bool(slash) and is_shop_host(host)


def _signed_message(pairs: list[tuple[str, str]]) -> str:
    """
    The text Shopify signs: every parameter except `hmac`, as name=value, sorted by
    name and joined with "&".

    "%" and "&" inside a name or a value, and "=" inside a name, are escaped the way
    Shopify's own libraries do it, so that one parameter whose value contains
    "&other=1" cannot stand in for two signed parameters.
    """
    parts = []
    for name, value in sorted(pair for pair in pairs if pair[0] != "hmac"):
        name = name.replace("%", "%25").replace("&", "%26").replace("=", "%3D")
        value = value.replace("%", "%25").replace("&", "%26")
        parts.append(f"{name}={value}")
    return "&".join(parts)


def verify_shopify_query_hmac(
    query_params: Mapping[str, str] | Iterable[tuple[str, str]],
    secret: str | None,
) -> bool:
    """
    Verify the `hmac` parameter Shopify adds to the query string of a browser redirect
    (app install request, OAuth callback): hex HMAC-SHA256 of the other parameters,
    keyed with the app's client secret.

    Pass the decoded query parameters as received, preferably as (name, value) pairs
    (Starlette: `request.query_params.multi_items()`), so that repeated names are seen.

    Returns False, never raises, when
      * the secret is missing (not configured): fail closed;
      * there is no `hmac` parameter, or it is empty;
      * any parameter name occurs more than once. Shopify sends each parameter once
        (code, hmac, host, shop, state, timestamp on the callback). With a repeated
        name, a dict keeps the last value while other readers take the first, so the
        value that was checked need not be the value that is used;
      * the signature does not match.

    Values are compared as decoded text, encoded as UTF-8 for the digest. For what
    Shopify sends (hex, base64url, host names, digits) the decoded and the raw form are
    the same bytes. The digests are compared as bytes: hmac.compare_digest() raises
    TypeError for a str with non-ASCII characters, which turned `?hmac=é` into a 500.
    """
    if not secret:
        return False

    pairs = list(query_params.items()) if isinstance(query_params, Mapping) else list(query_params)
    if any(not isinstance(name, str) or not isinstance(value, str) for name, value in pairs):
        return False
    names = [name for name, _value in pairs]
    if len(names) != len(set(names)):
        return False

    provided = dict(pairs).get("hmac", "")
    if not provided:
        return False

    computed = hmac.new(
        secret.encode("utf-8"),
        _signed_message(pairs).encode("utf-8", "surrogatepass"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(computed.encode("ascii"), provided.encode("utf-8", "surrogatepass"))


# The `timestamp` that Shopify signs into its browser redirects (the app install request and
# the OAuth callback): when it signed the redirect, in seconds since the epoch. A signature
# never expires, so whoever kept a signed URL (browser history, a proxy or access log) could
# send it again at any later time. A signed redirect is therefore accepted only for
# OAUTH_CALLBACK_MAX_AGE_SECONDS after it was signed (the callback since BUG-361, the install
# request since BUG-487): a browser follows Shopify's redirect within seconds, and ten
# minutes leave room for a slow connection or a device that slept in between. A timestamp
# ahead of the server's clock is accepted by OAUTH_CALLBACK_MAX_SKEW_SECONDS, the clock
# tolerance of Shopify's own library (@shopify/shopify-api, lib/utils/hmac-validator.ts:
# HMAC_TIMESTAMP_PERMITTED_CLOCK_TOLERANCE_SEC = 90, which its validateHmac applies in both
# directions to every query Shopify signs).
OAUTH_CALLBACK_MAX_AGE_SECONDS = 600
OAUTH_CALLBACK_MAX_SKEW_SECONDS = 90
# Whole seconds in ASCII digits and nothing around them (fullmatch). Twelve digits are
# good for the next 30,000 years; a longer value is no timestamp Shopify sends.
_WHOLE_SECONDS = re.compile(r"[0-9]{1,12}")


def is_fresh_shopify_timestamp(timestamp: object, now: float) -> bool:
    """
    True if the `timestamp` of a Shopify-signed redirect lies in the accepted window around
    `now` (Unix seconds): at most OAUTH_CALLBACK_MAX_AGE_SECONDS before it and at most
    OAUTH_CALLBACK_MAX_SKEW_SECONDS after it, both ends included.

    False when it is missing or anything but whole seconds in ASCII digits: "1.5", " 1",
    "1\\n", "+1", "1e9", "0x10" and digits of other scripts (which int() would read) are
    refused. Shopify sends whole seconds.

    The timestamp is Shopify's only once the HMAC has been verified
    (verify_shopify_query_hmac), so the routes check the HMAC first. Used by the install
    route (shopify_install.py) and the OAuth callback (oauth.py).
    """
    if not isinstance(timestamp, str) or _WHOLE_SECONDS.fullmatch(timestamp) is None:
        return False
    signed_at = int(timestamp)
    return now - OAUTH_CALLBACK_MAX_AGE_SECONDS <= signed_at <= now + OAUTH_CALLBACK_MAX_SKEW_SECONDS


def shopify_timestamp_offset(timestamp: object, now: float) -> int | None:
    """
    How many seconds a signed `timestamp` lies ahead of `now` (negative: behind it), for the
    log line of a refusal: the offset tells a replay apart from a server clock that is off.
    None when the timestamp is missing or not whole seconds (see is_fresh_shopify_timestamp).
    """
    if not isinstance(timestamp, str) or _WHOLE_SECONDS.fullmatch(timestamp) is None:
        return None
    return int(timestamp) - int(now)


# What integrations.access_token_encrypted holds when there is no token: the placeholder
# written by POST /oauth/init, the install route and the callback's stub ("pending"), and
# the one the app/uninstalled webhook writes ("revoked"). The same values as
# core/encryption.py's _SENTINEL_BYTES, for which decrypt_token() refuses to decrypt;
# tests/integration_security/test_shopify_account_linking.py checks that the two agree.
NO_TOKEN_VALUES = frozenset({b"", b"pending", b"revoked"})


def holds_token(integration: Any) -> bool:
    """
    True if the integration holds an access token from a completed code exchange, False
    for a placeholder (see NO_TOKEN_VALUES) or nothing.

    A Shopify integration gets a token in exactly two places: the OAuth callback after a
    code exchange, and the claim of an integration that such a callback created. Both
    are decided by the browser that completed OAuth with Shopify. So an integration owned
    by a user and holding a token belongs to someone who completed OAuth for that shop;
    an integration owned by a user and holding a placeholder shows only that the user
    typed the shop's name (POST /oauth/init), which anyone can do.
    """
    value = getattr(integration, "access_token_encrypted", None)
    if isinstance(value, str):  # decrypt_token() accepts str too
        value = value.encode()
    elif isinstance(value, bytearray | memoryview):
        value = bytes(value)
    return isinstance(value, bytes) and value not in NO_TOKEN_VALUES


# IntegrationStatus.DISCONNECTED (models/integration.py; a StrEnum, so equal to its value).
# Disconnect sets it and leaves the token where it is (DELETE /integrations/{id}).
_DISCONNECTED = "disconnected"


def links_its_shop(integration: Any) -> bool:
    """
    True if the integration links its shop to its owner's account: a user owns it, it
    holds a token, and it is not DISCONNECTED. The embedded app's session applies the same
    rule to find the account a shop belongs to (ShopifySessionService.link_for_shop in
    services/integration/shopify_session_service.py). DISCONNECTED is the merchant taking
    the link away; a row without a token shows only that someone typed the shop's name.

    A row without a status counts as not DISCONNECTED.
    """
    return (
        getattr(integration, "user_id", None) is not None
        and holds_token(integration)
        and getattr(integration, "status", None) != _DISCONNECTED
    )


def _pair_expiry(integration: Any) -> datetime | None:
    value = getattr(integration, "token_expires_at", None)
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def holds_newer_pair(integration: Any, other: Any) -> bool:
    """
    True if `integration` holds a token that Shopify issued after the one `other` holds.
    Shopify keeps one current pair per app and shop: each code exchange (and each refresh)
    retires the pair before it, whichever of our integrations holds that one. The order is
    told by the access tokens' expiry, which token_manager.store_token_pair records for an
    expiring pair: a new access token always expires the same time after it was issued
    (the token manager's _newest_pair relies on the same).

    False when `integration` holds no token. True when `other` holds none. A token without
    an expiry (a non-expiring offline token) is older than any token that has one, and two
    such tokens cannot be told apart: False.
    """
    if not holds_token(integration):
        return False
    mine = _pair_expiry(integration)
    if mine is None:
        return False
    if not holds_token(other):
        return True
    theirs = _pair_expiry(other)
    return theirs is None or mine > theirs


_EARLIEST = datetime.min.replace(tzinfo=UTC)


def _last_change(integration: Any) -> datetime:
    for name in ("updated_at", "created_at"):
        value = getattr(integration, name, None)
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return _EARLIEST


def choose_shop_integration(integrations: Iterable[Any]) -> Any | None:
    """
    Which of a shop's stored integrations a Shopify-signed request without our state
    continues: the install request (the app's application_url, called on every install
    and every time the app is opened), and the OAuth callback without a state. None if
    there are none.

    In this order, the most recently changed first within each group:
      1. one that links the shop to its owner's account (links_its_shop: owned, holding a
         token, not DISCONNECTED): the app opened again, or reinstalled, by the merchant.
         The one holding the newest pair first (holds_newer_pair): an exchange by another
         account retired the pairs before it, and the callback then gives the token to an
         older one only in its owner's signed-in browser;
      2. one nobody owns that holds a token: an install, or a token kept for a claim,
         that nobody has claimed yet. The callback replaces that token with the new one,
         which then waits for the claim (oauth.py, _keep_token_for_a_claim);
      3. one that holds a token and that its owner disconnected;
      4. one nobody owns without a token: an install that has not been completed;
      5. one a user started (POST /oauth/init) that has never held a token.
    Rows of the last group are typed by any signed-in user. The callback therefore gives
    an integration a user owns the token without that user's signed-in browser only when
    it holds the shop's link and the newest pair (api/v1/routes/integrations/oauth.py),
    and keeps the token for a claim otherwise. Until 2026-11-30 the choice was simply the
    first row the database returned. Until 2026-12-16 every row holding a token ranked
    alike, whatever its owner and status.

    Given one account's integrations of the shop only, the same order says which of them
    POST /oauth/init reconnects and which one a claim puts its token into.
    """

    def rank(integration: Any) -> tuple[int, float, float]:
        owned = getattr(integration, "user_id", None) is not None
        if links_its_shop(integration):
            group = 0
        elif holds_token(integration):
            group = 2 if owned else 1
        else:
            group = 4 if owned else 3
        newest_pair = (_pair_expiry(integration) if group == 0 else None) or _EARLIEST
        return group, -newest_pair.timestamp(), -_last_change(integration).timestamp()

    return min(integrations, key=rank, default=None)

"""
Shopify ID tokens: which shop the app is being used from, inside the Shopify admin.

Inside the Shopify admin the app runs in an iframe. Cookies are third-party there and not
reliable, so App Bridge hands the frontend an ID token instead (formerly "session token"):
a JWT that Shopify signs with HS256 and the app's client secret. It names the shop (`dest`,
`iss`), the app it is for (`aud`), the Shopify user (`sub`) and the admin session (`sid`),
and is good for one minute (`exp`, `nbf`).

FIX (2026-12-15, review F1): until now no backend module verified one. The frontend sent
the ID token as its bearer to every route, core.deps.get_current_user decodes only
ActualPrice's own JWT, and every request of the embedded app answered 401. The frontend
now exchanges the ID token for an ActualPrice access token
(api/v1/routes/auth_shopify.py), and this module is what verifies it.

The rules, all of them required (verify_shopify_id_token):

  * at most MAX_TOKEN_LENGTH characters, three base64url parts and nothing around them;
  * the header's `alg` is HS256 and nothing else: "none" and the other HMAC algorithms
    are refused even when the token is correctly signed with the client secret;
  * the signature is the client secret's;
  * `exp` and `nbf` are there and are numbers; the token is used from `nbf` until `exp`,
    with CLOCK_LEEWAY_SECONDS of leeway for the two clocks;
  * `aud` is the app's client ID (as text, or as a list holding exactly that one value);
  * `dest` is "https://" + a shop host (shopify_auth.is_shop_host) and nothing after it;
  * `iss` is `dest` + "/admin".

python-jose reads the header and verifies the signature. The claims are checked here, not
by jose.jwt.decode(), because of what that function (3.5.0) does with them: it accepts a
token without `exp`, `nbf` or `aud` unless told to require each; it takes `aud` as a list
for a membership test, so a token addressed to this app and to others passes; it reads
`"exp": "123"` as a number and raises TypeError, not a JWT error, for `"exp": null`; it
accepts a token for one more second than its leeway; and it reads the clock itself, so
none of this could be tested at its edges. It also reads a key that parses as JSON as a
set of keys, which is why the secret is handed to it as a constructed key.

An ID token can be replayed until it expires: nothing here remembers a `jti`.

Pure: no database, no network, and nothing is logged here. An error carries one word from
REASONS, for the caller's log, and never the token or anything read from it.

The token and the client secret are held in variables named `token` and `secret` and in no
other: Sentry sends the local variables of the frames of an error it reports, and its SDK
scrubs them by exact name only (BUG-497).
"""

import json
import math
import re
import time
from dataclasses import dataclass, field

from jose import jwk, jws, jwt

from core.config import settings
from services.integration.shopify_auth import is_shop_host

# Shopify's ID tokens are about 500 characters. Anything much longer is not one, and is
# refused by its length alone, before any of it is decoded.
MAX_TOKEN_LENGTH = 4096

# How far the clock of this server and Shopify's may differ.
CLOCK_LEEWAY_SECONDS = 10

_ALGORITHM = "HS256"
_ORIGIN_SCHEME = "https://"

# header.payload.signature in base64url without padding (RFC 7515, compact serialisation).
# Always used with fullmatch(). The library decodes base64 leniently (it skips characters
# that are not in the alphabet), so the text is checked before it is handed over.
_COMPACT_JWS = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")

# Why a token was refused: one word, for logs. Never part of an answer to a client.
REASONS = frozenset(
    {
        "not_configured",  # SHOPIFY_CLIENT_ID or SHOPIFY_CLIENT_SECRET is not set
        "oversized",  # longer than MAX_TOKEN_LENGTH
        "malformed",  # not text, not three base64url parts, or a part that is no JSON object
        "algorithm",  # the header's alg is not HS256
        "signature",  # not signed with the client secret
        "no_expiry",  # exp is missing or is not a number
        "no_not_before",  # nbf is missing or is not a number
        "expired",
        "not_yet_valid",
        "audience",  # aud is not this app's client ID
        "destination",  # dest is not the https origin of a shop
        "issuer",  # iss is not dest + "/admin"
    }
)


class ShopifyIdTokenError(Exception):
    """
    The token is not a valid Shopify ID token for this app.

    `reason` is one of REASONS, and is also the whole text of the error: nothing of the
    token, and no library message (those can quote the token), is kept.
    """

    def __init__(self, reason: str) -> None:
        if reason not in REASONS:
            # A fixed text: the value might be a token passed by mistake.
            raise ValueError("not one of the reasons for refusing a Shopify ID token")
        super().__init__(reason)
        self.reason = reason


class ShopifyIdTokenNotConfigured(ShopifyIdTokenError):  # noqa: N818 - the name callers were given
    """No token can be verified: the app's client ID or client secret is not set (or cannot be a key)."""

    def __init__(self) -> None:
        super().__init__("not_configured")


@dataclass(frozen=True)
class ShopifyIdentity:
    """
    What a verified ID token says. Only `shop` is shown by repr(): the rest is the
    token's, and is not for logs.
    """

    shop: str  # lower-case host, <name>.myshopify.com
    shopify_user: str | None = field(repr=False)  # the token's sub, as text
    session_id: str | None = field(repr=False)  # the token's sid
    expires_at: int = field(repr=False)  # the token's exp, in whole seconds


def _configured(value: object) -> str | None:
    """The setting as it is, or None when it is missing or blank."""
    return value if isinstance(value, str) and value.strip() else None


def _numeric_date(value: object) -> int | float | None:
    """A NumericDate (RFC 7519): a JSON number of seconds since the epoch. None for anything else."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None  # Python's JSON reader takes NaN and Infinity, and reads 1e999 as infinity
    return value


def verify_shopify_id_token(token: str, *, now: float | None = None) -> ShopifyIdentity:
    """
    The shop, Shopify user and admin session a Shopify ID token names.

    Raises ShopifyIdTokenError for a token that fails any of the rules in the module
    docstring, and ShopifyIdTokenNotConfigured (a ShopifyIdTokenError) for any token at
    all while the app's client ID or client secret is not set. `now` is the time to judge
    `exp` and `nbf` at, in seconds since the epoch; the system clock when omitted.
    """
    client_id = _configured(settings.SHOPIFY_CLIENT_ID)
    secret = _configured(settings.SHOPIFY_CLIENT_SECRET)
    if client_id is None or secret is None:
        raise ShopifyIdTokenNotConfigured
    try:
        # A key object, not the text: given text that parses as JSON, the library takes
        # its values for the keys.
        key = jwk.construct(secret, _ALGORITHM)
    except Exception:
        # The library refuses a value that looks like a PEM or SSH key as an HMAC secret.
        raise ShopifyIdTokenNotConfigured from None
    current = time.time() if now is None else now

    if not isinstance(token, str):
        raise ShopifyIdTokenError("malformed")
    if len(token) > MAX_TOKEN_LENGTH:
        raise ShopifyIdTokenError("oversized")
    if _COMPACT_JWS.fullmatch(token) is None:
        raise ShopifyIdTokenError("malformed")

    # `from None` below: a library error can quote the token, and must not ride along
    # into a log that prints the chain.
    try:
        header = jwt.get_unverified_header(token)
    except Exception:
        raise ShopifyIdTokenError("malformed") from None
    if header.get("alg") != _ALGORITHM:
        raise ShopifyIdTokenError("algorithm")
    try:
        payload = jws.verify(token, key, algorithms=[_ALGORITHM])
    except Exception:
        raise ShopifyIdTokenError("signature") from None

    try:
        claims = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ShopifyIdTokenError("malformed") from None
    if not isinstance(claims, dict):
        raise ShopifyIdTokenError("malformed")

    expires_at = _numeric_date(claims.get("exp"))
    if expires_at is None:
        raise ShopifyIdTokenError("no_expiry")
    not_before = _numeric_date(claims.get("nbf"))
    if not_before is None:
        raise ShopifyIdTokenError("no_not_before")
    # RFC 7519: not to be accepted "on or after" exp, and not "before" nbf.
    if current >= expires_at + CLOCK_LEEWAY_SECONDS:
        raise ShopifyIdTokenError("expired")
    if not_before > current + CLOCK_LEEWAY_SECONDS:
        raise ShopifyIdTokenError("not_yet_valid")

    audience = claims.get("aud")
    if isinstance(audience, list) and len(audience) == 1:
        audience = audience[0]
    if not (isinstance(audience, str) and audience == client_id):
        raise ShopifyIdTokenError("audience")

    destination = claims.get("dest")
    shop = ""
    if isinstance(destination, str) and destination.startswith(_ORIGIN_SCHEME):
        shop = destination[len(_ORIGIN_SCHEME) :]
    if not is_shop_host(shop):
        # What follows "https://" is a shop host or the token is refused: a path, a port,
        # credentials, a query, a fragment, upper case and any other domain all fail the
        # one pattern.
        raise ShopifyIdTokenError("destination")
    if claims.get("iss") != f"{_ORIGIN_SCHEME}{shop}/admin":
        raise ShopifyIdTokenError("issuer")

    subject = claims.get("sub")
    if isinstance(subject, int) and not isinstance(subject, bool):
        subject = str(subject)
    session_id = claims.get("sid")
    return ShopifyIdentity(
        shop=shop,
        shopify_user=subject if isinstance(subject, str) and subject else None,
        session_id=session_id if isinstance(session_id, str) and session_id else None,
        expires_at=int(expires_at),
    )

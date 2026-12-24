# backend/services/integration/install_state.py
"""
The OAuth state of an install: signed for one shop, not stored (BUG-813, BUG-818).

The install routes (api/v1/routes/integrations/shopify_install.py) send the merchant to
Shopify's authorize page, and Shopify sends their browser back to the OAuth callback
(oauth.py) with the state it was given. Until 2026-12-23 that state was written into one of
the shop's integrations, and the callback had to find it there. Whatever wrote to that
integration in between ended the install on a 400: the app opened in a second window, or the
other account the integration belonged to. Now the callback checks the signature instead.

A state says one thing: the install routes started this flow for this shop, less than a day
ago. It is no secret and no permission. The callback accepts a request without any state as
well, on Shopify's signature, its fresh timestamp and an unused code, and it treats a request
with a state of this module the same way. So a state can be used more than once, and nothing
depends on who holds it.

Pure: no database, no request.
"""

import base64
import hashlib
import hmac
import re
import secrets
import time

from core.config import settings
from services.integration.shopify_auth import is_shop_host

# The start of every state of the install routes. The callback sends the browser of a flow that
# Shopify started, one with such a state or with none, back into the Shopify admin (oauth.py).
# The states of POST /oauth/init are secrets.token_urlsafe(32), whose alphabet (letters, digits,
# "-" and "_") has no dot, so the two cannot be confused.
INSTALL_STATE_PREFIX = "s."
# How long a state holds: the merchant may leave Shopify's page open.
INSTALL_STATE_TTL_SECONDS = 24 * 60 * 60
# How far beyond a full life from now a state's expiry may lie: the clocks of two API
# processes. A state that claims to live longer is refused, whatever it carries.
_CLOCK_SKEW_SECONDS = 60
# The HMAC key is derived from JWT_SECRET_KEY (core/config.py is protected: no new setting) with
# a fixed label of its own, as the billing return state's is (shopify_billing.py,
# _RETURN_STATE_KEY_LABEL, which says why): a state is never signed with the JWT key itself, and
# no other token of this API is a state. Changing JWT_SECRET_KEY refuses every state on its way.
_KEY_LABEL = b"ActualPrice: Shopify install state key, v1"
# A state is s.<expiry: Unix seconds>.<nonce: 16 random bytes>.<HMAC-SHA256: its leftmost 16
# bytes>, the last two in base64url without padding (22 characters each): 58 characters while an
# expiry has 10 digits (until 2286). A MAC of 128 bits is the shortest RFC 2104 (section 5)
# recommends for this hash.
_NONCE_BYTES = 16
_MAC_BYTES = 16
_STATE = re.compile(re.escape(INSTALL_STATE_PREFIX) + r"([1-9][0-9]{0,11})\.([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{22})")


def _base64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _state_mac(shop: str, expires: str, nonce: str) -> str | None:
    """
    The signature of a state, or None without a JWT_SECRET_KEY. It covers the expiry and the
    nonce as they are written, so each state has a single spelling.
    """
    secret = settings.JWT_SECRET_KEY
    if not secret:
        return None
    key = hmac.new(secret.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()
    message = f"shopify-install\n{shop}\n{expires}\n{nonce}".encode("ascii")
    return _base64url(hmac.new(key, message, hashlib.sha256).digest()[:_MAC_BYTES])


def make_install_state(shop: str, *, now: float | None = None) -> str:
    """
    A new state for `shop`, a shop host (normalize_shop_domain's form), which holds for
    INSTALL_STATE_TTL_SECONDS from `now` (default: the current time).
    """
    expires = str(int(time.time() if now is None else now) + INSTALL_STATE_TTL_SECONDS)
    nonce = _base64url(secrets.token_bytes(_NONCE_BYTES))
    mac = _state_mac(shop, expires, nonce)
    if mac is None:  # core/config.py refuses to start without the key
        raise RuntimeError("JWT_SECRET_KEY is not set: no install state can be signed")
    return f"{INSTALL_STATE_PREFIX}{expires}.{nonce}.{mac}"


def _signed_expiry(state: object, shop: str) -> int | None:
    """When a state that make_install_state made for this `shop`, with the current JWT_SECRET_KEY, expires."""
    if not isinstance(state, str) or not is_shop_host(shop):
        return None
    match = _STATE.fullmatch(state)
    if match is None:
        return None
    expires, nonce, mac = match.groups()
    expected = _state_mac(shop, expires, nonce)
    if expected is None or not hmac.compare_digest(expected.encode("ascii"), mac.encode("ascii")):
        return None
    return int(expires)


def is_install_state_for(state: object, shop: str, *, now: float | None = None) -> bool:
    """
    True if `state` was made by make_install_state for this `shop` (a shop host), with the
    current JWT_SECRET_KEY, and still holds at `now` (default: the current time).

    False for anything else, never an exception: no state, another form or spelling, another
    shop, another key, an expired state, and one whose expiry lies further ahead than a state
    lives.
    """
    expires = _signed_expiry(state, shop)
    current = time.time() if now is None else now
    return expires is not None and current < expires <= current + INSTALL_STATE_TTL_SECONDS + _CLOCK_SKEW_SECONDS


def is_expired_install_state(state: object, shop: str, *, now: float | None = None) -> bool:
    """
    True if `state` was made for this `shop`, with the current JWT_SECRET_KEY, and is only too old: a
    new one from the install routes will hold.
    """
    expires = _signed_expiry(state, shop)
    return expires is not None and expires <= (time.time() if now is None else now)

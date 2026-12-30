"""
Who sent a public request, in the forms the public price-check and prospect-analytics
routes keep of it: a keyed hash, never the address.

The address is the one core.rate_limit.get_client_ip() finds, the same that keys the rest
of the API's rate limits.

FIXED (2026-12-01): the price-check route stored the raw address in
audit_requests.ip_hash, and prospect analytics stored the first 16 hex characters of a
bare SHA-256 of it: there are only 2^32 IPv4 addresses, so a list of every address with
its hash takes minutes to make, and every stored "hash" is an address again. A keyed
hash (HMAC-SHA256) cannot be computed, nor reversed, without the server's key.
"""

import hashlib
import hmac

from core.config import settings
from core.rate_limit import client_network, parse_address

# The hash key is derived from an existing server secret (core/config.py is protected: no
# new setting), JWT_SECRET_KEY, with this fixed label, so the hash is never keyed with the
# JWT key itself. The label holds characters that are not base64url (" ", ":" and ","),
# so it can never be the signing input of a JWT (base64url "." base64url): no token the
# API signs can disclose the hash key. Changing JWT_SECRET_KEY changes every hash.
KEY_LABEL = b"ActualPrice: client address hash key, v1"


def _hash_key() -> bytes:
    return hmac.new(settings.JWT_SECRET_KEY.encode("utf-8"), KEY_LABEL, hashlib.sha256).digest()


def _canonical(address: str) -> str:
    """One spelling per address ("::FFFF:1.2.3.4" is "1.2.3.4"); anything else as it is, without surrounding spaces."""
    parsed = parse_address(address)
    return address.strip() if parsed is None else str(parsed)  # None: a test client's name, for example


def address_hash(address: str) -> str:
    """
    HMAC-SHA256 of the address in its canonical spelling, in hex: 64 characters, the size
    of the ip_hash columns (audit_requests, prospect_audit_events). The same address
    always gives the same hash, as long as JWT_SECRET_KEY is the same.
    """
    message = _canonical(address).encode("utf-8", "surrogatepass")
    return hmac.new(_hash_key(), message, hashlib.sha256).hexdigest()


def client_key(address: str) -> str:
    """
    What a rate limit counts as one client, hashed like address_hash(): an IPv4 address,
    or the /64 an IPv6 address belongs to.
    """
    return address_hash(client_network(address))

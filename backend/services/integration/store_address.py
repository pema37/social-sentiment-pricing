# backend/services/integration/store_address.py
"""
Which store an address names, to tell two spellings of one store from two stores (BUG-621).

A WooCommerce store address is free text. POST /woocommerce/connect stores what the client
sent (WooCommerceConnectRequest lower-cases it and cuts trailing slashes; the form adds
https:// when no scheme is typed), rows stored before 2025-12 hold no scheme at all, and the
WooCommerce client sends requests to the stored address, with https:// in front when it has
no scheme (http:// for localhost: base.BaseEcommerceService.normalize_store_url).

store_address_identity() gives an address's identity: its host in lower case, its port with
the scheme's default dropped, and its path without trailing slashes. The scheme is ignored,
so "shop.example.com", "http://shop.example.com", "https://SHOP.example.com/" and
"https://shop.example.com:443" are one store; "https://shop.example.com/fr" (WordPress in a
sub-directory) and "https://shop.example.com:8443" are other stores. An address without a
scheme has the one the client gives it, so its default port is that scheme's. An address it
cannot read has no identity, and same_store_address() then compares the two texts exactly.

Pure: no I/O, no database, nothing logged.
"""

import re
from typing import NamedTuple

_DEFAULT_PORTS = {"http": 80, "https": 443}
# Printable ASCII without the space, and no backslash (some parsers read it as a slash).
_ADDRESS_CHARACTERS = re.compile(r"[!-\[\]-~]+")
# host or host:port and nothing else: no "user:password@", no empty port. A host is an
# IPv6 literal in brackets or a plain ASCII name (an IDN has to be in its xn-- form).
_AUTHORITY = re.compile(r"(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_.-]+)(?::(?P<port>[0-9]{1,5}))?")


class StoreAddressIdentity(NamedTuple):
    """host: lower case; port: None for the scheme's default; path: "" or "/..." without a trailing slash."""

    host: str
    port: int | None
    path: str


def _scheme_the_client_adds(address: str) -> str:
    """The scheme base.BaseEcommerceService.normalize_store_url puts in front of an address that has none."""
    return "http" if "localhost" in address or "127.0.0.1" in address else "https"


def store_address_identity(store_url: object) -> StoreAddressIdentity | None:
    """The identity of a store address (see the module docstring), or None if it cannot be read."""
    if not isinstance(store_url, str):
        return None
    address = store_url.strip()
    if not address or not _ADDRESS_CHARACTERS.fullmatch(address) or "?" in address or "#" in address:
        return None
    scheme, separator, rest = address.partition("://")
    if separator:
        scheme = scheme.lower()
        if scheme not in _DEFAULT_PORTS:
            return None
    else:
        scheme, rest = _scheme_the_client_adds(address), address
    authority, slash, path = rest.partition("/")
    match = _AUTHORITY.fullmatch(authority)
    if match is None:
        return None
    port = None
    if match["port"] is not None:
        port = int(match["port"])
        if not 0 < port <= 65535:
            return None
        if port == _DEFAULT_PORTS[scheme]:
            port = None
    return StoreAddressIdentity(
        host=match["host"].lower(),
        port=port,
        path=f"/{path}".rstrip("/") if slash else "",
    )


def same_store_address(first: str, second: str) -> bool:
    """True if both addresses name one store: the same identity, or, for an address without one, the same text."""
    if first == second:
        return True
    identity = store_address_identity(first)
    return identity is not None and identity == store_address_identity(second)

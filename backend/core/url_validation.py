# backend/core/url_validation.py
"""
URL validation utilities to prevent SSRF attacks.

Validates that user-supplied URLs point to public internet hosts,
blocking requests to internal/private IPs, cloud metadata endpoints,
and non-HTTP schemes.

FIXED (2026-03-29): AP-034 — Deduplicated validate_webhook_url and
validate_scraping_url. Both were identical implementations (same logic,
same regexes, same return signature). Extracted into a single
validate_external_url(url, context) function. The two named functions
are preserved as thin wrappers for backward compatibility — all existing
callers work unchanged.

FIXED (2026-11-30): the check fails closed. A name that does not resolve, or whose
lookup raises, used to be reported as "not private", and the request went ahead: an
attacker's DNS server could fail the check's lookup on purpose and answer the HTTP
client's own lookup with an internal address. Now any lookup that does not produce
addresses to judge is a refusal. The host is also judged in the one spelling that HTTP
clients send (an internationalised name in its xn-- form, converted exactly as httpx
converts it), and a URL in which urllib and httpx find different hosts is refused.

FIXED (2026-12-01): sizes are checked before anything converts a host name. The idna
package (which httpx uses as well) converts a long label in time quadratic in its length,
on the calling thread: a 15 KB host name held the event loop for 17 s (idna 3.11). A host
too long to be a DNS name in any spelling is now refused unconverted (fits_in_a_host_name).
A lookup that answers more than MAX_HOST_ADDRESSES addresses is refused, and answers are
collected in linear time (de-duplicating them by list membership took seconds for a few
thousand addresses). A URL holding more than MAX_NON_ASCII_IN_URL characters that are not
ASCII is refused before urllib parses it: urllib normalises a non-ASCII host part (NFKC) in
time quadratic in a run of combining marks, and a 16,000-character one took 3 s.

What this module cannot do: the caller's HTTP client resolves the name again when it
connects, and may get another answer. core/safe_fetch.py connects to the very address
that was checked; use it to send requests, and this module only where no request is
sent (checking a URL before it is stored).
"""

import ipaddress
import logging
import re
import socket
from urllib.parse import urlparse

import httpx
import idna

logger = logging.getLogger(__name__)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# Private/reserved IPv4 ranges that should never be targeted
_BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
]

# IPv6 is judged the other way round: public addresses are global unicast (2000::/3) and
# nothing else. Loopback (::1), "this host" (::), unique-local (fc00::/7), link-local
# (fe80::/10), site-local (fec0::/10), multicast (ff00::/8), the deprecated IPv4-compatible
# form (::a.b.c.d), IPv4-translated (::ffff:0:a.b.c.d) and local-use NAT64 (64:ff9b:1::/48)
# all lie outside it.
_IPV6_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")
# Parts of 2000::/3 that are not public hosts either.
_IPV6_SPECIAL_PURPOSE = [
    ipaddress.ip_network("2001::/23"),  # IETF protocol assignments: Teredo (2001::/32), benchmarking, ORCHID
    ipaddress.ip_network("2001:db8::/32"),  # documentation
    ipaddress.ip_network("3fff::/20"),  # documentation
]
# The NAT64 well-known prefix: a gateway forwards 64:ff9b::a.b.c.d to the IPv4 address a.b.c.d.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

# Host names made only of these characters are spelled the same by urllib, by
# getaddrinfo() and by httpx. Anything else is not: httpx percent-encodes a space, and
# getaddrinfo() IDNA-2003-encodes a non-ASCII name where httpx uses IDNA 2008. Such names
# are converted once (see ascii_host) or refused.
_PLAIN_HOST_NAME = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?\.?")
MAX_HOST_NAME_LENGTH = 253  # without a trailing dot (RFC 1035)
MAX_LABEL_LENGTH = 63
# Where the idna package, and so httpx, splits a name into labels: "." and the ideographic,
# full-width and half-width full stops.
_IDNA_DOTS = re.compile("[.\N{IDEOGRAPHIC FULL STOP}\N{FULLWIDTH FULL STOP}\N{HALFWIDTH IDEOGRAPHIC FULL STOP}]")
# How httpx finds the authority of a URL (httpx/_urlparse.py, URL_REGEX): an optional scheme
# and ":", then "//" and everything up to the first "/", "?" or "#".
_HTTPX_AUTHORITY = re.compile(r"(?:(?:[a-zA-Z][a-zA-Z0-9+.-]*)?:)?//([^/?#]*)")
# A lookup answering more distinct addresses than this is refused. Stores answer with a
# handful; a DNS answer sent over TCP can carry thousands, each judged on the event loop.
MAX_HOST_ADDRESSES = 64
# Characters that are not ASCII a URL may hold before anything parses it. urllib's
# urlparse() and urlsplit() normalise the host part of a URL (NFKC) whenever it is not
# ASCII, and NFKC puts a run of combining marks in order with an insertion sort, in time
# quadratic in the run's length: a userinfo of 16,000 marks that stand for two each once
# decomposed (U+0344, U+0F75) took 3 s to validate. A URL as people type it or a browser
# shows it holds a few dozen such characters, a few hundred with a long non-Latin path; at
# this bound, made of the costliest characters there are, one parse takes about 12 ms
# (measured, Python 3.13).
MAX_NON_ASCII_IN_URL = 1024

URL_BLOCKED = "URL points to a private or reserved IP address"
URL_UNRESOLVED = "URL host name could not be resolved"
URL_TOO_MANY_ADDRESSES = "URL host name has too many addresses"
URL_INVALID_HOST = "URL has an invalid hostname"
URL_MALFORMED = "URL is malformed"
URL_READ_DIFFERENTLY = "URL host is read differently by HTTP clients"


class HostLookupError(Exception):
    """
    A host name gave no addresses that can be judged: the lookup failed or raised, or
    answered nothing usable. A refusal, never "not private". The message is fixed.
    """


class TooManyAddressesError(HostLookupError):
    """The lookup answered more than MAX_HOST_ADDRESSES distinct addresses: refused unjudged. The message is fixed."""


def _embedded_ipv4(addr: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address that a packet sent to this IPv6 address is delivered to, if any."""
    if addr.ipv4_mapped is not None:  # ::ffff:a.b.c.d
        return addr.ipv4_mapped
    if addr.sixtofour is not None:  # 6to4, 2002:AABB:CCDD::/48
        return addr.sixtofour
    if addr in _NAT64:
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return None


def _is_blocked_address(addr: IPAddress) -> bool:
    """
    True for an address a request must not be sent to, whichever way it is written.

    An IPv4 address is blocked when it is in _BLOCKED_NETWORKS. An IPv6 address that
    stands for an IPv4 address (IPv4-mapped, 6to4, NAT64) is judged as that IPv4
    address; any other IPv6 address is blocked unless it is a public global unicast
    address.

    A NAT64 gateway may use a prefix of its operator's choosing instead of 64:ff9b::/96.
    Such a prefix cannot be recognised here.
    """
    if addr.version == 6:
        embedded = _embedded_ipv4(addr)
        if embedded is None:
            return addr not in _IPV6_GLOBAL_UNICAST or any(addr in net for net in _IPV6_SPECIAL_PURPOSE)
        addr = embedded
    return any(addr in net for net in _BLOCKED_NETWORKS)


def is_public_address(addr: IPAddress) -> bool:
    """True for an address a request may be sent to (see _is_blocked_address)."""
    return not _is_blocked_address(addr)


def is_plain_host(host: str) -> bool:
    """
    True for an IP literal, or for a host name of lower-case ASCII letters, digits, "-"
    and "_" in dot-separated labels of 1 to 63 characters (at most 253 in all), with at
    most one trailing dot.

    A name like "a..b.example" or one with a 64-character label made getaddrinfo() raise
    UnicodeEncodeError instead of answering: such names are refused before any lookup.
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return True
    if not _PLAIN_HOST_NAME.fullmatch(host):
        return False
    name = host[:-1] if host.endswith(".") else host
    return len(name) <= MAX_HOST_NAME_LENGTH and all(0 < len(label) <= MAX_LABEL_LENGTH for label in name.split("."))


def non_ascii_characters(text: str) -> int:
    """How many characters of `text` are not ASCII. Linear, and at C speed: for checking a URL before urllib parses it."""
    return len(text) - len(text.encode("ascii", "ignore"))


def fits_in_a_host_name(host: str) -> bool:
    """
    False when `host` is too long to be a host name in any spelling: over 254 characters
    (253 and a trailing dot), or a label over 63, with labels split where IDNA splits
    them. Linear, converts nothing.

    Checked before the idna package is handed a name. It converts a label in time
    quadratic in the label's length, on the calling thread (idna 3.11: 7 s for 5,000
    characters, minutes for 20,000), and decoding an "xn--" label of 5,000 characters
    took 2 s. No name with a valid ASCII spelling fails this: a label converted to ASCII
    ("xn--" and its Punycode) is longer than the label it was, and lower-casing never
    shortens one.
    """
    return len(host) <= MAX_HOST_NAME_LENGTH + 1 and all(
        len(label) <= MAX_LABEL_LENGTH for label in _IDNA_DOTS.split(host)
    )


def host_before_conversion(url: str) -> str | None:
    """
    The host httpx reads in `url`, as written there, before httpx converts it; None when
    it reads none that it would convert (no "//" authority, or an IP literal in brackets).
    Linear, converts nothing: for checking the host's size before httpx is handed `url`.

    It follows httpx/_urlparse.py: the authority runs from "//" to the first "/", "?" or
    "#"; the host is what follows the last "@", up to the first ":" unless it starts with
    "[" and holds a "]".
    """
    match = _HTTPX_AUTHORITY.match(url)
    if match is None:
        return None
    host = match.group(1).rpartition("@")[2]
    if host.startswith("[") and "]" in host:
        return None
    return host.partition(":")[0]


def ascii_host(host: str) -> str | None:
    """
    The one spelling of `host` that is looked up, judged and sent, or None if it has none.

    `host` is a host as urllib reports it (urlparse(url).hostname: brackets removed). An
    IP literal is returned unchanged. An ASCII name is lower-cased. A name with non-ASCII
    characters is converted with the idna package exactly as httpx converts it
    (idna.encode of the lower-cased name: IDNA 2008), so "münchen-shop.de" becomes
    "xn--mnchen-shop-thb.de"; a name too long to be a host name is refused before it is
    converted (fits_in_a_host_name), and a name the package rejects has no spelling. The
    result must then be plain (is_plain_host).

    idna is not named in requirements.txt: it is an install requirement of httpx (which
    imports it for the same conversion) and is pinned in requirements-lock.txt.
    """
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return host
    if host.isascii():
        host = host.lower()
    else:
        host = host.lower()
        if not fits_in_a_host_name(host):
            return None
        try:
            host = idna.encode(host).decode("ascii")
        except (idna.IDNAError, UnicodeError, ValueError):
            return None
    return host if is_plain_host(host) else None


def same_host(checked: str, contacted: str) -> bool:
    """The same host, IP literals compared as addresses ("::ffff:1.2.3.4" and "::FFFF:1.2.3.4")."""
    if checked == contacted:
        return True
    try:
        return ipaddress.ip_address(checked) == ipaddress.ip_address(contacted)
    except ValueError:
        return False


def client_host(url: str) -> str | None:
    """
    The host httpx contacts for `url`, in the ASCII form it sends, or None if httpx
    cannot use the URL: it refuses to parse it, or cannot decode its host (httpx decodes
    a host that starts with "xn--" whenever it builds a request without a Host header, and
    raises for one that is no IDNA 2008 name, such as "xn--ls8h.example"). Also None,
    without handing `url` to httpx, when the host httpx would convert is too long to be a
    host name (see fits_in_a_host_name): urllib and httpx can find different hosts in one
    URL, so a short host for urllib says nothing about this one.
    """
    host = host_before_conversion(url)
    if host is not None and not fits_in_a_host_name(host):
        return None
    try:
        parsed = httpx.URL(url)
        _ = parsed.host  # the decoding httpx does when it builds a request
        return parsed.raw_host.decode("ascii")
    except (httpx.InvalidURL, ValueError, UnicodeError):
        return None


def resolve_host(host: str) -> tuple[IPAddress, ...]:
    """
    Every address `host` stands for, each once, in the resolver's order. Blocking
    (getaddrinfo); call it off the event loop.

    `host` is an IP literal (returned as it is, without a lookup) or a name in the
    spelling ascii_host() gives. Raises HostLookupError when the lookup fails or raises
    anything at all (socket.gaierror, UnicodeError for a label getaddrinfo cannot encode,
    ...), when any answer is not an address (the whole lookup is refused, not just that
    answer), or when it answers nothing; TooManyAddressesError (a HostLookupError) when
    it answers more than MAX_HOST_ADDRESSES distinct addresses. Linear in the answers.
    """
    try:
        return (ipaddress.ip_address(host),)
    except ValueError:
        pass
    try:
        answers = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except Exception as exc:  # fail closed, whatever the resolver raised
        raise HostLookupError("the host name could not be resolved") from exc
    addresses: dict[IPAddress, None] = {}  # insertion-ordered: the first of each address
    for _family, _type, _proto, _canonname, sockaddr in answers:
        try:
            address = ipaddress.ip_address(sockaddr[0])
        except (ValueError, TypeError, IndexError) as exc:
            raise HostLookupError("the resolver answered something that is not an address") from exc
        addresses[address] = None
        if len(addresses) > MAX_HOST_ADDRESSES:
            raise TooManyAddressesError("the host name has more addresses than are checked")
    if not addresses:
        raise HostLookupError("the host name has no address")
    return tuple(addresses)


def host_problem(host: str) -> str | None:
    """
    Why no request may be sent to `host`, or None. Blocking (see resolve_host).

    URL_UNRESOLVED when the host gives no addresses to judge; URL_TOO_MANY_ADDRESSES
    when it gives more than MAX_HOST_ADDRESSES; URL_BLOCKED when any one of its addresses
    is not public.
    """
    try:
        addresses = resolve_host(host)
    except TooManyAddressesError:
        return URL_TOO_MANY_ADDRESSES
    except HostLookupError:
        return URL_UNRESOLVED
    if any(_is_blocked_address(addr) for addr in addresses):
        return URL_BLOCKED
    return None


def _is_private_ip(host: str) -> bool:
    """
    True unless `host` (an IP literal or an ASCII host name) is, or resolves only to,
    public addresses. A name that cannot be resolved counts as private: fail closed.
    """
    return host_problem(host) is not None


def validate_external_url(url: str, context: str = "url") -> str | None:
    """
    Validate that a URL is safe to send outbound requests to.

    AP-034: Single implementation shared by webhook and scraping validation.
    Returns None if valid, or an error message string if invalid. Never raises for a
    string, whatever it holds.

    The host is judged in the spelling httpx sends (see ascii_host), only if urllib and
    httpx find the same host in the URL (and httpx can use it), and by every address it
    resolves to. A name that does not resolve is refused (URL_UNRESOLVED), and so is one
    with more than MAX_HOST_ADDRESSES addresses (URL_TOO_MANY_ADDRESSES). A host too long
    to be a host name is refused before anything converts it (URL_INVALID_HOST, or
    URL_MALFORMED when only httpx reads it), and a URL with more than
    MAX_NON_ASCII_IN_URL characters that are not ASCII before anything parses it
    (URL_MALFORMED).

    Args:
        url: The URL to validate.
        context: Human-readable label for error messages ("webhook" or "scraping").
    """
    if not url:
        return "URL is empty"

    if non_ascii_characters(url) > MAX_NON_ASCII_IN_URL:  # urllib would normalise it (see the constant)
        return URL_MALFORMED

    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError:  # urlparse() raises for a malformed bracketed host, e.g. "https://[x]/"
        return URL_MALFORMED

    if parsed.scheme not in ("https", "http"):
        return f"URL scheme '{parsed.scheme}' is not allowed (must be http or https)"

    if not hostname:
        return "URL has no hostname"

    host = ascii_host(hostname)
    if host is None:
        return URL_INVALID_HOST

    contacted = client_host(url)
    if contacted is None:
        return URL_MALFORMED
    if not same_host(host, contacted):
        return URL_READ_DIFFERENTLY

    return host_problem(host)


def validate_webhook_url(url: str) -> str | None:
    """
    Validate a webhook URL is safe to send requests to.

    Returns None if valid, or an error message string if invalid.

    Thin wrapper around validate_external_url — preserved for backward
    compatibility with all existing callers.
    """
    return validate_external_url(url, context="webhook")


def validate_scraping_url(url: str) -> str | None:
    """
    Validate a scraping target URL is safe to fetch.

    Returns None if valid, or an error message string if invalid.

    Thin wrapper around validate_external_url — preserved for backward
    compatibility with all existing callers.
    """
    return validate_external_url(url, context="scraping")

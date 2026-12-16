"""
Tests for core/url_validation.py, the SSRF check behind core/safe_fetch.py and used
directly by the competitor scraper, the webhook / Slack notifiers and the WooCommerce
client.

Whatever a caller supplies, a request must never go to this host, a private
network or a cloud metadata service, and an address has more than one spelling:

  * "::" and "::ffff:0.0.0.0" are "this host", exactly like 0.0.0.0. Connecting
    to them reaches loopback on Linux and macOS.
  * "::ffff:a.b.c.d" (IPv4-mapped IPv6) is routed as the IPv4 address a.b.c.d.
  * 6to4 (2002:AABB:CCDD::) and NAT64 (64:ff9b::a.b.c.d) addresses are delivered,
    on a network that routes them, to the IPv4 address they carry.

The validator used to list a handful of mapped ranges by hand and missed the
rest, so http://[::ffff:0.0.0.0]:8000/ and http://[::]:8000/ passed it and
reached a server bound to loopback. For IPv6 it now works the other way round:
an address is public only if it is global unicast and not set aside for
something else.

No test here resolves a real name: any lookup a test did not arrange fails it.
"""

import gc
import ipaddress
import socket
import time
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import idna
import pytest

from core.url_validation import (
    MAX_HOST_ADDRESSES,
    MAX_NON_ASCII_IN_URL,
    TooManyAddressesError,
    _is_blocked_address,
    _is_private_ip,
    ascii_host,
    client_host,
    fits_in_a_host_name,
    host_before_conversion,
    is_public_address,
    non_ascii_characters,
    resolve_host,
    validate_external_url,
    validate_scraping_url,
    validate_webhook_url,
)

BLOCKED = "URL points to a private or reserved IP address"
UNRESOLVED = "URL host name could not be resolved"
TOO_MANY_ADDRESSES = "URL host name has too many addresses"
INVALID_HOST = "URL has an invalid hostname"
MALFORMED = "URL is malformed"
READ_DIFFERENTLY = "URL host is read differently by HTTP clients"

# 5,000 different CJK ideographs, all valid in IDNA 2008: one label the idna package (3.11,
# pinned in requirements-lock.txt) took about 7 s to convert, its time quadratic in the length.
LONG_LABEL = "".join(chr(0x4E00 + i) for i in range(5000))
UE = "\N{LATIN SMALL LETTER U WITH DIAERESIS}"
IDEOGRAPHIC_FULL_STOP = "\N{IDEOGRAPHIC FULL STOP}"

INTERNAL_IPV4 = [
    "0.0.0.0",  # "this host"
    "0.1.2.3",
    "10.0.0.5",
    "100.64.0.1",  # carrier-grade NAT (also Tailscale, some cloud VPCs)
    "127.0.0.1",
    "127.8.8.8",
    "169.254.169.254",  # cloud metadata service
    "172.16.0.1",
    "172.31.255.254",
    "192.0.0.1",
    "192.0.2.1",  # the three documentation ranges
    "192.168.1.10",
    "198.18.0.1",  # benchmarking range
    "198.51.100.1",
    "203.0.113.1",
    "224.0.0.1",
    "240.0.0.1",
    "255.255.255.255",
]
INTERNAL_IPV6 = [
    "::",  # the unspecified address: "this host", like 0.0.0.0
    "0:0:0:0:0:0:0:0",  # the same, written out
    "::1",
    "0:0:0:0:0:0:0:1",
    "fc00::1",
    "fd00:ec2::254",  # EC2's IPv6 metadata address (unique-local)
    "fe80::1",
    "fe80::1%eth0",  # link-local with a zone
    # everything else that is not global unicast (2000::/3)
    "::2",
    "::127.0.0.1",  # "IPv4-compatible", deprecated: not mapped, so not unwrapped; simply not public
    "::a9fe:a9fe",  # ::169.254.169.254
    "::ffff:0:7f00:1",  # "IPv4-translated" ::ffff:0:127.0.0.1
    "64:ff9b:1::a00:5",  # local-use NAT64
    "100::1",  # discard-only
    "fec0::1",  # site-local, deprecated
    "ff02::1",  # multicast
    "ff0e::1",
    "1fff:ffff::1",  # just below 2000::/3
    "4000::1",  # just above it
    "8000::1",
    "e000::1",
    # global unicast by its first bits, but set aside
    "2001::1",  # Teredo
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "2001:2::1",  # benchmarking
    "2001:10::1",  # ORCHID
    "2001:20::1",
    "2001:1ff:ffff::1",  # the last of 2001::/23
    "2001:db8::1",  # documentation
    "2001:db8:ffff:ffff::1",
    "3fff::1",  # documentation
    "3fff:fff:ffff::1",
    # forms that carry a PUBLIC IPv4 address but are not routed as it: still not public
    "::93.184.216.34",  # IPv4-compatible (deprecated)
    "::ffff:0:5db8:d822",  # IPv4-translated ::ffff:0:93.184.216.34
    "64:ff9b:1::5db8:d822",  # local-use NAT64: the operator's own prefix, its mapping unknown
    "2001:0:5db8:d822::1",  # Teredo, whatever it embeds
]


def sixtofour(ipv4: str) -> str:
    number = int(ipaddress.IPv4Address(ipv4))
    return f"2002:{number >> 16:x}:{number & 0xFFFF:x}::1"


def nat64(ipv4: str) -> str:
    return f"64:ff9b::{ipv4}"


# Every internal IPv4 address again, as IPv4-mapped IPv6, plus other spellings of the same thing.
MAPPED_INTERNAL = [f"::ffff:{address}" for address in INTERNAL_IPV4] + [
    "::ffff:7f00:1",  # ::ffff:127.0.0.1 in hex
    "::ffff:a00:5",  # ::ffff:10.0.0.5
    "0:0:0:0:0:ffff:c0a8:10a",  # ::ffff:192.168.1.10, uncompressed
    "::FFFF:169.254.169.254",
]
# ... and as the 6to4 and NAT64 addresses that carry them.
EMBEDDED_INTERNAL = (
    [sixtofour(address) for address in INTERNAL_IPV4]
    + [nat64(address) for address in INTERNAL_IPV4]
    + ["2002:7f00:1::", "64:ff9b::a00:5", "64:FF9B::7F00:1"]
)
PUBLIC = [
    "93.184.216.34",
    "8.8.8.8",
    "1.1.1.1",
    # the addresses just outside the private ranges
    "9.255.255.255",
    "11.0.0.0",
    "100.63.255.255",
    "100.128.0.0",
    "126.255.255.255",
    "128.0.0.0",
    "172.15.255.255",
    "172.32.0.0",
    "192.167.255.255",
    "192.169.0.0",
    "2606:4700:4700::1111",
    "2001:4860:4860::8888",
    "2a00:1450:4001:81b::200e",
    # the addresses just outside the IPv6 ranges that are set aside
    "2000::1",
    "2001:200::1",
    "2001:db7:ffff:ffff::1",
    "2001:db9::1",
    "3fff:1000::1",
    "3fff:ffff::1",
    # a mapped address is judged as the IPv4 address it stands for: these are public
    "::ffff:93.184.216.34",
    "::ffff:8.8.8.8",
    # and so are 6to4 and NAT64 addresses (a host on an IPv6-only network reaches IPv4 sites through NAT64)
    sixtofour("93.184.216.34"),
    nat64("93.184.216.34"),
    nat64("8.8.8.8"),
    "64:ff9b::808:808",
]
ALL_INTERNAL = INTERNAL_IPV4 + INTERNAL_IPV6 + MAPPED_INTERNAL + EMBEDDED_INTERNAL


def in_url(address: str) -> str:
    """The address as it is written in the host part of a URL."""
    if ":" not in address:
        return address
    return "[" + address.replace("%", "%25") + "]"  # brackets, and a zone's "%" escaped


@contextmanager
def idna_inputs():
    """Every string handed to the idna package (by this module or by httpx) while active, in order."""
    seen: list[str] = []
    encode, decode = idna.encode, idna.decode

    def recording_encode(s, *args, **kwargs):
        seen.append(s)
        return encode(s, *args, **kwargs)

    def recording_decode(s, *args, **kwargs):
        seen.append(s)
        return decode(s, *args, **kwargs)

    with patch("idna.encode", side_effect=recording_encode), patch("idna.decode", side_effect=recording_decode):
        yield seen


def resolving_to(*addresses: str):
    """Patch name resolution so that every name resolves to `addresses`."""

    def getaddrinfo(host, *args, **kwargs):
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 0, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
            for address in addresses
        ]

    return patch("core.url_validation.socket.getaddrinfo", side_effect=getaddrinfo)


@pytest.fixture
def gc_paused():
    """
    For a test that bounds the CPU time of what it runs: the garbage collector does not
    run meanwhile. A full collection of a long test session's objects takes about 0.1 s,
    and one that falls due inside the measured stretch would be counted as the code's work.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


@pytest.fixture(autouse=True)
def no_real_dns():
    """
    A lookup the test did not arrange is a failure, not a query to a real resolver.
    Recorded as well as raised: the validator turns whatever a lookup raises into a refusal.
    """
    unexpected_lookups = []

    def unexpected(host, *args, **kwargs):
        unexpected_lookups.append(host)
        raise AssertionError(f"unexpected DNS lookup of {host!r}")

    with patch("core.url_validation.socket.getaddrinfo", side_effect=unexpected):
        yield
    assert unexpected_lookups == [], f"lookups the test did not arrange: {unexpected_lookups!r}"


# ---------------------------------------------------------------------------
# IP literals
# ---------------------------------------------------------------------------


class TestAddressLiterals:
    @pytest.mark.parametrize("address", ALL_INTERNAL)
    def test_internal_address_is_blocked(self, address):
        assert _is_blocked_address(ipaddress.ip_address(address)) is True
        assert _is_private_ip(address) is True  # and decided without a lookup

    @pytest.mark.parametrize("address", PUBLIC)
    def test_public_address_is_not_blocked(self, address):
        assert _is_blocked_address(ipaddress.ip_address(address)) is False
        assert _is_private_ip(address) is False

    @pytest.mark.parametrize("validate", [validate_external_url, validate_scraping_url, validate_webhook_url])
    @pytest.mark.parametrize("address", ALL_INTERNAL)
    def test_url_to_an_internal_address_is_rejected(self, address, validate):
        assert validate(f"http://{in_url(address)}:8000/internal/admin") == BLOCKED
        assert validate(f"https://{in_url(address)}/") == BLOCKED

    @pytest.mark.parametrize("validate", [validate_external_url, validate_scraping_url, validate_webhook_url])
    @pytest.mark.parametrize("address", PUBLIC)
    def test_url_to_a_public_address_is_accepted(self, address, validate):
        assert validate(f"https://{in_url(address)}/products.json?limit=250") is None
        assert validate(f"http://{in_url(address)}:8080/hook") is None

    @pytest.mark.parametrize(
        "url",
        [
            # the four redirect targets that used to get through or must never get through
            "http://[::ffff:0.0.0.0]:8000/",
            "http://[::]:8000/",
            "http://[::ffff:100.64.0.1]/",
            "http://[::ffff:127.0.0.1]/",
            # credentials and upper case change nothing
            "http://user:pw@[::ffff:10.0.0.5]/",
            "HTTP://[::FFFF:0.0.0.0]/",
            # other IPv6 ways of writing loopback, a private network or the metadata service
            "http://[::127.0.0.1]/",
            "http://[::a9fe:a9fe]/latest/meta-data/",
            "http://[64:ff9b::a00:5]/",
            "http://[2002:7f00:1::]:8000/",
            "http://[::ffff:0:7f00:1]/",
            "http://[fec0::1]/",
            "http://[ff02::1]/",
        ],
    )
    def test_ipv6_spellings_of_internal_addresses_in_urls(self, url):
        assert validate_scraping_url(url) == BLOCKED


# ---------------------------------------------------------------------------
# Host names: judged by every address they resolve to
# ---------------------------------------------------------------------------


class TestResolvedNames:
    @pytest.mark.parametrize("address", ALL_INTERNAL)
    def test_name_resolving_to_an_internal_address_is_blocked(self, address):
        with resolving_to(address):
            assert _is_private_ip("rebound.example") is True
            assert validate_scraping_url("https://rebound.example/products.json") == BLOCKED

    @pytest.mark.parametrize("address", PUBLIC)
    def test_name_resolving_to_a_public_address_is_accepted(self, address):
        with resolving_to(address):
            assert _is_private_ip("shop.example") is False
            assert validate_scraping_url("https://shop.example/products.json") is None

    @pytest.mark.parametrize(
        "addresses",
        [
            ("93.184.216.34", "10.0.0.5"),
            ("10.0.0.5", "93.184.216.34"),
            ("93.184.216.34", "2606:4700:4700::1111", "::ffff:127.0.0.1"),
            ("2606:4700:4700::1111", "::"),
        ],
    )
    def test_one_internal_address_among_several_is_enough_to_block(self, addresses):
        with resolving_to(*addresses):
            assert validate_scraping_url("https://mixed.example/") == BLOCKED

    def test_name_with_only_public_addresses_is_accepted(self):
        with resolving_to("93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8"):
            assert validate_scraping_url("https://shop.example/") is None

    def test_the_name_looked_up_is_the_host_of_the_url(self):
        with resolving_to("93.184.216.34") as getaddrinfo:
            assert validate_scraping_url("HTTPS://user:pw@Shop.Example:8443/products.json?x=1#y") is None

        assert [call.args[0] for call in getaddrinfo.call_args_list] == ["shop.example"]

    def test_name_that_does_not_resolve_is_refused(self):
        """
        Fail closed. This used to be "not private", and the request went ahead: a DNS
        server can fail the check's lookup on purpose and answer the HTTP client's own
        lookup, a moment later, with an internal address.
        """

        def no_such_host(host, *args, **kwargs):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        with patch("core.url_validation.socket.getaddrinfo", side_effect=no_such_host) as getaddrinfo:
            assert _is_private_ip("no-such-host.example") is True
            assert validate_scraping_url("https://no-such-host.example/products.json") == UNRESOLVED

        assert [call.args[0] for call in getaddrinfo.call_args_list] == ["no-such-host.example"] * 2

    @pytest.mark.parametrize(
        "failure",
        [
            socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
            OSError("resolver unavailable"),
            UnicodeError("label empty or too long"),  # what getaddrinfo raises for a name it cannot encode
            ValueError("embedded null character"),
            RuntimeError("whatever else a resolver may raise"),  # fail closed on anything
            [],  # an answer without a single address
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-address", 0))],
            # one answer that is no address spoils the whole lookup, however good the others are
            [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-address", 0)),
            ],
        ],
    )
    @pytest.mark.parametrize("validate", [validate_external_url, validate_scraping_url, validate_webhook_url])
    def test_a_lookup_that_fails_or_raises_is_a_refusal_never_an_exception(self, failure, validate):
        def lookup(host, *args, **kwargs):
            if isinstance(failure, Exception):
                raise failure
            return failure

        with patch("core.url_validation.socket.getaddrinfo", side_effect=lookup):
            assert validate("https://shop.example/hook") == UNRESOLVED
            assert _is_private_ip("shop.example") is True

    def test_resolve_host_gives_every_address_once(self):
        with resolving_to("93.184.216.34", "2606:4700:4700::1111", "93.184.216.34"):
            assert resolve_host("shop.example") == (
                ipaddress.ip_address("93.184.216.34"),
                ipaddress.ip_address("2606:4700:4700::1111"),
            )
        assert resolve_host("10.0.0.5") == (ipaddress.ip_address("10.0.0.5"),)  # a literal: no lookup

    def test_as_many_addresses_as_are_checked_are_all_judged(self):
        """MAX_HOST_ADDRESSES distinct addresses, each answered twice: all kept, once each, in order."""
        addresses = [f"93.184.{i}.34" for i in range(MAX_HOST_ADDRESSES)]
        with resolving_to(*addresses, *addresses):
            assert resolve_host("shop.example") == tuple(ipaddress.ip_address(a) for a in addresses)
            assert validate_scraping_url("https://shop.example/") is None
        with resolving_to(*addresses[:-1], "10.0.0.5", *addresses[:-1]):  # the last one checked is internal
            assert validate_scraping_url("https://shop.example/") == BLOCKED

    @pytest.mark.usefixtures("gc_paused")
    def test_a_name_with_more_addresses_than_are_checked_is_refused_at_once(self):
        """
        A DNS answer sent over TCP can carry thousands of addresses. Collecting them used to
        take time quadratic in their number (6 s for 8,000), and each was then judged on the
        event loop: now the lookup is refused as soon as there are too many.
        """
        answer = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"{20 + i // 65536}.{i // 256 % 256}.{i % 256}.1", 0))
            for i in range(8000)
        ]
        with patch("core.url_validation.socket.getaddrinfo", return_value=answer):
            started = time.thread_time()
            with pytest.raises(TooManyAddressesError):
                resolve_host("many.example")
            assert validate_webhook_url("https://many.example/hook") == TOO_MANY_ADDRESSES
            assert time.thread_time() - started < 0.05
            assert _is_private_ip("many.example") is True
        one_too_many = answer[: MAX_HOST_ADDRESSES + 1]
        with patch("core.url_validation.socket.getaddrinfo", return_value=one_too_many):
            assert validate_webhook_url("https://many.example/hook") == TOO_MANY_ADDRESSES

    @pytest.mark.parametrize("address", PUBLIC)
    def test_public_addresses_are_public(self, address):
        assert is_public_address(ipaddress.ip_address(address)) is True

    @pytest.mark.parametrize("address", ALL_INTERNAL)
    def test_internal_addresses_are_not(self, address):
        assert is_public_address(ipaddress.ip_address(address)) is False


# ---------------------------------------------------------------------------
# Host names: one spelling, for the check and for the request
# ---------------------------------------------------------------------------


class TestHostSpelling:
    @pytest.mark.parametrize(
        "url",
        [
            # getaddrinfo() raised UnicodeEncodeError for these instead of answering, so the
            # webhook, Slack and scraper callers got an exception instead of a verdict.
            "http://a..b.example/",
            "http://" + "a" * 64 + ".example/",
            "https://x.example../",
            "http://.example/",
            # no ASCII spelling the request would use as well
            "http://a b.example/",
            "http://a%20b.example/",
            "http://sho\x1bp.example/",
            "http://\uff53hop.example/",  # full-width "s": the idna package refuses it, and so does httpx
            "http://sho\u200bp.example/",  # zero-width space
            "http://" + "a." * 127 + "example/",  # 261 characters: a name has at most 253
        ],
    )
    @pytest.mark.parametrize("validate", [validate_external_url, validate_scraping_url, validate_webhook_url])
    def test_host_name_without_a_plain_spelling_is_refused_before_any_lookup(self, url, validate):
        assert validate(url) == INVALID_HOST  # the autouse fixture fails any lookup

    @pytest.mark.parametrize(
        ("url", "looked_up"),
        [
            ("https://m\u00fcnchen-shop.de/hook", "xn--mnchen-shop-thb.de"),
            ("https://M\u00dcNCHEN-shop.de/hook", "xn--mnchen-shop-thb.de"),
            # IDNA 2008, as httpx: getaddrinfo's own IDNA 2003 would have looked up "fass.example"
            ("https://fa\u00df.example/hook", "xn--fa-hia.example"),
            ("https://xn--fa-hia.example/hook", "xn--fa-hia.example"),
            ("https://shop.example\u3002/hook", "shop.example."),  # an ideographic full stop is a dot to IDNA
        ],
    )
    def test_an_internationalised_name_is_judged_in_the_spelling_that_is_sent(self, url, looked_up):
        with resolving_to("93.184.216.34") as getaddrinfo:
            assert validate_webhook_url(url) is None

        assert [call.args[0] for call in getaddrinfo.call_args_list] == [looked_up]
        assert ascii_host(url.split("/")[2].lower()) == looked_up

    def test_the_spelling_judged_is_the_one_httpx_requests(self):
        import httpx

        for host in ("m\u00fcnchen-shop.de", "fa\u00df.example", "b\u00fccher.example", "\u65e5\u672c.example"):
            assert ascii_host(host) == httpx.URL(f"https://{host}/").raw_host.decode("ascii")

    @pytest.mark.parametrize(
        "url",
        [
            # urllib (before the 2025 fix) reads host "v1.x" here, httpx "127.0.0.1%5Bv1.x%5D.attacker.example"
            "http://127.0.0.1[v1.x].attacker.example/",
            "http://127.0.0.1[v1.x].attacker.example:8000/x",
        ],
    )
    def test_url_whose_host_urllib_and_httpx_read_differently_is_refused(self, url):
        # READ_DIFFERENTLY where urlsplit() takes the bracket for the host; MALFORMED where it refuses the URL.
        assert validate_scraping_url(url) in (READ_DIFFERENTLY, MALFORMED)

    def test_url_httpx_cannot_parse_is_refused(self):
        assert validate_webhook_url("http://shop.example:abc/") == MALFORMED

    @pytest.mark.parametrize(
        "url",
        [
            "https://xn--ls8h.example/hook",  # U+1F4A9: no IDNA 2008 name
            "https://xn--n3h.example/hook",  # U+2603, an IDNA 2003 name only
            "https://xn--zzzz.example/hook",  # no Punycode at all
        ],
    )
    def test_url_whose_host_httpx_cannot_decode_is_refused(self, url):
        """httpx decodes a host starting with "xn--" to build any request, and raises for these: it cannot send one."""
        with pytest.raises(UnicodeError):
            httpx.Request("GET", url)
        assert validate_webhook_url(url) == MALFORMED  # the autouse fixture fails any lookup

    # The idna package converts a label in time quadratic in its length (3.11, the release
    # requirements-lock.txt pins: 7 s for 5,000 characters, minutes for 20,000), and httpx
    # hands it every non-ASCII host it reads. A host too long to be a name in any spelling
    # (over 254 characters, or a label over 63) is refused before anything converts it.

    @pytest.mark.parametrize(
        "url",
        [
            f"https://{LONG_LABEL}.example/hook",  # one label of 5,000 characters
            f"https://user:pw@{LONG_LABEL}.example:8443/hook",
            "https://" + ".".join([UE * 30] * 9) + ".example/hook",  # 286 characters, in labels of 30
            "https://" + UE + "a" * 63 + ".example/hook",  # one label of 64 characters
            # urllib finds the host "v1.x" in this one, and httpx the long host after the brackets
            f"https://a[v1.x]{LONG_LABEL}.example/hook",
        ],
    )
    @pytest.mark.parametrize("validate", [validate_external_url, validate_scraping_url, validate_webhook_url])
    @pytest.mark.usefixtures("gc_paused")
    def test_a_host_too_long_to_be_a_name_is_refused_without_being_converted(self, url, validate):
        with idna_inputs() as converted:
            started = time.thread_time()
            assert validate(url) in (INVALID_HOST, MALFORMED)
            assert time.thread_time() - started < 0.5
        assert converted == []

    def test_neither_spelling_is_converted_when_the_host_is_too_long(self):
        with idna_inputs() as converted:
            assert ascii_host(LONG_LABEL + ".example") is None
            assert ascii_host(UE + "a" * 63 + ".example") is None
            assert client_host(f"https://{LONG_LABEL}.example/") is None
            assert client_host(f"https://a[v1.x]{LONG_LABEL}.example/") is None
        assert converted == []

    def test_an_internationalised_name_near_the_limits_is_still_converted(self):
        label = UE + "a" * 50  # 51 characters; 58 in its ASCII spelling
        name = ".".join([label] * 4) + ".example"  # 215 characters; 243 in its ASCII spelling
        spelling = idna.encode(name).decode("ascii")
        assert max(len(part) for part in spelling.split(".")) == 58

        with resolving_to("93.184.216.34") as getaddrinfo:
            assert validate_webhook_url(f"https://{name}/hook") is None
        assert [call.args[0] for call in getaddrinfo.call_args_list] == [spelling]
        assert client_host(f"https://{name.upper()}/hook") == spelling

    @pytest.mark.parametrize(
        ("host", "fits"),
        [
            ("shop.example", True),
            ("a" * 63 + ".example", True),
            ("a" * 64 + ".example", False),
            ("a." * 126 + "a", True),  # 253 characters
            ("a." * 127, True),  # 254: 253 and a trailing dot
            ("a." * 127 + "a", False),  # 255
            ("a" * 63 + IDEOGRAPHIC_FULL_STOP + "a" * 63, True),  # IDNA splits labels there too
            ("a" * 127, False),
            (LONG_LABEL, False),
            ("", True),
        ],
    )
    def test_what_fits_in_a_host_name(self, host, fits):
        assert fits_in_a_host_name(host) is fits

    @pytest.mark.parametrize(
        ("url", "host"),
        [
            ("https://Shop.Example/x", "Shop.Example"),
            ("https://user:pw@shop.example:8443/x?y#z", "shop.example"),
            ("https://a@b@shop.example/", "shop.example"),  # after the last "@"
            ("//shop.example/x", "shop.example"),  # scheme-relative
            ("x-y.z+w://shop.example", "shop.example"),
            ("://shop.example/", "shop.example"),  # httpx reads an empty scheme here
            ("https://shop.example?x=//other.example", "shop.example"),
            ("https://[::1]:8080/", None),  # in brackets: an IP literal, never converted
            ("https://[v1.x]/", None),
            ("https://[shop.example/", "[shop.example"),  # no closing bracket: httpx reads it as a name
            ("https://a[v1.x]b.example/", "a[v1.x]b.example"),
            ("/products.json", None),
            ("?page=2", None),
            ("https:shop.example/x", None),  # no "//", no authority
            ("1https://shop.example/", None),  # no scheme either: "1https:" is part of a path
            ("https://", ""),
        ],
    )
    def test_the_host_is_read_where_httpx_reads_it(self, url, host):
        assert host_before_conversion(url) == host

    @pytest.mark.parametrize(
        "url",
        [
            "https://Shop.Example/x",
            "https://user:pw@shop.example:8443/x?y#z",
            "https://a@b@shop.example/",
            "//shop.example/x",
            "://shop.example/",
            "HTTP://WWW.Shop.example:80",
            "https://M" + UE.upper() + "NCHEN-shop.de/",
        ],
    )
    def test_that_host_is_the_one_httpx_contacts(self, url):
        host = host_before_conversion(url).lower()
        spelling = host if host.isascii() else idna.encode(host).decode("ascii")
        assert spelling == httpx.URL(url).raw_host.decode("ascii")


# ---------------------------------------------------------------------------
# Anything that is not an http(s) URL with a host
# ---------------------------------------------------------------------------


class TestUrlShape:
    @pytest.mark.parametrize("validate", [validate_external_url, validate_scraping_url, validate_webhook_url])
    @pytest.mark.parametrize(
        ("url", "problem"),
        [
            ("", "URL is empty"),
            ("ftp://93.184.216.34/file", "URL scheme 'ftp' is not allowed (must be http or https)"),
            ("file:///etc/passwd", "URL scheme 'file' is not allowed (must be http or https)"),
            ("gopher://93.184.216.34:70/", "URL scheme 'gopher' is not allowed (must be http or https)"),
            ("//93.184.216.34/products.json", "URL scheme '' is not allowed (must be http or https)"),
            ("93.184.216.34/products.json", "URL scheme '' is not allowed (must be http or https)"),
            ("http://", "URL has no hostname"),
            ("https:///products.json", "URL has no hostname"),
            ("http://:8000/", "URL has no hostname"),
            # urlparse() raises ValueError for these: the caller is promised a reason, not an exception
            ("http://[::1", "URL is malformed"),
            ("https://[", "URL is malformed"),
            ("http://]/", "URL is malformed"),
        ],
    )
    def test_url_that_cannot_be_fetched_is_rejected_with_a_reason(self, url, problem, validate):
        assert validate(url) == problem


# ---------------------------------------------------------------------------
# URLs that are not ASCII: counted before urllib parses them
# ---------------------------------------------------------------------------
#
# urlparse() normalises the host part of a URL (NFKC) whenever it is not ASCII, and NFKC
# puts a run of combining marks in order with an insertion sort, in time quadratic in the
# run: a URL whose userinfo was 16,000 marks that stand for two each took 3 s to validate.


def costly_marks(count: int) -> str:
    """`count` characters, none of them ASCII, that cost NFKC the most there is (U+0344 and U+0F75: two marks each)."""
    first = 3 * count // 7
    return "\N{COMBINING GREEK DIALYTIKA TONOS}" * first + "\N{TIBETAN VOWEL SIGN UU}" * (count - first)


class TestUrlsThatAreNotAscii:
    @pytest.mark.parametrize("validate", [validate_external_url, validate_scraping_url, validate_webhook_url])
    @pytest.mark.usefixtures("gc_paused")
    def test_a_url_with_more_than_any_url_holds_is_refused_before_it_is_parsed(self, validate):
        url = f"https://a{costly_marks(16_000)}@hooks.example/x"

        started = time.thread_time()
        problem = validate(url)  # the autouse fixture fails any lookup
        spent = time.thread_time() - started

        assert problem == MALFORMED
        assert spent < 0.1  # 3 s before

    def test_a_url_at_the_bound_is_judged_and_one_character_more_is_refused(self):
        path = ("商品カテゴリ" * 200)[:MAX_NON_ASCII_IN_URL]

        with resolving_to("93.184.216.34") as getaddrinfo:
            assert validate_scraping_url(f"https://shop.example/{path}") is None
            assert validate_scraping_url(f"https://shop.example/{path}商") == MALFORMED

        assert [call.args[0] for call in getaddrinfo.call_args_list] == ["shop.example"]

    def test_the_bound_is_the_one_whose_cost_was_measured(self):
        """About 12 ms a parse at this bound, of the costliest characters; a merchant's non-Latin URL fits several times over."""
        assert MAX_NON_ASCII_IN_URL == 1024

    @pytest.mark.usefixtures("gc_paused")
    def test_the_costliest_url_at_the_bound_is_judged_at_little_cost(self):
        with resolving_to("93.184.216.34"):
            started = time.thread_time()
            assert validate_webhook_url(f"https://a{costly_marks(MAX_NON_ASCII_IN_URL)}@hooks.example/x") is None
            assert time.thread_time() - started < 0.1  # about 12 ms

    def test_internationalised_urls_are_judged_as_before(self):
        with resolving_to("93.184.216.34") as getaddrinfo:
            assert validate_webhook_url(f"https://m{UE}nchen-shop.de/{UE}ber-uns?q=größe") is None
            assert validate_scraping_url("https://日本.example/商品/カテゴリ") is None

        assert [call.args[0] for call in getaddrinfo.call_args_list] == ["xn--mnchen-shop-thb.de", "xn--wgv71a.example"]

    @pytest.mark.parametrize(
        ("text", "count"),
        [
            ("", 0),
            ("https://shop.example/products.json?limit=250", 0),
            (f"https://m{UE}nchen-shop.de/", 1),
            ("\ud800x\U0001f680", 2),  # a lone surrogate counts, and so does a character outside the BMP
            ("\N{COMBINING GREEK DIALYTIKA TONOS}" * 5 + "\x7f", 5),
        ],
    )
    def test_characters_that_are_not_ascii_are_counted(self, text, count):
        assert non_ascii_characters(text) == count

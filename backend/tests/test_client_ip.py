"""
core.rate_limit.get_client_ip and get_client_key: whom the rate limits count.

On Railway the visitor's address is in X-Real-IP, which the edge writes itself. FROM_RAILWAY has the
form of what an app behind that edge got on 2026-12-29 from a visitor that had made up a value for
each of these headers: X-Real-IP and X-Forwarded-For were the edge's own, the others the visitor's.
"""

import pytest
from starlette.requests import Request

from core.rate_limit import get_client_ip, get_client_key

VISITOR = "203.0.113.7"
MADE_UP = "198.51.100.1"
EDGE = "100.64.0.3"  # an address Railway's edge has connected from
FROM_RAILWAY = [
    ("X-Real-Ip", VISITOR),
    ("X-Forwarded-For", f"{VISITOR}, 152.233.40.1"),  # the last entry: a proxy of Railway's
    ("Forwarded", f"for={MADE_UP}"),
    ("X_Real_IP", MADE_UP),
    ("X-Real_IP", MADE_UP),
    ("CF-Connecting-IP", MADE_UP),
    ("True-Client-IP", MADE_UP),
    ("X-Client-IP", MADE_UP),
]


def request_from(peer: str | None, *headers: tuple[str, str]) -> Request:
    raw = [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers]
    client = None if peer is None else (peer, 51000)
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "client": client})


def test_behind_railways_edge_the_visitor_is_counted():
    assert get_client_ip(request_from(EDGE, *FROM_RAILWAY)) == VISITOR


@pytest.mark.parametrize("peer", ["10.213.4.5", "152.233.40.1", "fd12:3456::3", "127.0.0.1", None])
def test_whatever_address_the_edge_connects_from(peer):
    """Railway promises no range for it. A rule for the peer would one day count its proxy again."""
    assert get_client_ip(request_from(peer, *FROM_RAILWAY)) == VISITOR


@pytest.mark.parametrize(
    "values",
    [
        (),
        ("",),
        ("unknown",),
        (f"{MADE_UP}, {VISITOR}",),
        (f"{VISITOR}:443",),
        (MADE_UP, VISITOR),  # which of them the proxy wrote, nobody can tell
    ],
)
def test_without_one_address_in_the_header_the_peer_is_counted(values):
    others = [header for header in FROM_RAILWAY if header[0] != "X-Real-Ip"]
    assert get_client_ip(request_from(EDGE, *others, *(("X-Real-IP", value) for value in values))) == EDGE


@pytest.mark.parametrize(
    ("written", "address"),
    [
        (f" {VISITOR} ", VISITOR),
        (f"::FFFF:{VISITOR}", VISITOR),
        ("2001:DB8:1:2:0:0:0:7", "2001:db8:1:2::7"),
    ],
)
def test_an_address_has_one_spelling(written, address):
    assert get_client_ip(request_from(EDGE, ("X-Real-IP", written))) == address


def test_an_ipv6_visitor_is_counted_by_its_64():
    """It may use every address of the /64: counted by address, each request could be a new visitor."""
    keys = {
        address: get_client_key(request_from(EDGE, ("X-Real-IP", address)))
        for address in ("2001:db8:1:2::1", "2001:db8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:3::1", VISITOR)
    }

    assert keys == {
        "2001:db8:1:2::1": "2001:db8:1:2::/64",
        "2001:db8:1:2:ffff:ffff:ffff:ffff": "2001:db8:1:2::/64",
        "2001:db8:1:3::1": "2001:db8:1:3::/64",
        VISITOR: VISITOR,
    }


def test_all_cloudflare_workers_are_one_visitor():
    """
    From Cloudflare's network Railway's edge copies CF-Connecting-IP to X-Real-IP, and a Worker
    writes there what it likes. Cloudflare adds CF-Worker, the name of the Worker's zone.
    """
    keys = {
        get_client_key(request_from(EDGE, ("X-Real-IP", written), ("CF-Connecting-IP", written), ("CF-Worker", zone)))
        for written in (VISITOR, "2001:db8:1:2::1")
        for zone in ("one.example", "two.example")
    }

    assert keys == {"cloudflare-workers"}


def test_a_peer_without_an_address_is_counted_by_its_name():
    assert get_client_key(request_from("testclient")) == "testclient"

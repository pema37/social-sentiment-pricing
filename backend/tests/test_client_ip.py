"""
core.rate_limit.get_client_ip: the address every rate limit counts. The rightmost
X-Forwarded-For entry is the one the proxy in front of the API appends; entries to its
left are whatever the client sent.
"""

import pytest
from starlette.requests import Request

from core.rate_limit import get_client_ip

PEER = "192.0.2.10"
CLIENT = "203.0.113.7"  # what the proxy appends
SPOOFED = "198.51.100.1"  # what a client writes itself


def request_with(*fields: str) -> Request:
    headers = [(b"x-forwarded-for", field.encode("latin-1")) for field in fields]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "client": (PEER, 51000)})


def test_the_rightmost_entry_is_the_client():
    assert get_client_ip(request_with(f"{SPOOFED}, {CLIENT}")) == CLIENT


def test_a_field_the_client_sent_ahead_of_the_proxys_own_does_not_choose_the_key():
    """A proxy may add a field of its own rather than append to the client's: only the first field was read."""
    assert get_client_ip(request_with(SPOOFED, CLIENT)) == CLIENT


def test_several_fields_are_one_list_in_order():
    assert get_client_ip(request_with(f"{SPOOFED}, 198.51.100.2", f"198.51.100.3, {CLIENT}")) == CLIENT


@pytest.mark.parametrize("fields", [(CLIENT, " , "), (CLIENT, ""), (f"{CLIENT},",)])
def test_empty_entries_are_not_clients(fields):
    assert get_client_ip(request_with(*fields)) == CLIENT


@pytest.mark.parametrize("fields", [(), ("",), (" , ",)])
def test_without_an_entry_the_peer_is_the_client(fields):
    assert get_client_ip(request_with(*fields)) == PEER

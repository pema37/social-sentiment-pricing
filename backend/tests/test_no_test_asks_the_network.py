"""
What tests/conftest.py makes of a question to another machine: it is refused, as by a network that is down, and noted,
so that the test fails at its end. Each test here takes its notes out of the list again.
"""

import asyncio
import socket

import pytest

ELSEWHERE = "192.0.2.1"  # an address kept for examples: no machine has it


def test_no_name_is_looked_up(asked_the_network):
    for name in ("shop.example", b"shop.example", "localhost.shop.example"):
        with pytest.raises(socket.gaierror):
            socket.getaddrinfo(name, 443)

    assert asked_the_network == ["shop.example", "shop.example", "localhost.shop.example"]
    asked_the_network.clear()


@pytest.mark.parametrize(
    "ask",
    [
        lambda sock: sock.connect((ELSEWHERE, 443)),
        lambda sock: sock.connect_ex((ELSEWHERE, 443)),
        lambda sock: sock.sendto(b"?", (ELSEWHERE, 53)),
        lambda sock: sock.sendto(b"?", 0, (ELSEWHERE, 53)),
    ],
    ids=["connect", "connect_ex", "sendto", "sendto with flags"],
)
def test_no_other_machine_is_asked(asked_the_network, ask):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, pytest.raises(ConnectionRefusedError):
        ask(sock)

    assert asked_the_network == [ELSEWHERE]
    asked_the_network.clear()


async def test_nor_by_asyncio(asked_the_network):
    """httpx and the database driver connect this way."""
    for host in ("shop.example", ELSEWHERE):
        with pytest.raises(OSError):
            await asyncio.open_connection(host, 443)

    assert asked_the_network == ["shop.example", ELSEWHERE]
    asked_the_network.clear()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "127.1"])
async def test_this_machine_can_be_asked(host):
    async def answer(_reader, writer):
        writer.write(b"here")
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    async with server:
        reader, writer = await asyncio.open_connection(host, server.sockets[0].getsockname()[1])
        assert await reader.read() == b"here"
        writer.close()

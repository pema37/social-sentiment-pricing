"""
BUG-1094: a WebSocket leaves the manager's lists however its connection ends.

The three routes took a connection off the lists only on WebSocketDisconnect. A message that is
JSON but not an object raised AttributeError and a binary frame KeyError: the connection broke,
the error was reported, and the dead connection stayed on the lists until a heartbeat or a
broadcast found it. Now what is not a JSON object is answered with the error that broken JSON
already got, and the clean-up runs in any case.

The real routes and the real manager, driven by Starlette's TestClient.
"""

import importlib
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

PATHS = ["/api/v1/ws/prices", "/api/v1/ws/alerts", "/api/v1/ws/sentiment/prod-1"]


@pytest.fixture(scope="module")
def routes(real_application_modules):
    return importlib.import_module("api.v1.routes.websockets")


@pytest.fixture
def client(routes):
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    with TestClient(app, base_url="https://api.actualprice.test") as test_client:
        yield test_client


@pytest.fixture
def listed(routes):
    """How many connections of a user the manager keeps."""

    def count(user_id: str) -> int:
        lists = [*routes.manager.active_connections.values(), *routes.manager.sentiment_connections.values()]
        return sum(len(users.get(user_id, [])) for users in lists)

    return count


@pytest.fixture
def connect(client):
    user_id = str(uuid4())
    token = importlib.import_module("core.security").create_access_token({"sub": user_id})

    def open_socket(path: str):
        # A token in the address needs no Origin
        return client.websocket_connect(f"{path}?token={token}", headers=httpx.Headers())

    open_socket.user_id = user_id
    return open_socket


def greeted(socket, path: str) -> None:
    if "sentiment" in path:
        assert socket.receive_json()["type"] == "connected"


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "text",
    ["[]", '["ping"]', "1", "null", "true", '"ping"', "{", "", "[" * 200_000],
    ids=lambda text: text[:8] or "empty",
)
async def test_what_is_not_an_object_is_answered_and_the_connection_goes_on(connect, listed, path, text):
    with connect(path) as socket:
        greeted(socket, path)

        socket.send_text(text)
        assert socket.receive_json() == {"error": "Invalid JSON"}

        socket.send_text(json.dumps({"type": "ping"}))
        assert socket.receive_json() == {"type": "pong"}
        assert listed(connect.user_id) == 1
    assert listed(connect.user_id) == 0


@pytest.mark.parametrize("path", PATHS)
async def test_a_connection_that_ends_with_an_error_leaves_the_lists(connect, listed, path):
    with pytest.raises(KeyError), connect(path) as socket:
        greeted(socket, path)
        assert listed(connect.user_id) == 1
        socket.send_bytes(b"\x00")  # the routes read text only
        socket.receive_json()

    assert listed(connect.user_id) == 0

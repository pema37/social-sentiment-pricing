"""
A page of another site cannot open the merchant's WebSockets with the merchant's session.

CORS does not apply to WebSockets, and the session cookie (ssp_access_token) is SameSite=None
because the frontend calls this API from another site. So a page of any site could open
/api/v1/ws/prices or /ws/alerts in a signed-in merchant's browser: the browser sends the
cookie with the handshake, and the page reads the merchant's live prices and alerts (the
security verifier's r3_ws.py: Origin https://evil.example and null both got 'subscribed').

Now a handshake authenticated by the cookie is closed with 1008 unless every Origin header is
one of the frontend origins: core.deps.origins_are_allowed, the rule the HTTP routes apply.
A token in the query string (?token=, the Shopify embedded flow) is not a cookie: a page can
only send a token it already holds, so those handshakes are accepted as before. The code reads
no other credential (no Authorization header).

The real route modules (api/v1/routes/websockets.py and the visual-pricing WebSocket), mounted
where main.py mounts them, driven by Starlette's TestClient. Nothing leaves the process: the
visual-pricing socket is sent a request it refuses before any analysis starts.
"""

import importlib
import json
from uuid import uuid4

import pytest
from fastapi import FastAPI, WebSocket
from starlette.testclient import TestClient, httpx  # the client's own: httpx2
from starlette.websockets import WebSocketDisconnect

FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL
LOCAL_FRONTEND = "http://localhost:3000"
ATTACKER_SITE = "https://evil.example"

PRICES = "/api/v1/ws/prices"
ALERTS = "/api/v1/ws/alerts"
SENTIMENT = "/api/v1/ws/sentiment/prod-1"
ANALYZE = "/api/v1/visual-pricing/ws/analyze"
SOCKETS = [
    pytest.param(PRICES, id="prices"),
    pytest.param(ALERTS, id="alerts"),
    pytest.param(SENTIMENT, id="sentiment"),
    pytest.param(ANALYZE, id="visual-pricing"),
]

# Origins a browser may send that are not the frontend's: another site, a sandboxed frame
# or a redirect ("null"), an empty value, and look-alikes that a prefix, suffix or case-blind
# comparison would let through (the list test_login_csrf.py uses for the HTTP routes).
OTHER_ORIGINS = [
    pytest.param([ATTACKER_SITE], id="another-site"),
    pytest.param(["null"], id="null"),
    pytest.param([""], id="empty"),
    pytest.param([f"{FRONTEND}.evil.example"], id="frontend-as-prefix"),
    pytest.param([f"https://evil.example/{FRONTEND}"], id="frontend-in-path"),
    pytest.param(["https://evil-app.actualprice.test"], id="other-subdomain"),
    pytest.param(["http://app.actualprice.test"], id="other-scheme"),
    pytest.param([f"{FRONTEND}:8443"], id="other-port"),
    pytest.param([f"{FRONTEND}/"], id="trailing-slash"),
    pytest.param(["HTTPS://APP.ACTUALPRICE.TEST"], id="other-case"),
    pytest.param([FRONTEND, ATTACKER_SITE], id="two-headers-foreign-last"),
    pytest.param([ATTACKER_SITE, FRONTEND], id="two-headers-foreign-first"),
]


@pytest.fixture(scope="module")
def socket_routes(real_application_modules):
    """The two route modules, imported the way main.py imports them (visual_pricing uses websockets')."""
    return (
        importlib.import_module("api.v1.routes.websockets"),
        importlib.import_module("api.v1.routes.visual_pricing"),
    )


@pytest.fixture
def client(socket_routes, settings, monkeypatch):
    monkeypatch.setattr(settings, "CORS_ORIGINS", f"{FRONTEND},{LOCAL_FRONTEND}")
    websockets, visual_pricing = socket_routes
    app = FastAPI()
    app.include_router(websockets.router, prefix="/api/v1")
    app.include_router(visual_pricing.router, prefix="/api/v1")

    @app.websocket("/echo-origins")
    async def echo_origins(websocket: WebSocket):
        """Test-only: the Origin headers a handshake arrives with, as the routes see them."""
        await websocket.accept()
        await websocket.send_json(websocket.headers.getlist("origin"))
        await websocket.close()

    with TestClient(app, base_url="https://api.actualprice.test") as test_client:
        yield test_client


@pytest.fixture
def manager(socket_routes):
    return importlib.import_module("core.websocket").manager


def session_of(user_id: str) -> str:
    return importlib.import_module("core.security").create_access_token({"sub": user_id})


def handshake(cookie: str | None = None, origins: list[str] | None = None) -> httpx.Headers:
    """The handshake's headers; httpx.Headers keeps a repeated Origin header as two headers."""
    headers = [("Origin", origin) for origin in origins or []]
    if cookie is not None:
        headers.append(("Cookie", f"ssp_access_token={cookie}"))
    return httpx.Headers(headers)


def connected(socket, path: str) -> dict:
    """What an accepted socket answers first: subscribe on the channels, a refused request on analyze."""
    if path == SENTIMENT:
        return socket.receive_json()
    if path == ANALYZE:
        socket.send_text(json.dumps({}))  # refused before any analysis: no image
        return socket.receive_json()
    socket.send_text(json.dumps({"type": "subscribe"}))
    return socket.receive_json()


FIRST_ANSWER = {
    PRICES: {"type": "subscribed", "channel": "prices", "message": "Subscribed to price updates"},
    ALERTS: {"type": "subscribed", "channel": "alerts", "message": "Subscribed to alert notifications"},
    SENTIMENT: {
        "type": "connected",
        "channel": "sentiment",
        "product_id": "prod-1",
        "message": "Subscribed to sentiment updates for product prod-1",
    },
    ANALYZE: {"error": "image_base64 is required"},
}


def registered(manager, user_id: str) -> int:
    channels = [*manager.active_connections.values(), *manager.sentiment_connections.values()]
    return sum(len(users.get(user_id, [])) for users in channels)


def test_two_origin_headers_reach_the_routes_as_two(client):
    """So that the two-header cases below test the rule, not a merge done by the test client."""
    with client.websocket_connect("/echo-origins", headers=handshake(None, [FRONTEND, ATTACKER_SITE])) as socket:
        assert socket.receive_json() == [FRONTEND, ATTACKER_SITE]


@pytest.mark.parametrize("origins", OTHER_ORIGINS)
@pytest.mark.parametrize("path", SOCKETS)
def test_another_site_cannot_open_a_socket_with_the_session_cookie(client, manager, path, origins):
    merchant = str(uuid4())

    # The handshake is decided when the connection is entered: refused, it raises there.
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(path, headers=handshake(session_of(merchant), origins)):
            pass

    assert (refused.value.code, refused.value.reason) == (1008, "Origin not allowed")
    assert registered(manager, merchant) == 0


@pytest.mark.parametrize(
    "origins",
    [
        pytest.param([FRONTEND], id="frontend"),
        pytest.param([LOCAL_FRONTEND], id="local-frontend"),
        pytest.param([], id="no-origin"),
    ],
)
@pytest.mark.parametrize("path", SOCKETS)
def test_the_frontend_and_clients_without_an_origin_still_connect(client, manager, path, origins):
    merchant = str(uuid4())

    with client.websocket_connect(path, headers=handshake(session_of(merchant), origins)) as socket:
        assert connected(socket, path) == FIRST_ANSWER[path]
        if path != ANALYZE:
            assert registered(manager, merchant) == 1


@pytest.mark.parametrize("path", SOCKETS)
def test_a_token_in_the_query_string_is_not_the_cookie(client, path):
    """
    The Shopify embedded flow puts the bearer in ?token=. A page can only send a token it
    holds (its own): such a handshake is accepted from any origin, as before.
    """
    with client.websocket_connect(
        f"{path}?token={session_of(str(uuid4()))}", headers=handshake(None, [ATTACKER_SITE])
    ) as socket:
        assert connected(socket, path) == FIRST_ANSWER[path]


@pytest.mark.parametrize("path", SOCKETS)
def test_an_empty_query_token_falls_back_to_the_cookie_and_its_rule(client, manager, path):
    merchant = str(uuid4())

    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(f"{path}?token=", headers=handshake(session_of(merchant), [ATTACKER_SITE])):
            pass

    assert (refused.value.code, refused.value.reason) == (1008, "Origin not allowed")
    assert registered(manager, merchant) == 0


@pytest.mark.parametrize("path", SOCKETS)
def test_a_query_token_that_is_not_valid_does_not_fall_back_to_the_cookie(client, manager, path):
    merchant = str(uuid4())

    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(
            f"{path}?token=not-a-jwt", headers=handshake(session_of(merchant), [ATTACKER_SITE])
        ):
            pass

    assert (refused.value.code, refused.value.reason) == (1008, "Invalid or expired token")
    assert registered(manager, merchant) == 0


@pytest.mark.parametrize("path", SOCKETS)
def test_without_a_credential_the_handshake_is_refused_as_before(client, path):
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(path, headers=handshake(None, [FRONTEND])):
            pass

    assert (refused.value.code, refused.value.reason) == (1008, "Missing authentication token")


def test_null_and_empty_are_refused_even_when_configured(client, settings, monkeypatch):
    """The rule's own exceptions: "null" and "" are not origins, whatever CORS_ORIGINS lists."""
    monkeypatch.setattr(settings, "CORS_ORIGINS", f"{FRONTEND},null,")
    assert {"null", ""} <= set(settings.cors_origins_list)

    for origin in ("null", ""):
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(PRICES, headers=handshake(session_of(str(uuid4())), [origin])):
                pass
        assert refused.value.code == 1008

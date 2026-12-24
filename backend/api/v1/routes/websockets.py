"""
WebSocket endpoint handlers, and the route that issues the tickets their handshakes present.

All endpoints require authentication. A handshake is authenticated by one of:
  - a one-time ticket in the ``ticket`` query parameter (``/ws/prices?ticket=<ticket>``),
    asked for just before with ``POST /api/v1/ws/ticket`` (the frontend, in the browser and
    in the Shopify embedded app), or
  - DEPRECATED, to be removed after 2026-12-29: the access JWT in the ``token`` query
    parameter (``/ws/prices?token=<jwt>``; frontends deployed before the tickets), or
  - the ``ssp_access_token`` httpOnly cookie, which the browser sends
    automatically on the upgrade request.
There is no other way: no Authorization header is read.

SECURITY (2026-12-01): cross-site WebSocket hijacking. CORS does not apply to WebSockets,
and the session cookie is SameSite=None (the frontend calls this API from another site),
so a page of any site could open these sockets in a signed-in merchant's browser, with the
merchant's cookie, and read the merchant's live prices, alerts and sentiment updates. A
handshake authenticated by the cookie is now closed with 1008 unless its Origin is one of
the frontend origins (core.deps.origins_are_allowed, the rule the HTTP routes apply). A
token in the query string is not a cookie: a page can only send a token it holds, so such
handshakes are accepted as before. authenticate_websocket() is also the handshake of
/api/v1/visual-pricing/ws/analyze.

SECURITY (2026-12-15, BUG-372): the access token in the handshake URL. A browser cannot set
a header on a WebSocket handshake, so the frontend sent its access JWT as ?token=<jwt>: a
credential that calls the whole API for 60 minutes, in the URL that uvicorn's handshake line,
the proxies on the way and the browser's own tools record. The frontend now asks
POST /api/v1/ws/ticket for a ticket and sends that (core/ws_tickets.py): it opens one socket,
once, within 30 seconds, from the Origin that asked for it, and calls nothing. A ticket that
is present and not good is refused whatever else the handshake carries: there is no falling
back to the token or to the cookie. Without Redis no ticket is issued (503) or accepted.
"""

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status

from core import ws_tickets
from core.deps import access_token_claims, get_current_user, origins_are_allowed
from core.rate_limit import READ_RATE_LIMIT, limiter
from core.websocket import manager
from models.user import User
from schemas.realtime import WsTicketResponse

logger = logging.getLogger(__name__)

router = APIRouter()

# What POST /ws/ticket answers when no ticket can be stored (Redis is down).
TICKETS_UNAVAILABLE = "Live updates are unavailable right now."
# A ticket is a credential for the next 30 seconds: no cache keeps the answer that carries it.
_NO_STORE = {"Cache-Control": "no-store"}


@router.post("/ws/ticket", response_model=WsTicketResponse, tags=["Realtime"])
@limiter.limit(READ_RATE_LIMIT)
async def create_ws_ticket(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
) -> WsTicketResponse:
    """
    A one-time ticket for one WebSocket handshake of the signed-in account: send it as
    ``?ticket=<ticket>`` on the handshake URL within ``expires_in`` seconds.

    Signed in like any other route (core.deps.get_current_user): the bearer token when the
    request carries one, else the session cookie; with the cookie, only from a frontend
    origin, since this is a POST. The
    ticket is bound to the Origin of this request: a handshake from another Origin is refused
    (authenticate_websocket). A request without an Origin header (a client that is not a
    browser; browsers send one with every POST) gets a ticket bound to none.

    503 when the ticket cannot be stored (Redis is down): fail closed, see core/ws_tickets.py.
    """
    origins = request.headers.getlist("origin")
    if len(origins) > 1:
        # No browser sends two, and a ticket is bound to one. A fixed text: the headers are
        # whatever the sender wrote.
        logger.warning("refused a WebSocket ticket request that carries more than one Origin header")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origin not allowed", headers=_NO_STORE)

    try:
        ticket = await ws_tickets.issue(str(current_user.id), origins[0] if origins else None)
    except ws_tickets.TicketStoreError as exc:
        # The class of the failure only: never the ticket, never the Redis error's own text.
        logger.warning("WebSocket ticket request answered 503: the ticket could not be stored (%s)", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=TICKETS_UNAVAILABLE, headers=_NO_STORE
        ) from None

    response.headers.update(_NO_STORE)
    return WsTicketResponse(ticket=ticket, expires_in=ws_tickets.TICKET_TTL_SECONDS)


async def _authenticate_with_ticket(websocket: WebSocket, ticket: str) -> str | None:
    """
    The user of a handshake that presents a ticket; None, and the handshake closed with 1008,
    when the ticket is not good: never issued, expired, used before, issued to a page of
    another Origin, or Redis cannot be asked. The ticket is spent either way.
    """
    claims = await ws_tickets.redeem(ticket)
    if claims is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired ticket")
        return None

    # Exactly the one Origin the ticket was issued to. A ticket without one was issued to a
    # client that is not a browser, which writes its own Origin header anyway.
    if claims.origin is not None and websocket.headers.getlist("origin") != [claims.origin]:
        # A fixed text: the header is whatever the page wrote.
        logger.warning("refused a WebSocket handshake whose ticket was issued to another Origin")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Origin not allowed")
        return None

    return claims.user_id


async def authenticate_websocket(websocket: WebSocket, token: str | None) -> str | None:
    """Authenticate a WebSocket handshake. Returns user_id if authenticated, None otherwise.

    Auth resolution order:
      1. ``?ticket=<ticket>`` query param, a one-time ticket from ``POST /ws/ticket``. When
         the parameter is present nothing else is tried, whatever its value
      2. ``?token=<jwt>`` query param (DEPRECATED: frontends deployed before the tickets)
      3. ``ssp_access_token`` cookie (regular browser flow), only from a frontend origin
         or from a client that sends no Origin (browsers always send one)

    Every refusal closes the handshake with 1008 before it is accepted.
    """
    ticket = websocket.query_params.get("ticket")
    if ticket is not None:
        return await _authenticate_with_ticket(websocket, ticket)

    from_cookie = False
    if not token:
        token = websocket.cookies.get("ssp_access_token")
        from_cookie = bool(token)

    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Missing authentication token")
        return None

    if from_cookie and not origins_are_allowed(websocket.headers):
        # A fixed text: the header is whatever the page wrote.
        logger.warning("refused a WebSocket handshake with the session cookie from an Origin that is not allowed")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Origin not allowed")
        return None

    payload = access_token_claims(token)
    if payload is None or payload.get("sub") is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token")
        return None

    user_id = str(payload["sub"])
    if not from_cookie:
        # DEPRECATED (BUG-372): the access token in the handshake URL. Kept for the frontends
        # deployed before the tickets (tabs that have not been reloaded since). Remove this
        # branch, the `token` parameter of the routes and their tests after 2026-12-29; this
        # line tells who still depends on it. The user id only: never the token.
        logger.info(
            "deprecated: a WebSocket handshake was authenticated by ?token= (user %s); "
            "clients should send a ticket from POST /api/v1/ws/ticket",
            user_id,
        )
    return user_id


def _client_message(data: str) -> dict | None:
    """What a client sent, or None when it is not a JSON object (then no route can read a `type` in it)."""
    try:
        message = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return message if isinstance(message, dict) else None


@router.websocket("/ws/prices")
async def websocket_prices(websocket: WebSocket, token: str | None = Query(default=None)):
    """WebSocket endpoint for real-time price updates."""
    user_id = await authenticate_websocket(websocket, token)
    if not user_id:
        return

    await manager.connect(websocket, "prices", user_id)
    try:
        while True:
            message = _client_message(await websocket.receive_text())
            if message is None:
                await manager.send_personal(websocket, {"error": "Invalid JSON"})
            elif message.get("type") == "ping":
                await manager.send_personal(websocket, {"type": "pong"})
            elif message.get("type") == "subscribe":
                await manager.send_personal(
                    websocket, {"type": "subscribed", "channel": "prices", "message": "Subscribed to price updates"}
                )
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket, "prices", user_id)


@router.websocket("/ws/alerts")
async def websocket_alerts(websocket: WebSocket, token: str | None = Query(default=None)):
    """WebSocket endpoint for real-time alert notifications."""
    user_id = await authenticate_websocket(websocket, token)
    if not user_id:
        return

    await manager.connect(websocket, "alerts", user_id)
    try:
        while True:
            message = _client_message(await websocket.receive_text())
            if message is None:
                await manager.send_personal(websocket, {"error": "Invalid JSON"})
            elif message.get("type") == "ping":
                await manager.send_personal(websocket, {"type": "pong"})
            elif message.get("type") == "subscribe":
                await manager.send_personal(
                    websocket,
                    {"type": "subscribed", "channel": "alerts", "message": "Subscribed to alert notifications"},
                )
            elif message.get("type") == "acknowledge":
                await manager.send_personal(websocket, {"type": "acknowledged", "alert_id": message.get("alert_id")})
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket, "alerts", user_id)


@router.websocket("/ws/sentiment/{product_id}")
async def websocket_sentiment(websocket: WebSocket, product_id: str, token: str | None = Query(default=None)):
    """WebSocket endpoint for real-time sentiment updates."""
    user_id = await authenticate_websocket(websocket, token)
    if not user_id:
        return

    await manager.connect_sentiment(websocket, product_id, user_id)
    try:
        await manager.send_personal(
            websocket,
            {
                "type": "connected",
                "channel": "sentiment",
                "product_id": product_id,
                "message": f"Subscribed to sentiment updates for product {product_id}",
            },
        )

        while True:
            message = _client_message(await websocket.receive_text())
            if message is None:
                await manager.send_personal(websocket, {"error": "Invalid JSON"})
            elif message.get("type") == "ping":
                await manager.send_personal(websocket, {"type": "pong"})
            elif message.get("type") == "get_status":
                await manager.send_personal(
                    websocket,
                    {"type": "status", "product_id": product_id, "message": "Listening for sentiment updates"},
                )
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect_sentiment(websocket, product_id, user_id)

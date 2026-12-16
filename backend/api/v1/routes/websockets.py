"""
WebSocket endpoint handlers.

All endpoints require JWT authentication. Auth is resolved from either:
  - the ``token`` query parameter on the handshake URL
    (e.g. ``/ws/prices?token=<jwt>`` — used by App Bridge / non-browser
    clients that hold the bearer in JS memory), or
  - the ``ssp_access_token`` httpOnly cookie, which the browser sends
    automatically on the upgrade request (regular browser flow).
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
"""

import json
import logging

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect, status

from core.deps import origins_are_allowed
from core.security import decode_access_token
from core.websocket import manager

logger = logging.getLogger(__name__)

router = APIRouter()


async def authenticate_websocket(websocket: WebSocket, token: str | None) -> str | None:
    """Validate JWT on the WebSocket handshake. Returns user_id if authenticated, None otherwise.

    Auth resolution order:
      1. ``?token=<jwt>`` query param (App Bridge / non-browser clients)
      2. ``ssp_access_token`` cookie (regular browser flow), only from a frontend origin
         or from a client that sends no Origin (browsers always send one)

    Every refusal closes the handshake with 1008 before it is accepted.
    """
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

    payload = decode_access_token(token)
    if payload is None or payload.get("sub") is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token")
        return None

    return str(payload["sub"])


@router.websocket("/ws/prices")
async def websocket_prices(websocket: WebSocket, token: str | None = Query(default=None)):
    """WebSocket endpoint for real-time price updates."""
    user_id = await authenticate_websocket(websocket, token)
    if not user_id:
        return

    await manager.connect(websocket, "prices", user_id)
    try:
        while True:
            data = await websocket.receive_text()
            try:
                message = json.loads(data)
                if message.get("type") == "ping":
                    await manager.send_personal(websocket, {"type": "pong"})
                elif message.get("type") == "subscribe":
                    await manager.send_personal(
                        websocket, {"type": "subscribed", "channel": "prices", "message": "Subscribed to price updates"}
                    )
            except json.JSONDecodeError:
                await manager.send_personal(websocket, {"error": "Invalid JSON"})
    except WebSocketDisconnect:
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
            data = await websocket.receive_text()
            try:
                message = json.loads(data)
                if message.get("type") == "ping":
                    await manager.send_personal(websocket, {"type": "pong"})
                elif message.get("type") == "subscribe":
                    await manager.send_personal(
                        websocket,
                        {"type": "subscribed", "channel": "alerts", "message": "Subscribed to alert notifications"},
                    )
                elif message.get("type") == "acknowledge":
                    await manager.send_personal(
                        websocket, {"type": "acknowledged", "alert_id": message.get("alert_id")}
                    )
            except json.JSONDecodeError:
                await manager.send_personal(websocket, {"error": "Invalid JSON"})
    except WebSocketDisconnect:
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
            data = await websocket.receive_text()
            try:
                message = json.loads(data)
                if message.get("type") == "ping":
                    await manager.send_personal(websocket, {"type": "pong"})
                elif message.get("type") == "get_status":
                    await manager.send_personal(
                        websocket,
                        {"type": "status", "product_id": product_id, "message": "Listening for sentiment updates"},
                    )
            except json.JSONDecodeError:
                await manager.send_personal(websocket, {"error": "Invalid JSON"})
    except WebSocketDisconnect:
        manager.disconnect_sentiment(websocket, product_id, user_id)

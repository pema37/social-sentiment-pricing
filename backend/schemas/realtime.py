# backend/schemas/realtime.py

"""
Schemas of the realtime (WebSocket) routes.

NEW (2026-12-15, BUG-372): the answer of POST /api/v1/ws/ticket.
"""

from pydantic import BaseModel, Field


class WsTicketResponse(BaseModel):
    """A one-time ticket for one WebSocket handshake (core/ws_tickets.py)."""

    ticket: str = Field(description="Sent as ?ticket=<ticket> on the handshake URL. It opens one socket, once.")
    expires_in: int = Field(description="Seconds until the ticket expires.")

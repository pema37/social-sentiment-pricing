// Real-time (WebSocket) types
// Source: backend schemas/realtime.py (WsTicketResponse), the answer of
// POST /api/v1/ws/ticket (api/v1/routes/websockets.py).

/**
 * A one-time ticket for one WebSocket handshake: sent as `?ticket=<ticket>` on the handshake
 * URL. It opens one socket, once, within `expires_in` seconds, from the page that asked for it.
 */
export interface WsTicket {
  ticket: string;
  /** Seconds until the ticket expires. */
  expires_in: number;
}

// frontend/lib/api/realtime.ts

/**
 * Real-time (WebSocket) API.
 *
 * A WebSocket handshake cannot carry an Authorization header, and until 2026-12-15 the
 * channel clients put the access token itself on the handshake URL (`?token=<jwt>`, BUG-372),
 * where the server's handshake log and every proxy on the way recorded it. They now ask for a
 * one-time ticket first and put that on the URL (lib/ws/client.ts).
 */

import { apiClient } from './client';
import type { WsTicket } from '@/types/realtime';

export const realtimeApi = {
  /**
   * A ticket for one WebSocket handshake: it opens one socket, once, within `expires_in`
   * seconds, so ask for a new one before every connect and reconnect.
   *
   * Authenticated like every other call of apiClient (the session cookies, the bearer token in
   * the Shopify embedded flow, one session refresh and one retry after a 401). Rejects with
   * ApiError: 503 while the API cannot issue tickets, 0 when it cannot be reached or `signal`
   * aborts.
   */
  createTicket: (signal?: AbortSignal): Promise<WsTicket> =>
    apiClient<WsTicket>('/api/v1/ws/ticket', { method: 'POST', signal }),
};

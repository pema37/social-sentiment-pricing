/**
 * WebSocket Client Manager
 *
 * Handles WebSocket connections for real-time updates.
 * Supports automatic reconnection, heartbeat, and multiple channels.
 *
 * FIXED (2026-12-23): ten failed attempts in a row ended the live updates until the page was
 * reloaded: about six minutes without the network, the backend or Redis (which holds the
 * tickets) were enough. The client now tries again until disconnect(), or until the session is
 * over.
 *
 * Auth model: a one-time ticket (BUG-372, 2026-12-15).
 *  - A WebSocket handshake cannot carry an Authorization header. Before every connect and
 *    reconnect the channel clients ask POST /api/v1/ws/ticket for a ticket
 *    (lib/api/realtime.ts) and put it on the handshake URL as `?ticket=`. That request is
 *    authenticated like every other API call: the session cookies in the regular browser
 *    flow, the bearer token held by `lib/auth/token.ts` in the Shopify embedded flow, and
 *    one session refresh after a 401.
 *  - A ticket opens one socket, once, within 30 seconds, from this page's origin: a URL that
 *    was logged opens nothing. Until 2026-12-15 the URL carried the access token itself
 *    (`?token=<jwt>`, good for 60 minutes), which the server's handshake log and every proxy
 *    on the way recorded.
 */

import { ApiError } from '@/lib/api/client';
import { realtimeApi } from '@/lib/api/realtime';

type MessageHandler = (data: unknown) => void;
type ConnectionHandler = () => void;

/** A URL, or a function asked for one on every connect and reconnect. */
type UrlSource = string | (() => string | Promise<string>);

// The longest pause between two attempts, without its random part (scheduleReconnect).
const MAX_RECONNECT_INTERVAL_MS = 60_000;

// How long tryNow() does nothing after it has called connect().
const TRY_NOW_INTERVAL_MS = 5_000;

interface WebSocketClientOptions {
  /**
   * The WS URL to connect to. May be a string (resolved once at construction) or a function
   * (called on every connect and reconnect: use it when a part of the URL changes between
   * them). The function may answer a promise when the URL has to be fetched first (a one-time
   * ticket): the socket is opened when the promise resolves, and a URL that arrives after
   * disconnect(), or after a newer connect() has started, is dropped. A promise that rejects
   * counts as a failed connection: it is tried again like one, unless it rejects with a 401
   * (connectionFailed). Nothing connects while the promise is pending, so give the fetch a time
   * limit (buildChannelUrl does).
   */
  url: UrlSource;
  reconnectInterval?: number;
  /** Give up after this many attempts to reconnect in a row. Without it: never. */
  maxReconnectAttempts?: number;
  heartbeatInterval?: number;
}

export class WebSocketClient {
  private ws: WebSocket | null = null;
  private url: UrlSource;
  private reconnectInterval: number;
  private maxReconnectAttempts: number;
  private heartbeatInterval: number;
  private reconnectAttempts = 0;
  private heartbeatTimer: NodeJS.Timeout | null = null;
  private reconnectTimer: NodeJS.Timeout | null = null;
  // The console has said that there is no connection, and not yet that it is back.
  private lossReported = false;
  // When tryNow() last called connect().
  private triedNowAt = 0;
  // True while a connect() waits for its URL: connect() does nothing meanwhile.
  private isFetchingUrl = false;
  // Counts connect() and disconnect(), so a URL that arrives late can tell it is no longer wanted.
  private connectionAttempt = 0;

  // Event handlers
  private messageHandlers: Map<string, Set<MessageHandler>> = new Map();
  private onConnectHandlers: Set<ConnectionHandler> = new Set();
  private onDisconnectHandlers: Set<ConnectionHandler> = new Set();

  constructor(options: WebSocketClientOptions) {
    this.url = options.url;
    this.reconnectInterval = options.reconnectInterval ?? 3000;
    this.maxReconnectAttempts = options.maxReconnectAttempts ?? Infinity;
    this.heartbeatInterval = options.heartbeatInterval ?? 30000;
  }

  /**
   * Connect to WebSocket server.
   *
   * FIXED (2026-12-10): a call while the socket was still CONNECTING opened a second one and
   * left the first one running with its handlers, so every event was delivered once per
   * socket. A connecting socket is now kept, and a socket being replaced is closed and
   * detached first.
   *
   * 2026-12-15 (BUG-372): the URL may have to be fetched first (see `url`). A call while it is
   * on its way does nothing, like a call while the socket is connecting.
   */
  connect(): void {
    const state = this.ws?.readyState;
    if (state === WebSocket.OPEN || state === WebSocket.CONNECTING || this.isFetchingUrl) {
      return;
    }

    // Until disconnect(). Adding a listener that is there already changes nothing.
    window.addEventListener('online', this.tryNow);
    document.addEventListener('visibilitychange', this.tryNow);
    this.clearReconnectTimer();
    this.releaseSocket();
    this.connectionAttempt += 1;
    const attempt = this.connectionAttempt;

    let url: string | Promise<string>;
    try {
      url = typeof this.url === 'function' ? this.url() : this.url;
    } catch (error) {
      this.connectionFailed(error);
      return;
    }

    if (typeof url === 'string') {
      this.openSocket(url);
      return;
    }

    // The URL is on its way. Whatever arrives after disconnect(), or after a newer connect(),
    // belongs to an attempt that is over: it is dropped, so a late ticket opens no socket.
    this.isFetchingUrl = true;
    Promise.resolve(url).then(
      (fetchedUrl) => {
        if (attempt !== this.connectionAttempt) return;
        this.isFetchingUrl = false;
        this.openSocket(fetchedUrl);
      },
      (error: unknown) => {
        if (attempt !== this.connectionAttempt) return;
        this.isFetchingUrl = false;
        this.connectionFailed(error);
      }
    );
  }

  /**
   * Disconnect from WebSocket server
   */
  disconnect(): void {
    window.removeEventListener('online', this.tryNow);
    document.removeEventListener('visibilitychange', this.tryNow);
    // A URL that is still on its way finds a newer count when it arrives, and is dropped.
    this.connectionAttempt += 1;
    this.isFetchingUrl = false;
    this.reconnectAttempts = 0; // the next connect() starts afresh
    this.stopHeartbeat();
    this.clearReconnectTimer();
    this.releaseSocket();
  }

  /**
   * Send a message to the server
   */
  send(data: Record<string, unknown>): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(data));
    } else {
      console.warn('[WS] Cannot send - not connected');
    }
  }

  /**
   * Subscribe to a specific message type
   */
  on(type: string, handler: MessageHandler): () => void {
    if (!this.messageHandlers.has(type)) {
      this.messageHandlers.set(type, new Set());
    }
    this.messageHandlers.get(type)!.add(handler);

    // Return unsubscribe function
    return () => {
      this.messageHandlers.get(type)?.delete(handler);
    };
  }

  /**
   * Subscribe to connection events
   */
  onConnect(handler: ConnectionHandler): () => void {
    this.onConnectHandlers.add(handler);
    return () => this.onConnectHandlers.delete(handler);
  }

  /**
   * Subscribe to disconnection events
   */
  onDisconnect(handler: ConnectionHandler): () => void {
    this.onDisconnectHandlers.add(handler);
    return () => this.onDisconnectHandlers.delete(handler);
  }

  /**
   * Check if connected
   */
  get isConnected(): boolean {
    return this.ws?.readyState === WebSocket.OPEN;
  }

  // ─────────────────────────────────────────────────────────────────────────
  // Private methods
  // ─────────────────────────────────────────────────────────────────────────

  /** Open the socket at `url`. A URL the browser refuses counts as a failed connection. */
  private openSocket(url: string): void {
    try {
      this.ws = new WebSocket(url);
      this.setupEventListeners();
    } catch (error) {
      this.connectionFailed(error);
    }
  }

  /**
   * A connect() that got no socket: its URL could not be fetched, or the browser refused it.
   * It is tried again like a connection that dropped, except after a 401: the session is over,
   * and lib/api/client.ts has dealt with that (the sign-in page, or the embedded gate). Without
   * a session, trying again would only call the refresh route every minute.
   */
  private connectionFailed(error: unknown): void {
    if (error instanceof ApiError && error.status === 401) {
      this.disconnect();
    } else {
      this.scheduleReconnect();
    }
  }

  /**
   * The network is back, or the page is visible again: try now, not when the pause is over, and
   * go on with the shortest pause. An attempt that is on its way is left alone. Once in
   * TRY_NOW_INTERVAL_MS at most: the two events often come together, and switching between tabs
   * causes many.
   */
  private readonly tryNow = (event: Event): void => {
    if (event.type === 'visibilitychange' && document.visibilityState !== 'visible') return;
    if (this.isConnected || Date.now() - this.triedNowAt < TRY_NOW_INTERVAL_MS) return;

    this.triedNowAt = Date.now();
    this.reconnectAttempts = 0;
    this.connect();
  };

  /**
   * Let go of the current socket: detach its handlers, so nothing it still receives or
   * reports reaches this client, and close it. A socket that was connected reports the
   * disconnection here, since its own close event is no longer listened to.
   */
  private releaseSocket(): void {
    const ws = this.ws;
    if (!ws) return;
    this.ws = null;

    const wasConnected = ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CLOSING;
    ws.onopen = null;
    ws.onclose = null;
    ws.onmessage = null;
    if (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN) {
      ws.close(1000, 'Client disconnected');
    }
    if (wasConnected) {
      this.stopHeartbeat();
      this.onDisconnectHandlers.forEach((handler) => handler());
    }
  }

  private setupEventListeners(): void {
    if (!this.ws) return;

    this.ws.onopen = () => {
      this.reconnectAttempts = 0;
      if (this.lossReported) console.log('[WS] Connected');
      this.lossReported = false;
      this.startHeartbeat();
      this.onConnectHandlers.forEach((handler) => handler());
    };

    // A failed handshake ends here too: a close follows every error event. That event is not
    // logged, because its target holds the URL.
    this.ws.onclose = () => {
      this.stopHeartbeat();
      // Before the handlers: one that throws must not end the reconnection, and one that calls
      // disconnect() does.
      this.scheduleReconnect();
      this.onDisconnectHandlers.forEach((handler) => handler());
    };

    this.ws.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data);
        this.handleMessage(data);
      } catch (error) {
        console.error('[WS] Failed to parse message:', error);
      }
    };
  }

  private handleMessage(data: Record<string, unknown>): void {
    const type = data.type as string;

    // Handle pong (heartbeat response)
    if (type === 'pong') {
      return;
    }

    // Notify type-specific handlers
    if (type && this.messageHandlers.has(type)) {
      this.messageHandlers.get(type)!.forEach((handler) => {
        try {
          handler(data);
        } catch (error) {
          console.error('[WS] Handler error:', error);
        }
      });
    }

    // Notify wildcard handlers
    if (this.messageHandlers.has('*')) {
      this.messageHandlers.get('*')!.forEach((handler) => {
        try {
          handler(data);
        } catch (error) {
          console.error('[WS] Wildcard handler error:', error);
        }
      });
    }
  }

  private startHeartbeat(): void {
    this.stopHeartbeat();
    this.heartbeatTimer = setInterval(() => {
      this.send({ type: 'ping' });
    }, this.heartbeatInterval);
  }

  private stopHeartbeat(): void {
    if (this.heartbeatTimer) {
      clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  /**
   * There is no connection: try again after a pause, a longer one each time. The console hears of
   * it once, not at every attempt, and without the reason: the text of an error can hold the URL,
   * and the URL holds the ticket.
   */
  private scheduleReconnect(): void {
    if (this.reconnectAttempts >= this.maxReconnectAttempts) {
      console.error('[WS] Max reconnect attempts reached');
      this.disconnect();
      return;
    }

    if (!this.lossReported) console.error('[WS] Not connected, trying again');
    this.lossReported = true;

    this.clearReconnectTimer();

    const delay = Math.min(
      this.reconnectInterval * Math.pow(1.5, this.reconnectAttempts),
      MAX_RECONNECT_INTERVAL_MS
    );
    this.reconnectAttempts++;

    // Up to a fifth more, at random: after a deploy, not every browser comes back at once.
    this.reconnectTimer = setTimeout(() => {
      this.connect();
    }, delay * (1 + 0.2 * Math.random()));
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// URL helpers
// ─────────────────────────────────────────────────────────────────────────────

function getWebSocketBaseUrl(): string {
  if (typeof window === 'undefined') {
    return '';
  }

  const apiUrl = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

  // Convert http(s) to ws(s)
  return apiUrl.replace(/^http/, 'ws');
}

// How long a connect waits for its ticket before it counts as failed and is tried again. The
// request has no time limit of its own, and nothing connects while a connect waits for it.
const TICKET_TIMEOUT_MS = 10_000;

/**
 * Build the full WS URL for a channel, with a new one-time ticket.
 *
 * - Path: backend mounts the WS router under `/api/v1` (see backend/main.py).
 * - Auth: `?ticket=`, a ticket from POST /api/v1/ws/ticket (see the top of this file). It
 *   opens one socket, once, so this is called on every (re)connect via the function passed
 *   into WebSocketClient. The access token never goes on the URL (BUG-372).
 *
 * Rejects when no ticket could be fetched; WebSocketClient then tries again later, unless the
 * session is over.
 */
async function buildChannelUrl(channel: string): Promise<string> {
  const timeLimit = new AbortController();
  const timer = setTimeout(() => timeLimit.abort(), TICKET_TIMEOUT_MS);
  try {
    const { ticket } = await realtimeApi.createTicket(timeLimit.signal);
    if (typeof ticket !== 'string' || ticket === '') {
      throw new Error('The API answered without a WebSocket ticket');
    }
    return `${getWebSocketBaseUrl()}/api/v1/ws/${channel}?ticket=${encodeURIComponent(ticket)}`;
  } finally {
    clearTimeout(timer);
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// Factory functions for creating channel-specific clients
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Create alerts WebSocket client
 */
export function createAlertsClient(): WebSocketClient {
  return new WebSocketClient({
    url: () => buildChannelUrl('alerts'),
  });
}

/**
 * Create prices WebSocket client
 */
export function createPricesClient(): WebSocketClient {
  return new WebSocketClient({
    url: () => buildChannelUrl('prices'),
  });
}

/**
 * Create sentiment WebSocket client for a specific product
 */
export function createSentimentClient(productId: string): WebSocketClient {
  return new WebSocketClient({
    // Encoded: the product is one path segment, and the ticket's `?` must start the query.
    url: () => buildChannelUrl(`sentiment/${encodeURIComponent(productId)}`),
  });
}




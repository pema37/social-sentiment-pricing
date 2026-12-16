// frontend/lib/ws/__tests__/client.test.ts

/**
 * WebSocketClient keeps one socket at a time.
 *
 * Until 2026-12-10 connect() returned early only when the socket was OPEN: a call while it
 * was CONNECTING (any re-render of a component using the realtime hooks) opened a second
 * socket and left the first running with its handlers, so each event was handled once per
 * socket.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { WebSocketClient } from '@/lib/ws/client';

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: ((error: unknown) => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  close = vi.fn(() => {
    this.readyState = FakeWebSocket.CLOSED;
  });
  send = vi.fn();

  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }

  /** The server accepts the connection. */
  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  /** The server sends a message (what still reaches onmessage, if anything listens). */
  receive(message: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(message) });
  }

  /** The server ends the connection. */
  drop() {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.();
  }
}

describe('WebSocketClient', () => {
  let client: WebSocketClient;

  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    client = new WebSocketClient({ url: 'ws://api.example/api/v1/ws/alerts', reconnectInterval: 60_000 });
  });

  afterEach(() => {
    client.disconnect();
    vi.unstubAllGlobals();
  });

  it('opens one socket when connect() is called again while it is connecting', () => {
    client.connect();
    client.connect();
    client.connect();

    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('does not open another socket while connected', () => {
    client.connect();
    FakeWebSocket.instances[0].open();

    client.connect();

    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(client.isConnected).toBe(true);
  });

  it('handles each message once, from the current socket only', () => {
    const handler = vi.fn();
    client.on('new_alert', handler);
    client.connect();
    const first = FakeWebSocket.instances[0];
    first.open();
    first.drop(); // the server ends it; connect() replaces it

    client.connect();
    const second = FakeWebSocket.instances[1];
    second.open();
    first.receive({ type: 'new_alert', data: { id: 'stale' } });
    second.receive({ type: 'new_alert', data: { id: 'a-1' } });

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler).toHaveBeenCalledWith({ type: 'new_alert', data: { id: 'a-1' } });
  });

  it('closes and detaches a socket it replaces', () => {
    const disconnected = vi.fn();
    client.onDisconnect(disconnected);
    client.connect();
    const first = FakeWebSocket.instances[0];
    first.open();
    first.readyState = FakeWebSocket.CLOSING; // the server started closing it

    client.connect();

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(first.onmessage).toBeNull();
    expect(first.onclose).toBeNull();
    expect(disconnected).toHaveBeenCalledTimes(1);
  });

  it('disconnect() closes the socket, reports it, and does not reconnect', () => {
    vi.useFakeTimers();
    try {
      const disconnected = vi.fn();
      client.onDisconnect(disconnected);
      client.connect();
      const socket = FakeWebSocket.instances[0];
      socket.open();

      client.disconnect();
      vi.advanceTimersByTime(10 * 60_000);

      expect(socket.close).toHaveBeenCalledTimes(1);
      expect(socket.onmessage).toBeNull();
      expect(disconnected).toHaveBeenCalledTimes(1);
      expect(client.isConnected).toBe(false);
      expect(FakeWebSocket.instances).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('closes a socket that is still connecting when disconnected', () => {
    client.connect();
    const socket = FakeWebSocket.instances[0];

    client.disconnect();
    socket.open(); // too late: nothing listens any more

    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(client.isConnected).toBe(false);
  });
});

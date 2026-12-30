// frontend/lib/ws/__tests__/hooks.test.tsx

/**
 * What a channel sent while its socket was down is lost. Since 2026-12-23 every reconnect
 * refreshes the queries that the channel's messages refresh; until then the unread count and the
 * lists stayed as they were. The hooks, the client and the queries are the real ones: only the
 * API (msw) and the socket are faked.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { useUnreadAlertCount } from '@/lib/hooks/use-alerts';
import { useProducts } from '@/lib/hooks/use-products';
import { useSentimentByProduct, useSentimentSummary } from '@/lib/hooks/use-sentiment';
import { useRealtimeAlerts, useRealtimePrices, useRealtimeSentiment } from '@/lib/ws';

const API = 'http://localhost:8000';

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  send = vi.fn();

  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  drop() {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.();
  }
}

describe('the realtime hooks', () => {
  let queryClient: QueryClient;
  let tickets: number;

  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );

  /** The socket number `count` of the page, once there is one. */
  async function socketNumber(count: number): Promise<FakeWebSocket> {
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(count));
    return FakeWebSocket.instances[count - 1];
  }

  /** The browser says that the network is back: a client without a connection tries at once. */
  const networkIsBack = () => act(() => void window.dispatchEvent(new Event('online')));

  beforeEach(() => {
    FakeWebSocket.instances = [];
    queryClient = new QueryClient();
    tickets = 0;
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    vi.spyOn(console, 'log').mockImplementation(() => {});
    vi.spyOn(console, 'error').mockImplementation(() => {});
    server.use(
      http.post(`${API}/api/v1/ws/ticket`, () => {
        tickets += 1;
        return HttpResponse.json({ ticket: `T${tickets}`, expires_in: 30 });
      })
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it.each([
    {
      channel: 'alerts',
      path: '/api/v1/alerts/unread/count',
      usePage: () => {
        useRealtimeAlerts();
        useUnreadAlertCount();
      },
    },
    {
      channel: 'prices',
      path: '/api/v1/products',
      usePage: () => {
        useRealtimePrices();
        useProducts();
      },
    },
    {
      channel: 'sentiment',
      path: '/api/v1/sentiment/product/p-1',
      usePage: () => {
        useRealtimeSentiment({ productId: 'p-1' });
        useSentimentByProduct('p-1');
      },
    },
    {
      channel: 'sentiment (the summary)',
      path: '/api/v1/sentiment/product/p-1/summary',
      usePage: () => {
        useRealtimeSentiment({ productId: 'p-1' });
        useSentimentSummary('p-1');
      },
    },
  ])('$channel: a reconnect refreshes what the channel refreshes, the first connection does not', async ({ path, usePage }) => {
    let loads = 0;
    server.use(
      http.get(`${API}${path}`, () => {
        loads += 1;
        return HttpResponse.json({});
      })
    );
    renderHook(usePage, { wrapper });
    const first = await socketNumber(1);
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));

    act(() => first.open());
    expect(queryClient.isFetching()).toBe(0);
    expect(loads).toBe(1);

    act(() => first.drop());
    networkIsBack();
    const second = await socketNumber(2);
    act(() => second.open());
    await waitFor(() => expect(loads).toBe(2));
  });

  it('holds one connection under Strict Mode, and asks for nothing more after the unmount', async () => {
    const { unmount } = renderHook(() => useRealtimeAlerts(), { wrapper, reactStrictMode: true });
    const first = await socketNumber(1);
    act(() => first.open());
    const before = tickets;

    act(() => first.drop());
    networkIsBack();
    const second = await socketNumber(2);
    expect(tickets).toBe(before + 1);

    act(() => second.drop());
    unmount();
    vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 60_000); // long after the last attempt at once
    networkIsBack();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(tickets).toBe(before + 1);
  });
});

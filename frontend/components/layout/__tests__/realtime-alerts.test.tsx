// frontend/components/layout/__tests__/realtime-alerts.test.tsx

/**
 * The dashboard holds one real-time alerts connection and shows one toast per new alert.
 *
 * DashboardShell mounts two NotificationBells (the mobile header's and the Topbar's; CSS hides
 * one, React mounts both). Until 2026-12-10 each bell opened its own /ws/alerts socket and
 * showed its own toast, so every new_alert produced two toasts (more when a re-render reopened
 * a socket that was still connecting). The shell now holds the one connection
 * (AlertsRealtimeProvider) and the bells share it.
 *
 * 2026-12-15 (BUG-372): the socket is opened with a one-time ticket from POST /api/v1/ws/ticket
 * (lib/ws/client.ts), no longer at once: these tests answer the ticket request and wait for
 * the socket. One connection asks for one ticket.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, act, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { useToastStore } from '@/lib/stores/toast-store';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  logout: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
  usePathname: () => '/dashboard',
}));

vi.mock('@/lib/stores/auth-store', () => {
  const state = { user: { email: 'merchant@example.com', full_name: 'Merchant' }, logout: mocks.logout };
  return {
    useAuthStore: (selector?: (s: typeof state) => unknown) => (selector ? selector(state) : state),
    onSignedInUserChange: () => () => {},
  };
});

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: false, shopDomain: null }),
}));

import { DashboardShell } from '@/components/layout/DashboardShell';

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
  sent: string[] = [];

  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  receive(message: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(message) });
  }
}

const NEW_ALERT = {
  type: 'new_alert',
  data: {
    id: 'alert-9',
    alert_type: 'competitor_price_change',
    severity: 'high',
    title: 'Competitor cut the price of Desk Lamp',
    message: 'LampCo now sells Desk Lamp for $49.00\nLampCo now sells Floor Lamp for $89.00',
    created_at: '2026-12-10T09:00:00Z',
  },
};

function renderShell() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <DashboardShell>
        <p>page</p>
      </DashboardShell>
    </QueryClientProvider>
  );
}

const alertsSocket = (socket: FakeWebSocket) => new URL(socket.url).pathname === '/api/v1/ws/alerts';

describe('DashboardShell real-time alerts', () => {
  let listRequests: URLSearchParams[];
  let ticketRequests: number;
  let unreadOnTheServer: number;

  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    useToastStore.getState().clearToasts();
    listRequests = [];
    ticketRequests = 0;
    unreadOnTheServer = 0;
    server.use(
      http.get('http://localhost:8000/api/v1/alerts/unread/count', () =>
        HttpResponse.json({ unread_count: unreadOnTheServer })
      ),
      http.get('http://localhost:8000/api/v1/alerts/', ({ request }) => {
        listRequests.push(new URL(request.url).searchParams);
        return HttpResponse.json({ items: [], total: 0, page: 1, page_size: 5, total_pages: 0 });
      }),
      http.post('http://localhost:8000/api/v1/ws/ticket', () => {
        ticketRequests += 1;
        return HttpResponse.json({ ticket: `ticket-${ticketRequests}`, expires_in: 30 });
      })
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    useToastStore.getState().clearToasts();
  });

  it('opens one alerts socket for both bells, also after re-renders', async () => {
    renderShell();

    expect(screen.getAllByRole('button', { name: /^Notifications/ })).toHaveLength(2);
    // Let the bells' queries answer: every answer re-renders them.
    await waitFor(() => expect(listRequests.length).toBeGreaterThan(0));
    // The socket is opened once its ticket has arrived.
    await waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(0), { timeout: 4000 });
    const socket = FakeWebSocket.instances[0];
    act(() => socket.open());
    act(() => useToastStore.getState().addToast({ type: 'success', title: 'Saved' }));

    expect(FakeWebSocket.instances.filter(alertsSocket)).toHaveLength(1);
    expect(socket.url).toBe('ws://localhost:8000/api/v1/ws/alerts?ticket=ticket-1');
    expect(ticketRequests).toBe(1);
    expect(socket.sent.map((data) => JSON.parse(data))).toEqual([{ type: 'subscribe' }]);
  });

  it('shows one toast per new alert, with its first line, and both bells count it once (BUG-1154)', async () => {
    renderShell();
    // The socket is opened once its ticket has arrived.
    await waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(0), { timeout: 4000 });
    const sockets = FakeWebSocket.instances.filter(alertsSocket);
    act(() => sockets.forEach((socket) => socket.open()));
    useToastStore.getState().clearToasts();

    // The alert is stored before it is sent, so the server's number holds it already; and one
    // that came before the page was connected (a bell that counted on its own showed 1, then 3).
    unreadOnTheServer = 2;
    act(() => sockets.forEach((socket) => socket.receive(NEW_ALERT)));

    expect(useToastStore.getState().toasts).toEqual([
      expect.objectContaining({
        type: 'info',
        title: 'Competitor cut the price of Desk Lamp',
        message: 'LampCo now sells Desk Lamp for $49.00',
      }),
    ]);
    await waitFor(() =>
      expect(screen.getAllByRole('button', { name: 'Notifications (2 unread)' })).toHaveLength(2)
    );

    unreadOnTheServer = 0; // acknowledged elsewhere
    act(() => sockets.forEach((socket) => socket.receive(NEW_ALERT)));
    await waitFor(() => expect(screen.getAllByRole('button', { name: 'Notifications' })).toHaveLength(2));
  });

  it('asks the alerts list for 5 alerts, with page_size (the API ignores limit)', async () => {
    renderShell();

    await waitFor(() => expect(listRequests.length).toBeGreaterThan(0));
    for (const params of listRequests) {
      expect(params.get('page_size')).toBe('5');
      expect(params.get('status')).toBe('pending');
      expect(params.has('limit')).toBe(false);
    }
  });
});

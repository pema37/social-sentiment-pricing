// frontend/app/(dashboard)/pricing/autonomous/__tests__/autonomous-stream.test.tsx

/**
 * The pipeline stream authenticates like every other API call.
 *
 * GET /api/v1/autonomous/stream/{product_id} requires sign-in. The page read it with an
 * EventSource, which sends cookies only: the Shopify embedded app (a bearer token, no cookie)
 * got a 401 on every run, and so did everyone once the 60-minute access cookie had expired,
 * since nothing refreshed it. Since 2026-12-10 the stream is read with fetch through lib/api:
 * the session cookie, the bearer token when there is one, one refresh and retry on a 401.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';

const PRODUCT = { id: 'prod-42', name: 'Desk Lamp', sku: 'LAMP-1', current_price: 59.5, category: 'home_goods', cost: 45 };

vi.mock('@/lib/hooks/use-products', () => ({
  useProducts: () => ({ data: { items: [PRODUCT] }, isLoading: false }),
}));

import AutonomousPipelinePage from '@/app/(dashboard)/pricing/autonomous/page';

const SCOUTING = {
  agent: 'scout',
  phase: 'scanning',
  content: 'Scanning 4 competitors',
  timestamp: '2026-12-10T09:00:00Z',
  is_complete: false,
};
const DONE = { ...SCOUTING, agent: 'pipeline', phase: 'complete', content: 'Pipeline finished', is_complete: true };

/** The stream's answer: one `data:` frame per event. The server ends it unless `open`. */
function eventStream(events: object[], { open = false } = {}) {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      events.forEach((event) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`)));
      if (!open) controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

type FetchCall = [input: string, init: RequestInit];

function runForDeskLamp() {
  const view = render(<AutonomousPipelinePage />);
  const productSelect = screen.getByRole('option', { name: /Desk Lamp/ }).closest('select');
  expect(productSelect).not.toBeNull();
  fireEvent.change(productSelect as HTMLSelectElement, { target: { value: PRODUCT.id } });
  fireEvent.click(screen.getByRole('button', { name: /Run Autonomous Pipeline/ }));
  return view;
}

describe('AutonomousPipelinePage stream', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'https://api.example');
    removeAllTokens();
    // happy-dom has no layout: the page scrolls its event list into view on every change.
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    removeAllTokens();
  });

  it('opens the stream for the chosen product with the session cookie, and shows its events', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING, DONE]));

    runForDeskLamp();

    await screen.findByText('Scanning 4 competitors');
    await screen.findByText('complete');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    const opened = new URL(url);
    expect(opened.origin).toBe('https://api.example');
    expect(opened.pathname).toBe(`/api/v1/autonomous/stream/${PRODUCT.id}`);
    expect(opened.searchParams.get('current_price')).toBe('59.5');
    expect(opened.searchParams.get('product_category')).toBe('home_goods');
    expect(init).toMatchObject({ method: 'GET', credentials: 'include' });
  });

  it('sends the bearer token of the Shopify embedded session', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING, DONE]));

    runForDeskLamp();

    await screen.findByText('Scanning 4 competitors');
    expect(calls()[0][1].headers).toMatchObject({ Authorization: 'Bearer shopify-session-token' });
  });

  it('refreshes an expired session and runs, instead of failing with a 401', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(200, { access_token: 'fresh-token', token_type: 'bearer' }))
      .mockResolvedValueOnce(eventStream([SCOUTING, DONE]));

    runForDeskLamp();

    await screen.findByText('Scanning 4 competitors');
    expect(calls().map(([url, init]) => `${init.method} ${new URL(url).pathname}`)).toEqual([
      `GET /api/v1/autonomous/stream/${PRODUCT.id}`,
      'POST /api/v1/auth/refresh',
      `GET /api/v1/autonomous/stream/${PRODUCT.id}`,
    ]);
  });

  it('shows why the run could not start', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(503, { detail: 'The autonomous pipeline is not available: its AI provider is not configured.' })
    );

    runForDeskLamp();

    await screen.findByText('The autonomous pipeline is not available: its AI provider is not configured.');
    screen.getByText('error');
  });

  it('closes the stream when stopped', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING], { open: true }));
    runForDeskLamp();
    await screen.findByText('Scanning 4 competitors');
    const { signal } = calls()[0][1];
    expect(signal?.aborted).toBe(false);

    fireEvent.click(screen.getByRole('button', { name: /Stop Pipeline/ }));

    expect(signal?.aborted).toBe(true);
    screen.getByText('idle');
  });

  it('closes the stream when the page is left', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING], { open: true }));
    const { unmount } = runForDeskLamp();
    await screen.findByText('Scanning 4 competitors');

    unmount();

    expect(calls()[0][1].signal?.aborted).toBe(true);
  });
});

// frontend/app/(dashboard)/alerts/__tests__/crisis-page.test.tsx

/**
 * The Crisis Detector page (/alerts/crisis) reads the analysis stream like the rest of the
 * app, and says why a run did not start.
 *
 * GET /api/v1/crisis/analyze/stream requires sign-in since 2026-12-15 and counts against the
 * user's AI budget. The page asked with a fetch() of its own: cookies only (the Shopify
 * embedded session has a bearer token and no cookie), and without a look at the status. A
 * refused request (401, 429) left the page empty, with the reason only in the console.
 *
 * BUG-544 (2026-12-21): the page sent the product's name, and the server analysed made-up data
 * for it, with or without "Simulate Crisis". The page now sends the selected product's id, the
 * server analyses that product's stored sentiment, and the simulation is left to the demo page.
 * A product with too few mentions gets the server's notice instead of an analysis.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';

vi.mock('@/lib/hooks/use-products', () => ({
  useProducts: () => ({
    data: {
      items: [
        { id: 'prod-001', name: 'Trail Shoe', sku: 'TS-1' },
        { id: 'prod-002', name: 'Rain Jacket', sku: null },
      ],
    },
    isLoading: false,
  }),
}));

import CrisisDetectorPage from '@/app/(dashboard)/alerts/crisis/page';

const API = 'https://api.example';

const MONITORING = { agent: 'monitor', thought_type: 'observation', content: 'Scanning sentiment data' };
const DONE = { done: true };

function eventStream(events: object[]) {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      events.forEach((event) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`)));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

type FetchCall = [input: string, init: RequestInit];

describe('Crisis Detector page', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const runButton = () => screen.getByRole('button', { name: 'Run Analysis' }) as HTMLButtonElement;

  function renderWithProduct(id = 'prod-001') {
    render(<CrisisDetectorPage />);
    fireEvent.change(screen.getByRole('combobox', { name: 'Product' }), { target: { value: id } });
  }

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    removeAllTokens();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    removeAllTokens();
    window.history.replaceState({}, '', '/');
  });

  it('asks for the selected product through the shared client, bearer token included', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([MONITORING, DONE]));
    renderWithProduct();

    fireEvent.click(runButton());
    await screen.findByText('Scanning sentiment data');

    const [url, init] = calls()[0];
    expect(url).toBe(`${API}/api/v1/crisis/analyze/stream?product_id=prod-001`);
    expect(init).toMatchObject({ method: 'GET', credentials: 'include' });
    expect(init.headers).toMatchObject({ Authorization: 'Bearer shopify-session-token' });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says so when the AI budget is spent', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));
    renderWithProduct();

    fireEvent.click(runButton());

    const alert = await screen.findByRole('alert');
    expect(alert.textContent?.trim()).not.toBe('');
    await waitFor(() => expect(runButton().disabled).toBe(false));
  });

  it('shows a failure the stream reports', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([MONITORING, { error: 'Crisis analysis failed.' }]));
    renderWithProduct();

    fireEvent.click(runButton());

    expect((await screen.findByRole('alert')).textContent).toBe('Crisis analysis failed.');
    screen.getByText('Scanning sentiment data');
  });

  it('shows the notice of a product with too few mentions, not as a failure', async () => {
    const notice = 'No mentions of this product were analysed in the last 24 hours, so there is nothing to assess yet.';
    fetchMock.mockResolvedValueOnce(eventStream([{ notice }, DONE]));
    renderWithProduct('prod-002');

    fireEvent.click(runButton());

    expect((await screen.findByRole('status')).textContent).toBe(notice);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(calls()[0][0]).toBe(`${API}/api/v1/crisis/analyze/stream?product_id=prod-002`);
    await waitFor(() => expect(runButton().disabled).toBe(false));
  });

  it('clears the notice when the next run starts', async () => {
    fetchMock
      .mockResolvedValueOnce(eventStream([{ notice: 'Too few mentions.' }, DONE]))
      .mockResolvedValueOnce(eventStream([MONITORING, DONE]));
    renderWithProduct();

    fireEvent.click(runButton());
    await screen.findByRole('status');
    await waitFor(() => expect(runButton().disabled).toBe(false));
    fireEvent.click(runButton());

    await screen.findByText('Scanning sentiment data');
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('offers no crisis simulation: it analyses the product, not made-up data', () => {
    render(<CrisisDetectorPage />);

    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByText('Simulate Crisis')).toBeNull();
  });

  it('does not ask before a product is selected', () => {
    render(<CrisisDetectorPage />);

    expect(runButton().disabled).toBe(true);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

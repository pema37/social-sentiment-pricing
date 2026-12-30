// frontend/app/(dashboard)/trends/__tests__/market-trends-page.test.tsx

/**
 * BUG-294: the Market Trends page asks for its analysis the way the backend serves it, and
 * authenticated like every other API call.
 *
 * backend/api/v1/routes/market_trends_visual/router.py has two analysis routes, both POST only
 * and both behind sign-in: /api/v1/trends-visual/analyze/stream (a JSON body) and
 * /api/v1/trends-visual/analyze/with-image (a multipart form with the chart). The page built
 * its own fetch() calls for a backend replaced on 2026-01-30: a GET with
 * ?product&category&simulate_trend (405) and, with an image, a multipart POST to the JSON
 * route (422). It sent no bearer token, so the Shopify embedded session (no cookie) could not
 * sign in, and it never renewed an expired session.
 *
 * Only fetch is stubbed: the page, its hook, lib/api/market-trends-visual.ts and the API
 * client all run as they do in the browser.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';

// next/image needs the Next.js image configuration; the chart preview only has to appear.
vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span role="img" aria-label={alt} />;
  },
}));

import MarketTrendsPage from '@/app/(dashboard)/trends/page';

const API = 'https://api.example';
const STREAM = '/api/v1/trends-visual/analyze/stream';
const WITH_IMAGE = '/api/v1/trends-visual/analyze/with-image';

// Events as the router sends them (TrendMessage.to_dict(), then {"done": true}).
const OBSERVING = {
  agent: 'observer',
  thought_type: 'observation',
  content: 'Scanning market data for Wireless Earbuds',
  is_final: false,
  metadata: {},
};
const FORECAST = {
  agent: 'forecaster',
  thought_type: 'recommendation',
  content: 'Forecast complete',
  is_final: true,
  metadata: {
    forecast: {
      direction: 'strong_up',
      confidence: 72,
      recommended_action: 'Raise price 3%',
      timing: 'next_2_weeks',
      short_term_change: 4,
    },
    full_analysis: '...',
  },
};
const DONE = { done: true };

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

function analyze() {
  fireEvent.click(screen.getByRole('button', { name: 'Analyze Trends' }));
}

describe('MarketTrendsPage: the way to the AI analysis', () => {
  it("links to the analysis of the merchant's own products, which nothing in the app did", () => {
    render(<MarketTrendsPage />);

    expect(screen.getByRole('link', { name: 'Analyze your own products' }).getAttribute('href')).toBe('/trends/analysis');
  });
});

describe('MarketTrendsPage analysis stream', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const requests = () => calls().map(([url, init]) => `${init.method ?? 'GET'} ${new URL(url).pathname}`);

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

  it('POSTs the analysis as JSON to the stream route with the session cookie', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, FORECAST, DONE]));
    render(<MarketTrendsPage />);

    analyze();

    await screen.findByText('Scanning market data for Wireless Earbuds');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    expect(url).toBe(`${API}${STREAM}`); // no query string: the route reads its body
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(init.headers).toMatchObject({ 'Content-Type': 'application/json' });
    expect(init.headers).not.toHaveProperty('Authorization');
    const body = JSON.parse(init.body as string);
    expect(body).toMatchObject({ product: 'Wireless Earbuds', category: 'electronics' });
    expect(body).not.toHaveProperty('simulate_trend'); // no such input on the backend
    expect(typeof body.sentiment_score).toBe('number');
  });

  it('shows the agents, the forecast and the market data the analysis was given', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, FORECAST, DONE]));
    render(<MarketTrendsPage />);

    analyze();

    await screen.findByText('Market Data Used');
    expect(screen.getByText('Scanning market data for Wireless Earbuds')).toBeTruthy();
    expect(screen.getByText('Forecast complete')).toBeTruthy();
    expect(screen.getByText('strong up')).toBeTruthy();
    expect(screen.getByText('72%')).toBeTruthy();
    expect(screen.getByText('Raise price 3%')).toBeTruthy();
    // The forecaster's JSON names the timeframe "timing".
    expect(screen.getByText('next 2 weeks')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: 'Analyze Trends' })).toBeTruthy();
  });

  it('sends the bearer token of the Shopify embedded session, which has no cookie', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, DONE]));
    render(<MarketTrendsPage />);

    analyze();

    await screen.findByText('Scanning market data for Wireless Earbuds');
    expect(calls()[0][1].headers).toMatchObject({ Authorization: 'Bearer shopify-session-token' });
  });

  it('renews an expired session through the API client and runs, instead of failing with a 401', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(jsonResponse(200, { access_token: 'fresh-token', token_type: 'bearer' }))
      .mockResolvedValueOnce(eventStream([OBSERVING, DONE]));
    render(<MarketTrendsPage />);

    analyze();

    await screen.findByText('Scanning market data for Wireless Earbuds');
    // openStream (lib/api/client.ts) refreshes the session itself, then sends the same body again.
    expect(requests()).toEqual([`POST ${STREAM}`, 'POST /api/v1/auth/refresh', `POST ${STREAM}`]);
    expect(calls()[2][1].headers).toMatchObject({ Authorization: 'Bearer fresh-token' });
    expect(calls()[2][1].body).toBe(calls()[0][1].body);
  });

  it('sends a chosen chart image as a multipart form to the image route', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, DONE]));
    const view = render(<MarketTrendsPage />);
    const chart = new File(['chart-bytes'], 'trend.png', { type: 'image/png' });
    const fileInput = view.container.querySelector('input[type="file"]');
    expect(fileInput).not.toBeNull();
    fireEvent.change(fileInput as HTMLInputElement, { target: { files: [chart] } });
    await screen.findByRole('img', { name: 'Preview' });

    analyze();

    await screen.findByText('Scanning market data for Wireless Earbuds');
    const [url, init] = calls()[0];
    expect(url).toBe(`${API}${WITH_IMAGE}`);
    expect(init.method).toBe('POST');
    // The form sets its own multipart Content-Type (with the boundary).
    expect(init.headers).not.toHaveProperty('Content-Type');
    const form = init.body as FormData;
    expect(form).toBeInstanceOf(FormData);
    expect(form.get('product')).toBe('Wireless Earbuds');
    expect(form.get('category')).toBe('electronics');
    expect(form.get('simulate_trend')).toBeNull();
    expect(form.get('image')).toMatchObject({ name: 'trend.png', type: 'image/png' });
  });

  it('offers the image types the route takes, and no GIF (BUG-720)', () => {
    const { container } = render(<MarketTrendsPage />);

    const picker = container.querySelector<HTMLInputElement>('input[type="file"]');
    expect(picker?.accept).toBe('image/png,image/jpeg,image/webp');
  });

  it('shows why the analysis could not be run', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(503, { detail: 'The AI provider is not configured.' }));
    render(<MarketTrendsPage />);

    analyze();

    expect((await screen.findByRole('alert')).textContent).toContain('The AI provider is not configured.');
    expect(screen.getByRole('button', { name: 'Analyze Trends' })).toBeTruthy();
  });

  it('shows the error the server reports in the stream', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, { error: 'Gemini quota exceeded' }]));
    render(<MarketTrendsPage />);

    analyze();

    expect((await screen.findByRole('alert')).textContent).toContain('Gemini quota exceeded');
    expect(screen.queryByText('Market Data Used')).toBeNull();
  });

  it('Stop ends the analysis and closes the stream', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING], { open: true }));
    render(<MarketTrendsPage />);

    analyze();
    await screen.findByText('Scanning market data for Wireless Earbuds');
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));

    await screen.findByRole('button', { name: 'Analyze Trends' });
    await waitFor(() => expect((calls()[0][1].signal as AbortSignal).aborted).toBe(true));
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

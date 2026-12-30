// frontend/app/demo/market-trends/__tests__/demo-page.test.tsx

/**
 * BUG-714: the demo market trends page asked with a fetch() of its own, without credentials and,
 * without a chart, with a GET the backend does not have. Every run was refused and the page said
 * nothing. It runs on the dashboard's hook (useMarketTrendsVisual) now.
 *
 * Only fetch is stubbed: the page, the hook, lib/api/market-trends-visual.ts and the API client
 * run as they do in the browser.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { SCENARIO_METRICS } from '@/lib/api/market-trends-visual';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import MarketTrendsDemo from '@/app/demo/market-trends/page';

const API = 'https://api.example';

const OBSERVING = { agent: 'observer', thought_type: 'observation', content: 'Volume is flat' };
const forecasted = (forecast: object) => ({
  agent: 'forecaster',
  thought_type: 'recommendation',
  content: 'Forecast ready',
  is_final: true,
  metadata: { forecast },
});
const DONE = { done: true };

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

describe('Demo market trends page', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const runButton = () => screen.getByRole('button', { name: 'Analyze Trends' }) as HTMLButtonElement;
  /** The value under a heading of the forecast. */
  const under = (heading: string) => screen.getByText(heading).nextElementSibling?.textContent;

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    removeAllTokens();
  });

  afterEach(() => {
    cleanup(); // first: a run that is still going must not meet the page without the stand-ins
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    removeAllTokens();
  });

  it('asks through the shared client: a POST with the session cookies and the bearer token', async () => {
    setToken('session-token');
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, DONE]));
    render(<MarketTrendsDemo />);

    fireEvent.change(screen.getByDisplayValue('Neutral (Stable)'), { target: { value: 'bullish' } });
    fireEvent.click(runButton());
    await screen.findByText('Volume is flat');

    const [url, init] = calls()[0];
    expect(url).toBe(`${API}/api/v1/trends-visual/analyze/stream`);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(init.headers).toMatchObject({ Authorization: 'Bearer session-token' });
    expect(JSON.parse(init.body as string)).toEqual({
      product: 'Wireless Earbuds',
      category: 'electronics',
      ...SCENARIO_METRICS.bullish,
    });
  });

  it('sends a chart with the analysis', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, DONE]));
    const { container } = render(<MarketTrendsDemo />);

    const chart = new File(['chart'], 'chart.png', { type: 'image/png' });
    fireEvent.change(container.querySelector('input[type="file"]') as HTMLInputElement, { target: { files: [chart] } });
    fireEvent.click(runButton());
    await screen.findByText('Volume is flat');

    const [url, init] = calls()[0];
    expect(url).toBe(`${API}/api/v1/trends-visual/analyze/with-image`);
    expect((init.body as FormData).get('image')).toBeInstanceOf(File);
    expect((init.body as FormData).get('product')).toBe('Wireless Earbuds');
  });

  it('offers the image types the route takes, and no GIF (BUG-720)', () => {
    const { container } = render(<MarketTrendsDemo />);

    const picker = container.querySelector<HTMLInputElement>('input[type="file"]');
    expect(picker?.accept).toBe('image/png,image/jpeg,image/webp');
  });

  it('shows the messages, the forecast and the market data, and no error', async () => {
    const forecast = {
      direction: 'strong_up',
      confidence: 82,
      recommended_action: 'raise_price',
      timing: 'next_2_weeks',
    };
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, forecasted(forecast), DONE]));
    render(<MarketTrendsDemo />);

    fireEvent.click(runButton());

    await screen.findByText('Forecast ready');
    expect(under('Direction')).toBe('strong up');
    expect(under('Confidence')).toBe('82%');
    expect(under('Action')).toBe('raise price');
    expect(under('Timeframe')).toBe('next 2 weeks');
    expect(await screen.findByText('Market Data Used')).toBeTruthy();
    expect(screen.getByText(SCENARIO_METRICS.neutral.volume_24h.toLocaleString())).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows a dash for what the forecaster left out', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([forecasted({ direction: 'up', confidence: 'high' }), DONE]));
    render(<MarketTrendsDemo />);

    fireEvent.click(runButton());

    await screen.findByText('Forecast ready');
    expect(under('Direction')).toBe('up');
    expect([under('Confidence'), under('Action'), under('Timeframe')]).toEqual(['—', '—', '—']);
  });

  it('says why a run was refused', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));
    render(<MarketTrendsDemo />);

    fireEvent.click(runButton());

    expect((await screen.findByRole('alert')).textContent).toBe('Too many requests. Please try again later.');
  });

  it('shows no error for a run stopped with the button', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING], { open: true }));
    render(<MarketTrendsDemo />);

    fireEvent.click(runButton());
    await screen.findByText('Volume is flat');
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));

    await waitFor(() => expect(runButton()).toBeTruthy());
    expect(screen.queryByRole('alert')).toBeNull();
    expect((calls()[0][1].signal as AbortSignal).aborted).toBe(true);
  });
});

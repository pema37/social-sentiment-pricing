// frontend/app/demo/market-intelligence/__tests__/demo-page.test.tsx

/**
 * The demo Market Intelligence page.
 *
 * BUG-653 (2026-12-23): it offered a currency (USD, EUR, GBP, CAD) that was never sent, and printed
 * every price with "$": 100 euros were analyzed as $100.00.
 * BUG-714: it asked with a fetch() of its own, without credentials. The route requires sign-in, so
 * every run was refused. It runs on the dashboard's hook (useMarketIntelligence) now.
 *
 * Only fetch is stubbed: the page, the hook, lib/api/market-intelligence.ts and the API client run
 * as they do in the browser.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import MarketIntelligenceDemo from '@/app/demo/market-intelligence/page';

const API = 'https://api.example';

const SCOUTED = {
  agent: 'scout',
  thought_type: 'observation',
  content: 'Gathered 1 source',
  is_final: true,
  metadata: { sources: [{ title: 'Shoe Store', url: 'https://shoes.example/a' }] },
};
const RECOMMENDATION = {
  recommended_price: 104.5,
  currency: 'EUR',
  confidence: 0.8,
  price_range_low: 99,
  price_range_high: 110,
  risk_level: 'low',
  strategy: 'Premium hold',
  reasoning: 'Most stores sell it at 105.',
  key_factors: [],
  price_change_percent: 4.5,
  sources_used: 2,
};
const recommended = (recommendation: object | null) => ({
  agent: 'strategist',
  thought_type: 'recommendation',
  content: 'Strategist done',
  is_final: true,
  metadata: { recommendation },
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

describe('Demo Market Intelligence page', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const runButton = () => screen.getByRole('button', { name: 'Analyze Market' }) as HTMLButtonElement;

  /** Fills in the form, runs the analysis and returns the page. */
  function analyze(response: Response) {
    fetchMock.mockResolvedValueOnce(response);
    const page = render(<MarketIntelligenceDemo />);
    fireEvent.change(screen.getByPlaceholderText('e.g., Nike Air Max 90'), { target: { value: 'Air Max 90' } });
    fireEvent.change(screen.getByLabelText('Current Price'), { target: { value: '100' } });
    fireEvent.change(screen.getByLabelText('Currency'), { target: { value: 'EUR' } });
    fireEvent.click(runButton());
    return page;
  }

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    // jsdom has no scrollIntoView; the page calls it as events arrive.
    Element.prototype.scrollIntoView = vi.fn();
    removeAllTokens();
  });

  afterEach(() => {
    cleanup(); // first: a run that is still going must not meet the page without the stand-ins
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    Reflect.deleteProperty(Element.prototype, 'scrollIntoView');
    removeAllTokens();
  });

  it('asks through the shared client: the session cookies and the bearer token', async () => {
    setToken('session-token');
    analyze(eventStream([SCOUTED, DONE]));

    await screen.findByText('Gathered 1 source');

    const [url, init] = calls()[0];
    expect(url).toBe(`${API}/api/v1/market-intelligence/analyze`);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(init.headers).toMatchObject({ Authorization: 'Bearer session-token' });
    expect(screen.getByRole('link', { name: /Shoe Store/ }).getAttribute('href')).toBe('https://shoes.example/a');
  });

  it('sends the currency and shows the recommendation in it', async () => {
    analyze(eventStream([SCOUTED, recommended(RECOMMENDATION), DONE]));

    expect(await screen.findByText('€104.50')).toBeTruthy();
    expect(screen.getByText('€99.00')).toBeTruthy();
    expect(screen.getByText('€110.00')).toBeTruthy();
    expect(JSON.parse(calls()[0][1].body as string)).toEqual({
      product_name: 'Air Max 90',
      current_price: 100,
      currency: 'EUR',
    });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it.each([
    ['low', 'text-green-400'],
    ['medium', 'text-amber-400'],
    ['high', 'text-red-400'],
    ['unknown', 'text-gray-400'],
  ])('shows a %s risk in the colour %s', async (risk_level, colour) => {
    analyze(eventStream([recommended({ ...RECOMMENDATION, risk_level }), DONE]));

    expect((await screen.findByText(risk_level)).className).toContain(colour);
  });

  it.each([
    ['inside its range', {}, '50%'],
    ['above it', { recommended_price: 200 }, '100%'],
    ['below it', { recommended_price: 1 }, '0%'],
    ['without a range', { price_range_low: undefined, price_range_high: undefined }, '50%'],
  ])('keeps the marker on the bar for a price %s', async (_case, changed, left) => {
    const { container } = analyze(eventStream([recommended({ ...RECOMMENDATION, ...changed }), DONE]));

    await screen.findByText('Pricing Recommendation');
    expect(container.querySelector<HTMLElement>('[style*="left"]')?.style.left).toBe(left);
    expect(container.textContent).not.toContain('NaN');
  });

  it('shows no card without a recommendation', async () => {
    analyze(eventStream([recommended(null), DONE]));

    await screen.findByText('Strategist done');
    expect(screen.queryByText('Pricing Recommendation')).toBeNull();
  });

  it('says why a run was refused, also when the reason is a list (422)', async () => {
    const detail = [{ type: 'less_than_equal', loc: ['body', 'current_price'], msg: 'Input should be less than 5' }];
    analyze(jsonResponse(422, { detail }));

    expect((await screen.findByRole('alert')).textContent).toBe('ErrorInput should be less than 5');
  });

  it('refuses in the form a price the route refuses', () => {
    render(<MarketIntelligenceDemo />);
    fireEvent.change(screen.getByPlaceholderText('e.g., Nike Air Max 90'), { target: { value: 'Air Max 90' } });
    fireEvent.change(screen.getByLabelText('Current Price'), { target: { value: '0' } });

    expect(screen.getByRole('alert').textContent).toContain('The current price must be a number from 0.01');
    expect(runButton().disabled).toBe(true);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('shows no error for a run stopped with the button', async () => {
    analyze(eventStream([SCOUTED], { open: true }));

    await screen.findByText('Gathered 1 source');
    fireEvent.click(screen.getByRole('button', { name: /Stop Analysis/ }));

    await waitFor(() => expect(runButton()).toBeTruthy());
    expect(screen.queryByRole('alert')).toBeNull();
    expect((calls()[0][1].signal as AbortSignal).aborted).toBe(true);
  });
});

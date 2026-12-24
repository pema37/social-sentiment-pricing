// frontend/app/(dashboard)/analytics/market/__tests__/market-intelligence-page.test.tsx

/**
 * R9-H: the dashboard Market Intelligence page.
 *
 * It opened the analysis stream with its own fetch() (the session cookie only: no bearer, so
 * not inside the Shopify admin, where the app is framed and no cookie is sent) and showed
 * nothing when the stream ended early. It now runs on marketIntelligenceApi.streamAnalysis
 * through useMarketIntelligence, shows each failure (role="alert") and checks the route's
 * bounds before sending.
 *
 * Only fetch and the products hook are stubbed: the page, its components, its hook,
 * lib/api/market-intelligence.ts and the API client run as they do in the browser. The fields
 * are found by placeholder, so the same tests also ran against the page before the change.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';

const productsState = vi.hoisted(() => ({
  data: {
    items: [{ id: 'p1', name: 'Air Max 90', sku: 'AM-90', current_price: 130, base_price: 120, category: 'Shoes' }],
  } as { items: object[] } | undefined,
  isLoading: false,
}));

vi.mock('@/lib/hooks/use-products', () => ({ useProducts: () => productsState }));

import MarketIntelligencePage from '@/app/(dashboard)/analytics/market/page';

const API = 'https://api.example';
const STREAM = '/api/v1/market-intelligence/analyze';

// Frames as the route sends them (AgentEvent.to_dict, then {"done": true}).
const SCOUTED = {
  agent: 'scout',
  thought_type: 'observation',
  content: 'Gathered 2 sources from live web data',
  is_final: true,
  metadata: {
    scout_context: '...',
    sources: [
      { title: 'Shoe Store', url: 'https://shoes.example/air-max' },
      { title: 'Bad link', url: 'javascript:alert(1)' },
    ],
    total_sources: 2,
  },
};
const RECOMMENDED = {
  agent: 'strategist',
  thought_type: 'recommendation',
  content: 'Pricing recommendation ready',
  is_final: true,
  metadata: {
    recommendation: {
      recommended_price: 124.99,
      confidence: 0.7,
      price_range_low: 115,
      price_range_high: 135,
      risk_level: 'low',
      strategy: 'Competitive match',
      reasoning: 'Most stores sell it at 125.',
      key_factors: ['Price parity'],
      price_change_percent: -3.9,
      sources_used: 2,
    },
    sources: [],
  },
};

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

function type(placeholder: string, value: string) {
  fireEvent.change(screen.getByPlaceholderText(placeholder), { target: { value } });
}

function analyzeButton(): HTMLButtonElement {
  return screen.getByRole('button', { name: 'Analyze Market' }) as HTMLButtonElement;
}

describe('MarketIntelligencePage', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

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
  });

  it('streams the analysis through the API client and shows the sources and the recommendation', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTED, RECOMMENDED, { done: true }]));
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', ' Air Max 90 ');
    type('129.99', '130');
    type('e.g., Nike', 'Nike');
    type('e.g., Air cushioning, Retro design, Leather upper', 'Air, , Retro');
    fireEvent.click(analyzeButton());

    await screen.findByText('Most stores sell it at 125.');
    expect(screen.getByText('Gathered 2 sources from live web data')).toBeTruthy();
    expect(screen.getByText('$124.99')).toBeTruthy();
    expect(screen.getByText('Based on 2 live web sources')).toBeTruthy();
    // Only the http(s) source is linked.
    expect(screen.getByText('Sources (1)')).toBeTruthy();
    expect(screen.getByRole('link', { name: /Shoe Store/ }).getAttribute('href')).toBe('https://shoes.example/air-max');
    expect(screen.queryByText('Bad link')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    expect(url).toBe(`${API}${STREAM}`);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(init.headers).toMatchObject({ 'Content-Type': 'application/json' });
    expect(JSON.parse(init.body as string)).toEqual({
      product_name: 'Air Max 90',
      current_price: 130,
      currency: 'USD',
      brand: 'Nike',
      features: ['Air', 'Retro'],
    });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Reset' })).toBeTruthy());
  });

  it('sends the currency the merchant chose and shows the recommendation in it (BUG-653)', async () => {
    const { recommendation } = RECOMMENDED.metadata;
    const inEuros = { ...RECOMMENDED, metadata: { recommendation: { ...recommendation, currency: 'EUR' }, sources: [] } };
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTED, inEuros, { done: true }]));
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', 'Air Max 90');
    type('129.99', '130');
    fireEvent.change(screen.getByRole('combobox', { name: 'Currency' }), { target: { value: 'EUR' } });
    fireEvent.click(analyzeButton());

    await screen.findByText('€124.99');
    expect(screen.getByText('€115.00')).toBeTruthy();
    expect(screen.getByText('€135.00')).toBeTruthy();
    expect(JSON.parse(calls()[0][1].body as string)).toEqual({
      product_name: 'Air Max 90',
      current_price: 130,
      currency: 'EUR',
    });
  });

  it('sends the bearer token the client holds (the Shopify admin session has no cookie)', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTED, { done: true }]));
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', 'Air Max 90');
    fireEvent.click(analyzeButton());

    await screen.findByText('Gathered 2 sources from live web data');
    expect(calls()[0][1].headers).toMatchObject({ Authorization: 'Bearer shopify-session-token' });
  });

  it('shows the AI budget refusal (429) with its text', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', 'Air Max 90');
    fireEvent.click(analyzeButton());

    expect((await screen.findByRole('alert')).textContent).toContain('Too many requests. Please try again later.');
  });

  it('shows the 503 text when web search is not configured', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(503, { detail: 'Market Intelligence not available — YOUCOM_API_KEY not configured.' })
    );
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', 'Air Max 90');
    fireEvent.click(analyzeButton());

    expect((await screen.findByRole('alert')).textContent).toContain('Market Intelligence not available');
  });

  it('shows the error the server reports inside the stream', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTED, { error: 'Market analysis failed.' }]));
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', 'Air Max 90');
    fireEvent.click(analyzeButton());

    expect((await screen.findByRole('alert')).textContent).toContain('Market analysis failed.');
    expect(screen.getByText('Gathered 2 sources from live web data')).toBeTruthy();
  });

  it('shows an interrupted stream as an error', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTED]));
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', 'Air Max 90');
    fireEvent.click(analyzeButton());

    expect((await screen.findByRole('alert')).textContent).toContain('The analysis stopped before it finished.');
  });

  it('refuses more than 20 features in the form, and sends nothing', () => {
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', 'Air Max 90');
    type('e.g., Air cushioning, Retro design, Leather upper', Array.from({ length: 21 }, (_, i) => `f${i}`).join(','));

    expect(screen.getByRole('alert').textContent).toContain('Too many key features (at most 20).');
    expect(analyzeButton().disabled).toBe(true);
    fireEvent.click(analyzeButton());
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('refuses a product name over 200 characters in the form', () => {
    render(<MarketIntelligencePage />);

    type('e.g., Nike Air Max 90', 'x'.repeat(201));

    expect(screen.getByRole('alert').textContent).toContain('The product name is too long (at most 200 characters).');
    expect(analyzeButton().disabled).toBe(true);
  });

  it('pre-fills the name, the price and the category from the catalog', () => {
    render(<MarketIntelligencePage />);

    fireEvent.change(screen.getByRole('combobox', { name: /Pre-fill from your catalog/ }), { target: { value: 'p1' } });

    expect((screen.getByPlaceholderText('e.g., Nike Air Max 90') as HTMLInputElement).value).toBe('Air Max 90');
    expect((screen.getByPlaceholderText('129.99') as HTMLInputElement).value).toBe('130');
    expect((screen.getByPlaceholderText('e.g., Running Shoes') as HTMLInputElement).value).toBe('Shoes');
  });
});

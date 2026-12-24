// frontend/lib/api/__tests__/market-intelligence.test.ts

/**
 * R9-H: the market intelligence API (lib/api/market-intelligence.ts).
 *
 * POST /api/v1/market-intelligence/analyze (backend/api/v1/routes/market_intelligence.py)
 * requires sign-in, counts against the user's AI budget (429), answers 503 when web search is
 * not configured and 422 for a request over its bounds. The page read it with a fetch() of its
 * own: the session cookie only, no bearer, so not inside the Shopify admin.
 *
 * Only fetch is stubbed, so the session refresh after a 401 is a fetch call of its own.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import {
  MARKET_ANALYSIS_FAILED,
  MARKET_INTELLIGENCE_STREAM,
  marketIntelligenceApi,
  marketIntelligenceBody,
  parseMarketEvents,
  parseMarketRecommendation,
  parseMarketSources,
  type MarketIntelligenceEvent,
  type MarketIntelligenceRequest,
} from '@/lib/api/market-intelligence';

const API = 'http://localhost:8000';
const STREAM_URL = `${API}${MARKET_INTELLIGENCE_STREAM}`;
const REFRESH_URL = `${API}/api/v1/auth/refresh`;

const REQUEST: MarketIntelligenceRequest = {
  productName: 'Air Max 90',
  currentPrice: 130,
  currency: 'EUR',
  brand: 'Nike',
  category: 'Shoes',
  features: ['Air', 'Retro'],
};

const SEARCHING = { agent: 'scout', thought_type: 'observation', content: 'Found 3 sources', is_final: false, metadata: null };
const SCOUTED = {
  agent: 'scout',
  thought_type: 'observation',
  content: 'Gathered 3 sources',
  is_final: true,
  metadata: { scout_context: '...', sources: [{ title: 'Store', url: 'https://store.example/a' }], total_sources: 3 },
};
const REC = {
  recommended_price: 125,
  currency: 'EUR',
  confidence: 0.7,
  price_range_low: 110,
  price_range_high: 140,
  risk_level: 'low',
  strategy: 'Match',
  reasoning: 'Parity',
  key_factors: ['Parity'],
  price_change_percent: -3.8,
  sources_used: 1,
};
const RECOMMENDED = {
  agent: 'strategist',
  thought_type: 'recommendation',
  content: 'Pricing recommendation ready',
  is_final: true,
  metadata: { recommendation: REC, sources: [] },
};
const DONE = { done: true };

function eventStream(events: (object | string)[], { open = false } = {}) {
  const encoder = new TextEncoder();
  const cancelled = vi.fn();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      events.forEach((event) =>
        controller.enqueue(encoder.encode(`data: ${typeof event === 'string' ? event : JSON.stringify(event)}\n\n`))
      );
      if (!open) controller.close();
    },
    cancel: cancelled,
  });
  return { response: new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }), cancelled };
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

type FetchCall = [input: string, init: RequestInit];

describe('marketIntelligenceApi.streamAnalysis', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  async function collect(request: MarketIntelligenceRequest = REQUEST) {
    const events: MarketIntelligenceEvent[] = [];
    await marketIntelligenceApi.streamAnalysis(request, { onEvent: (event) => events.push(event) });
    return events;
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

  it('POSTs the product as JSON, with the session cookies', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();

    const [url, init] = calls()[0];
    expect(url).toBe(STREAM_URL);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include', cache: 'no-store' });
    expect(init.headers).toEqual({ Accept: 'text/event-stream', 'Content-Type': 'application/json' });
    expect(JSON.parse(init.body as string)).toEqual({
      product_name: 'Air Max 90',
      current_price: 130,
      currency: 'EUR',
      brand: 'Nike',
      category: 'Shoes',
      features: ['Air', 'Retro'],
    });
  });

  it('sends the bearer token the client holds (the Shopify embedded session has no cookie)', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect({ productName: 'Mug' });

    expect(calls()[0][1].headers).toMatchObject({ Authorization: 'Bearer shopify-session-token' });
    expect(JSON.parse(calls()[0][1].body as string)).toEqual({ product_name: 'Mug' });
  });

  it('reads the events in order: messages, the sources, the recommendation, the end', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SEARCHING, SCOUTED, RECOMMENDED, DONE]).response);

    expect(await collect()).toEqual([
      { type: 'message', agent: 'scout', content: 'Found 3 sources', thoughtType: 'observation', isFinal: false },
      { type: 'message', agent: 'scout', content: 'Gathered 3 sources', thoughtType: 'observation', isFinal: true },
      { type: 'sources', sources: [{ title: 'Store', url: 'https://store.example/a' }] },
      {
        type: 'message',
        agent: 'strategist',
        content: 'Pricing recommendation ready',
        thoughtType: 'recommendation',
        isFinal: true,
      },
      { type: 'recommendation', recommendation: REC },
      { type: 'done' },
    ]);
  });

  it('passes on the failure the stream reports, with the route text', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SEARCHING, { error: 'Market analysis failed.' }]).response);

    expect((await collect()).at(-1)).toEqual({ type: 'error', message: 'Market analysis failed.' });
  });

  it('rejects with the rate limit text when the AI budget is spent', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));

    const reading = collect();

    await expect(reading).rejects.toBeInstanceOf(ApiError);
    await expect(reading).rejects.toMatchObject({
      status: 429,
      code: ErrorCodes.RATE_LIMIT,
      message: 'Too many requests. Please try again later.',
    });
  });

  it('rejects with the route text when web search is not configured (503)', async () => {
    const detail = 'Market Intelligence not available — YOUCOM_API_KEY not configured.';
    fetchMock.mockResolvedValueOnce(jsonResponse(503, { detail }));

    await expect(collect()).rejects.toMatchObject({ status: 503, message: detail });
  });

  it('rejects with the validation text of a request the route refuses (422)', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(422, {
        detail: [{ type: 'too_long', loc: ['body', 'features'], msg: 'List should have at most 20 items after validation' }],
      })
    );

    await expect(collect()).rejects.toMatchObject({
      status: 422,
      message: 'List should have at most 20 items after validation',
    });
  });

  it('on a 401 refreshes the session through the client, then sends the same body once more', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(200, { access_token: 'fresh-token', token_type: 'bearer' }))
      .mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();

    expect(calls().map(([url, init]) => `${init.method} ${url}`)).toEqual([
      `POST ${STREAM_URL}`,
      `POST ${REFRESH_URL}`,
      `POST ${STREAM_URL}`,
    ]);
    expect(calls()[2][1].headers).toMatchObject({ Authorization: 'Bearer fresh-token' });
    expect(calls()[2][1].body).toBe(calls()[0][1].body);
  });

  it('rejects with an authentication error for a visitor who is not signed in', async () => {
    window.history.replaceState({}, '', '/login');
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Refresh token missing' }));

    await expect(collect()).rejects.toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
  });

  it('rejects with the abort, not an API error, when stopped: nothing more is delivered', async () => {
    const { response, cancelled } = eventStream([SCOUTED], { open: true });
    fetchMock.mockResolvedValueOnce(response);
    const controller = new AbortController();
    const events: MarketIntelligenceEvent[] = [];

    const failure: unknown = await marketIntelligenceApi
      .streamAnalysis(REQUEST, {
        signal: controller.signal,
        onEvent: (event) => {
          events.push(event);
          controller.abort();
        },
      })
      .catch((error: unknown) => error);

    expect(failure).not.toBeInstanceOf(ApiError);
    expect(events.map((event) => event.type)).toEqual(['message']);
    expect(cancelled).toHaveBeenCalled();
  });
});

describe('marketIntelligenceBody', () => {
  it('leaves out the optional fields without a value', () => {
    expect(
      marketIntelligenceBody({ productName: 'Mug', currentPrice: null, brand: '', category: '', features: [] })
    ).toEqual({ product_name: 'Mug' });
  });
});

describe('parseMarketEvents', () => {
  it('reads the end, and a failure with a text even when the server sent none', () => {
    expect(parseMarketEvents('{"done": true}')).toEqual([{ type: 'done' }]);
    expect(parseMarketEvents('{"error": 1}')).toEqual([{ type: 'error', message: MARKET_ANALYSIS_FAILED }]);
  });

  it('has no recommendation event for the Strategist failure (recommendation null)', () => {
    const failed = { ...RECOMMENDED, content: 'Strategist phase encountered an error', metadata: { recommendation: null, sources: [] } };
    expect(parseMarketEvents(JSON.stringify(failed)).map((e) => e.type)).toEqual(['message']);
  });

  it('takes sources only from the Scout last frame', () => {
    expect(parseMarketEvents(JSON.stringify({ ...SCOUTED, is_final: false })).map((e) => e.type)).toEqual(['message']);
  });

  it('returns nothing for anything else', () => {
    expect(parseMarketEvents('not json')).toEqual([]);
    expect(parseMarketEvents('null')).toEqual([]);
    expect(parseMarketEvents('{"agent": "pipeline", "content": "x"}')).toEqual([]);
    expect(parseMarketEvents('{"agent": "scout", "content": 3}')).toEqual([]);
  });
});

describe('parseMarketSources', () => {
  it('keeps http(s) addresses only, titled by the address when untitled', () => {
    expect(
      parseMarketSources({
        sources: [
          { title: 'A', url: 'https://a.example/' },
          { title: '', url: 'http://b.example/x' },
          { title: 'Script', url: 'javascript:alert(1)' },
          { title: 'Data', url: 'data:text/html,hi' },
          { title: 'Relative', url: '/x' },
          'https://c.example/',
          null,
        ],
      })
    ).toEqual([
      { title: 'A', url: 'https://a.example/' },
      { title: 'http://b.example/x', url: 'http://b.example/x' },
    ]);
  });

  it('is null without a list', () => {
    expect(parseMarketSources({})).toBeNull();
    expect(parseMarketSources(null)).toBeNull();
  });
});

describe('parseMarketRecommendation', () => {
  it('reads numbers sent as texts and fills what is missing', () => {
    expect(parseMarketRecommendation({ recommendation: { recommended_price: '50', confidence: -2, sources_used: '2.6' } })).toEqual({
      recommended_price: 50,
      currency: 'USD',
      confidence: 0,
      price_range_low: 50,
      price_range_high: 50,
      risk_level: 'unknown',
      strategy: '',
      reasoning: '',
      key_factors: [],
      price_change_percent: 0,
      sources_used: 3,
    });
  });

  it.each([
    ['CAD', 'CAD'],
    ['eur', 'EUR'],
    ['€', 'USD'],
    ['EURO', 'USD'],
    [978, 'USD'],
    [null, 'USD'],
  ])('reads the currency %s as %s: the card prints prices in it', (sent, read) => {
    const recommendation = parseMarketRecommendation({ recommendation: { recommended_price: 50, currency: sent } });

    expect(recommendation?.currency).toBe(read);
  });

  it('has no recommendation without a price', () => {
    expect(parseMarketRecommendation({ recommendation: { confidence: 0.5 } })).toBeNull();
    expect(parseMarketRecommendation({ recommendation: 'x' })).toBeNull();
  });
});

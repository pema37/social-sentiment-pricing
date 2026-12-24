// frontend/lib/api/__tests__/visual-pricing.test.ts

/**
 * R9-H: the visual pricing API (lib/api/visual-pricing.ts).
 *
 * POST /api/v1/visual-pricing/analyze (backend/api/v1/routes/visual_pricing.py) requires
 * sign-in, counts against the user's AI budget (429), checks the screenshot (400) and the
 * texts and the price (422) before the stream starts. The page read it with a fetch() of its
 * own: the session cookie only, no bearer, so not inside the Shopify admin.
 *
 * The stream is opened by the shared client (openStream in lib/api/client.ts) and read by
 * readEventStream (lib/api/event-stream.ts). Only fetch is stubbed, so the session refresh
 * after a 401 (POST /api/v1/auth/refresh) is a fetch call of its own.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import {
  VISUAL_PRICING_ANALYSIS_FAILED,
  VISUAL_PRICING_STREAM,
  parseVisualPricingEvents,
  parseVisualPricingRecommendation,
  visualPricingApi,
  type VisualPricingEvent,
  type VisualPricingRequest,
} from '@/lib/api/visual-pricing';

const API = 'http://localhost:8000';
const STREAM_URL = `${API}${VISUAL_PRICING_STREAM}`;
const REFRESH_URL = `${API}/api/v1/auth/refresh`;

const SHOT = new File([new Uint8Array([137, 80, 78, 71])], 'shot.png', { type: 'image/png' });

const REQUEST: VisualPricingRequest = {
  screenshot: SHOT,
  productName: 'Trail Shoe',
  productPrice: 99.5,
  productCurrency: 'EUR',
  productFeatures: 'Light, Waterproof',
};

// Frames as the route sends them (agent_message_to_dict), then {"done": true}.
const SCOUTING = { agent: 'scout', thought_type: 'observation', content: 'Reading', is_final: false, metadata: null };
const RECOMMENDED = {
  agent: 'strategist',
  thought_type: 'recommendation',
  content: 'Done: 89.99',
  is_final: true,
  metadata: {
    recommendation: {
      recommended_price: 89.99,
      currency: 'EUR',
      confidence: 0.8,
      strategy: 'decrease',
      risk_level: 'low',
      price_change_percent: -9.5,
      key_factors: ['Promo'],
      reasoning: 'Cheaper competitor',
    },
  },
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

function fieldsOf(init: RequestInit): [string, string][] {
  expect(init.body).toBeInstanceOf(FormData);
  return Array.from((init.body as FormData).entries()).map(([name, value]) => [
    name,
    typeof value === 'string' ? value : `file ${value.name} ${value.type} ${value.size}`,
  ]);
}

describe('visualPricingApi.streamAnalysis', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  async function collect(request: VisualPricingRequest = REQUEST) {
    const events: VisualPricingEvent[] = [];
    await visualPricingApi.streamAnalysis(request, { onEvent: (event) => events.push(event) });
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

  it('POSTs the screenshot and the product as the route form, with the session cookies', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    expect(url).toBe(STREAM_URL);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include', cache: 'no-store' });
    // No Content-Type: fetch() gives the form its own, with the boundary.
    expect(init.headers).toEqual({ Accept: 'text/event-stream' });
    expect(fieldsOf(init)).toEqual([
      ['screenshot', 'file shot.png image/png 4'],
      ['product_name', 'Trail Shoe'],
      ['product_price', '99.5'],
      ['product_currency', 'EUR'],
      ['product_features', 'Light, Waterproof'],
    ]);
  });

  it('sends the bearer token the client holds (the Shopify embedded session has no cookie)', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();

    expect(calls()[0][1].headers).toEqual({
      Accept: 'text/event-stream',
      Authorization: 'Bearer shopify-session-token',
    });
  });

  it('reads the events in order: messages, the recommendation after its message, the end', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING, RECOMMENDED, DONE]).response);

    expect(await collect()).toEqual([
      { type: 'message', agent: 'scout', content: 'Reading', thoughtType: 'observation', isFinal: false },
      { type: 'message', agent: 'strategist', content: 'Done: 89.99', thoughtType: 'recommendation', isFinal: true },
      {
        type: 'recommendation',
        recommendation: {
          recommended_price: 89.99,
          currency: 'EUR',
          confidence: 0.8,
          strategy: 'decrease',
          risk_level: 'low',
          price_change_percent: -9.5,
          key_factors: ['Promo'],
          reasoning: 'Cheaper competitor',
        },
      },
      { type: 'done' },
    ]);
  });

  it('passes on the failure the stream reports, with the route text', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING, { error: 'Analysis failed. Please try again.' }]).response);

    expect((await collect()).at(-1)).toEqual({ type: 'error', message: 'Analysis failed. Please try again.' });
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
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['File must be an image (PNG, JPEG, WebP, or GIF)'],
    ['Image too large. Maximum size is 10MB.'],
  ])('rejects with the text of a screenshot the route refuses (400): %s', async (detail) => {
    fetchMock.mockResolvedValueOnce(jsonResponse(400, { detail }));

    await expect(collect()).rejects.toMatchObject({ status: 400, message: detail });
  });

  it('rejects with the validation text of a field the route refuses (422)', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(422, {
        detail: [{ type: 'greater_than', loc: ['body', 'product_price'], msg: 'Input should be greater than 0' }],
      })
    );

    await expect(collect()).rejects.toMatchObject({ status: 422, message: 'Input should be greater than 0' });
  });

  it('on a 401 refreshes the session through the client, then sends the same form once more', async () => {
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
    expect(fieldsOf(calls()[2][1])).toEqual(fieldsOf(calls()[0][1]));
  });

  it('rejects with an authentication error for a visitor who is not signed in', async () => {
    window.history.replaceState({}, '', '/login'); // the client does not navigate away from /login
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Refresh token missing' }));

    await expect(collect()).rejects.toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
  });

  it('rejects with the abort, not an API error, when stopped: nothing more is delivered', async () => {
    const { response, cancelled } = eventStream([RECOMMENDED], { open: true });
    fetchMock.mockResolvedValueOnce(response);
    const controller = new AbortController();
    const events: VisualPricingEvent[] = [];

    const failure: unknown = await visualPricingApi
      .streamAnalysis(REQUEST, {
        signal: controller.signal,
        onEvent: (event) => {
          events.push(event);
          controller.abort();
        },
      })
      .catch((error: unknown) => error);

    expect(failure).not.toBeInstanceOf(ApiError);
    // The frame's recommendation is not delivered after the stop.
    expect(events.map((event) => event.type)).toEqual(['message']);
    expect(cancelled).toHaveBeenCalled();
  });
});

describe('parseVisualPricingEvents', () => {
  it('reads the end, and a failure with a text even when the server sent none', () => {
    expect(parseVisualPricingEvents('{"done": true}')).toEqual([{ type: 'done' }]);
    expect(parseVisualPricingEvents('{"error": true}')).toEqual([
      { type: 'error', message: VISUAL_PRICING_ANALYSIS_FAILED },
    ]);
    expect(parseVisualPricingEvents('{"error": "  "}')).toEqual([
      { type: 'error', message: VISUAL_PRICING_ANALYSIS_FAILED },
    ]);
  });

  it('takes the recommendation only from the Strategist last frame', () => {
    const notFinal = { ...RECOMMENDED, is_final: false };
    const notStrategist = { ...RECOMMENDED, agent: 'analyst' };
    expect(parseVisualPricingEvents(JSON.stringify(notFinal)).map((e) => e.type)).toEqual(['message']);
    expect(parseVisualPricingEvents(JSON.stringify(notStrategist)).map((e) => e.type)).toEqual(['message']);
  });

  it('returns nothing for anything else', () => {
    expect(parseVisualPricingEvents('')).toEqual([]);
    expect(parseVisualPricingEvents('not json')).toEqual([]);
    expect(parseVisualPricingEvents('[1]')).toEqual([]);
    expect(parseVisualPricingEvents('{"agent": "crawler", "content": "x"}')).toEqual([]);
    expect(parseVisualPricingEvents('{"agent": "scout", "content": ""}')).toEqual([]);
    expect(parseVisualPricingEvents('{"done": false}')).toEqual([]);
  });
});

describe('parseVisualPricingRecommendation', () => {
  it('reads numbers sent as texts and fills what is missing', () => {
    expect(
      parseVisualPricingRecommendation({ recommendation: { recommended_price: '42.5', confidence: '1.7' } })
    ).toEqual({
      recommended_price: 42.5,
      currency: 'USD',
      confidence: 1,
      reasoning: '',
      price_change_percent: 0,
      strategy: '',
      risk_level: 'unknown',
      key_factors: [],
    });
  });

  it.each([
    ['GBP', 'GBP'],
    ['cad', 'CAD'],
    ['€', 'USD'], // Intl.NumberFormat throws for anything but three letters
    ['', 'USD'],
    [undefined, 'USD'],
    [7, 'USD'],
  ])('reads the currency %s as %s (BUG-623)', (currency, expected) => {
    const recommendation = { recommended_price: 1, currency };
    expect(parseVisualPricingRecommendation({ recommendation })?.currency).toBe(expected);
  });

  it('keeps only the texts of the key factors', () => {
    expect(
      parseVisualPricingRecommendation({ recommendation: { recommended_price: 1, key_factors: ['a', 2, null, ''] } })
        ?.key_factors
    ).toEqual(['a']);
  });

  it('has no recommendation without a price', () => {
    expect(parseVisualPricingRecommendation({ recommendation: { recommended_price: 'n/a' } })).toBeNull();
    expect(parseVisualPricingRecommendation({ recommendation: null })).toBeNull();
    expect(parseVisualPricingRecommendation(null)).toBeNull();
  });
});

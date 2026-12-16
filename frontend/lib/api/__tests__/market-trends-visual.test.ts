// frontend/lib/api/__tests__/market-trends-visual.test.ts

/**
 * BUG-294: the market trends analysis API (lib/api/market-trends-visual.ts).
 *
 * The routes (backend/api/v1/routes/market_trends_visual/router.py) take POST only, behind
 * sign-in, and answer a server-sent event stream:
 *   /api/v1/trends-visual/analyze/stream      JSON body (MarketDataInput)
 *   /api/v1/trends-visual/analyze/with-image  multipart form: the same fields and `image`
 *
 * The stream is opened by the shared client (openStream in lib/api/client.ts, with method POST)
 * and read by readEventStream (lib/api/event-stream.ts). Only fetch is stubbed (not MSW), so
 * the session refresh after a 401 (POST /api/v1/auth/refresh) is a fetch call of its own.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { ApiError, api } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { getBearerToken, removeAllTokens, setToken } from '@/lib/auth/token';
import {
  MARKET_TRENDS_IMAGE_STREAM,
  MARKET_TRENDS_STREAM,
  SCENARIO_METRICS,
  marketTrendsInput,
  marketTrendsVisualApi,
  parseTrendsEvent,
  type MarketTrendScenario,
  type MarketTrendsEvent,
  type MarketTrendsRequest,
} from '@/lib/api/market-trends-visual';

const API = 'http://localhost:8000';
const STREAM_URL = `${API}/api/v1/trends-visual/analyze/stream`;
const IMAGE_URL = `${API}/api/v1/trends-visual/analyze/with-image`;
const REFRESH_URL = `${API}/api/v1/auth/refresh`;

const REQUEST: MarketTrendsRequest = { product: 'Wireless Earbuds', category: 'electronics', scenario: 'neutral' };

// Events as the router sends them: TrendMessage.to_dict(), then {"done": true}.
const OBSERVING = {
  agent: 'observer',
  thought_type: 'observation',
  content: 'Scanning market data',
  is_final: false,
  metadata: {},
};
const FORECASTING = {
  agent: 'forecaster',
  thought_type: 'recommendation',
  content: 'Forecast complete',
  is_final: true,
  metadata: {
    forecast: { direction: 'up', confidence: 72, recommended_action: 'Raise price 3%', timing: 'this_week' },
    full_analysis: '...',
  },
};
const DONE = { done: true };

/** A text/event-stream answer: one `data:` frame per event. The server ends it unless `open`. */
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

/** POST /api/v1/auth/refresh, answered: the client keeps the new access token in memory. */
function refreshed(accessToken = 'fresh-token') {
  return jsonResponse(200, { access_token: accessToken, token_type: 'bearer' });
}

/** What a caller can read from an ApiError, as a plain object (fails the test for anything else). */
function readingOf(error: unknown) {
  if (!(error instanceof ApiError)) throw new Error(`expected an ApiError, got ${String(error)}`);
  const { name, status, code, message, details, fieldErrors } = error;
  return { name, status, code, message, details, fieldErrors };
}

type FetchCall = [input: string, init: RequestInit];

describe('marketTrendsVisualApi.streamAnalysis', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  async function collect(request: MarketTrendsRequest = REQUEST, signal?: AbortSignal) {
    const events: MarketTrendsEvent[] = [];
    await marketTrendsVisualApi.streamAnalysis(request, { signal, onEvent: (event) => events.push(event) });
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

  it('POSTs the product, the category and the scenario metrics as JSON to /analyze/stream', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    expect(url).toBe(STREAM_URL);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include', cache: 'no-store' });
    expect(init.headers).toEqual({ Accept: 'text/event-stream', 'Content-Type': 'application/json' });
    expect(JSON.parse(init.body as string)).toEqual({
      product: 'Wireless Earbuds',
      category: 'electronics',
      ...SCENARIO_METRICS.neutral,
    });
  });

  it('reads the events in order: agent messages, the forecast, the end', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, FORECASTING, DONE]).response);

    expect(await collect()).toEqual([
      { type: 'message', agent: 'observer', content: 'Scanning market data', thoughtType: 'observation' },
      {
        type: 'message',
        agent: 'forecaster',
        content: 'Forecast complete',
        thoughtType: 'recommendation',
        forecast: { direction: 'up', confidence: 72, recommended_action: 'Raise price 3%', timeframe: 'this_week' },
      },
      { type: 'done' },
    ]);
  });

  it.each<MarketTrendScenario>(['bullish', 'neutral', 'bearish'])(
    'sends the %s metrics, within what MarketDataInput accepts',
    async (scenario) => {
      fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

      await collect({ ...REQUEST, scenario });

      const body = JSON.parse(calls()[0][1].body as string);
      expect(body).toEqual({ product: 'Wireless Earbuds', category: 'electronics', ...SCENARIO_METRICS[scenario] });
      expect(body).not.toHaveProperty('simulate_trend');
      expect(body.sentiment_score).toBeGreaterThanOrEqual(-1);
      expect(body.sentiment_score).toBeLessThanOrEqual(1);
      expect(body.volume_24h).toBeGreaterThanOrEqual(0);
      expect(body.social_mentions).toBeGreaterThanOrEqual(0);
      expect(Number.isInteger(body.volume_24h) && Number.isInteger(body.social_mentions)).toBe(true);
    }
  );

  it('sends a chart image as a multipart form to /analyze/with-image, with the same fields', async () => {
    const image = new File(['chart-bytes'], 'trend.png', { type: 'image/png' });
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect({ ...REQUEST, scenario: 'bearish', image });

    const [url, init] = calls()[0];
    expect(url).toBe(IMAGE_URL);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    // No Content-Type: the browser sets multipart/form-data with its boundary.
    expect(init.headers).toEqual({ Accept: 'text/event-stream' });
    const form = init.body as FormData;
    expect(form).toBeInstanceOf(FormData);
    const fields = Object.fromEntries([...form.entries()].filter(([name]) => name !== 'image'));
    const expected = { product: 'Wireless Earbuds', category: 'electronics', ...SCENARIO_METRICS.bearish };
    expect(fields).toEqual(Object.fromEntries(Object.entries(expected).map(([name, value]) => [name, String(value)])));
    expect(form.getAll('image')).toHaveLength(1);
    expect(form.get('image')).toMatchObject({ name: 'trend.png', type: 'image/png' });
  });

  it('sends the bearer token of the Shopify embedded session, which has no cookie', async () => {
    setToken('shopify-session-token');
    fetchMock
      .mockResolvedValueOnce(eventStream([DONE]).response)
      .mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();
    await collect({ ...REQUEST, image: new File(['x'], 'c.png', { type: 'image/png' }) });

    expect(calls()[0][1].headers).toEqual({
      Accept: 'text/event-stream',
      'Content-Type': 'application/json',
      Authorization: 'Bearer shopify-session-token',
    });
    expect(calls()[1][1].headers).toEqual({
      Accept: 'text/event-stream',
      Authorization: 'Bearer shopify-session-token',
    });
  });

  it('on a 401 refreshes the session through the client, then sends the same body once more', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(refreshed('fresh-token'))
      .mockResolvedValueOnce(eventStream([OBSERVING, DONE]).response);
    const controller = new AbortController();

    const events = await collect(REQUEST, controller.signal);

    expect(calls().map(([url, init]) => `${init.method} ${url}`)).toEqual([
      `POST ${STREAM_URL}`,
      `POST ${REFRESH_URL}`,
      `POST ${STREAM_URL}`,
    ]);
    expect(calls()[1][1].credentials).toBe('include'); // the refresh cookie
    expect(calls()[2][1].body).toBe(calls()[0][1].body);
    expect(calls()[2][1].headers).toMatchObject({ Authorization: 'Bearer fresh-token' });
    expect(calls()[2][1].signal).toBe(controller.signal);
    expect(events.map((event) => event.type)).toEqual(['message', 'done']);
  });

  it('retries a 401 on the image route with the same form', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, {}))
      .mockResolvedValueOnce(refreshed())
      .mockResolvedValueOnce(eventStream([DONE]).response);

    await collect({ ...REQUEST, image: new File(['x'], 'c.png', { type: 'image/png' }) });

    expect(calls().map(([url]) => url)).toEqual([IMAGE_URL, REFRESH_URL, IMAGE_URL]);
    expect(calls()[2][1].body).toBe(calls()[0][1].body);
    expect(calls()[2][1].body).toBeInstanceOf(FormData);
    expect(calls()[2][1].headers).not.toHaveProperty('Content-Type');
  });

  it('gives up after one retry: a second 401 rejects with an authentication error and ends the session', async () => {
    window.history.replaceState({}, '', '/login'); // the client does not navigate away from /login
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, {}))
      .mockResolvedValueOnce(refreshed())
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Could not validate credentials' }));

    const reading = collect();

    await expect(reading).rejects.toBeInstanceOf(ApiError);
    await expect(reading).rejects.toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(calls().map(([url]) => url)).toEqual([STREAM_URL, REFRESH_URL, STREAM_URL]);
    expect(getBearerToken()).toBeNull(); // signed out, as after any request of the client
  });

  it('does not retry when the session cannot be refreshed: rejects with an authentication error', async () => {
    window.history.replaceState({}, '', '/login');
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, {}))
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Invalid refresh token' }));

    const reading = collect();

    await expect(reading).rejects.toBeInstanceOf(ApiError);
    await expect(reading).rejects.toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(calls().map(([url]) => url)).toEqual([STREAM_URL, REFRESH_URL]);
  });

  it.each([
    [403, { detail: 'Origin not allowed' }, 'Origin not allowed', ErrorCodes.AUTHORIZATION_ERROR],
    [
      422,
      { detail: [{ loc: ['body', 'product'], msg: 'Field required', type: 'missing' }] },
      'Field required',
      ErrorCodes.VALIDATION_ERROR,
    ],
    [429, { detail: 'Rate limit exceeded' }, 'Rate limit exceeded', ErrorCodes.RATE_LIMIT],
    [503, {}, 'Service temporarily unavailable. Please try again later.', ErrorCodes.SERVER_ERROR],
  ])('rejects a %i with an ApiError carrying the reason', async (status, body, message, code) => {
    fetchMock.mockResolvedValueOnce(jsonResponse(status, body));

    const reading = collect();

    await expect(reading).rejects.toBeInstanceOf(ApiError);
    await expect(reading).rejects.toMatchObject({ status, message, code, details: body });
    expect(fetchMock).toHaveBeenCalledTimes(1); // only a 401 calls for a refresh
  });

  // The deployed backend (core/exception_handlers.py) puts its text in `error`. Which text the
  // client shows for it is parseErrorMessage's business (error-messages.test.ts); the analysis
  // only has to fail with what any other request of the client fails with.
  it.each([
    [403, ErrorCodes.AUTHORIZATION_ERROR, { error: 'Origin not allowed', status_code: 403, correlation_id: 'corr-1' }],
    [500, ErrorCodes.SERVER_ERROR, { error: 'Internal server error', correlation_id: 'corr-2' }],
  ])("rejects the deployed backend's %i error body with the ApiError api.post gives for it", async (status, code, body) => {
    fetchMock.mockImplementation(async () => jsonResponse(status, body));

    const byApiPost = readingOf(await api.post(MARKET_TRENDS_STREAM, marketTrendsInput(REQUEST)).catch((e: unknown) => e));
    const byAnalysis = readingOf(await collect().catch((e: unknown) => e));

    expect(byAnalysis).toEqual(byApiPost);
    expect(byAnalysis).toMatchObject({ status, code, details: body });
    expect(fetchMock).toHaveBeenCalledTimes(2); // no refresh
  });

  it('rejects a failed answer that is not JSON (a proxy error page) with the status', async () => {
    fetchMock.mockResolvedValueOnce(new Response('<html>Bad Gateway</html>', { status: 502 }));

    await expect(collect()).rejects.toMatchObject({
      status: 502,
      message: 'Server is starting up. Please try again in a moment.',
      code: ErrorCodes.SERVER_ERROR,
    });
  });

  it('rejects with a network error when the server cannot be reached', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));

    const reading = collect();

    await expect(reading).rejects.toBeInstanceOf(ApiError);
    await expect(reading).rejects.toMatchObject({ status: 0, code: ErrorCodes.NETWORK_ERROR });
  });

  it('rejects with the abort, not a network error, when stopped before the answer', async () => {
    const controller = new AbortController();
    fetchMock.mockImplementationOnce(
      (_url: string, init: RequestInit) =>
        new Promise((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => reject(init.signal?.reason));
        })
    );

    const reading = collect(REQUEST, controller.signal);
    controller.abort();

    await expect(reading).rejects.toMatchObject({ name: 'AbortError' });
    expect(calls()[0][1].signal).toBe(controller.signal);
  });

  it('stops on abort: nothing more is delivered and the body is cancelled', async () => {
    const stream = eventStream([OBSERVING], { open: true });
    fetchMock.mockResolvedValueOnce(stream.response);
    const controller = new AbortController();
    const events: MarketTrendsEvent[] = [];

    const reading = marketTrendsVisualApi.streamAnalysis(REQUEST, {
      signal: controller.signal,
      onEvent: (event) => events.push(event),
    });
    await vi.waitFor(() => expect(events).toHaveLength(1));
    controller.abort();

    await expect(reading).rejects.toMatchObject({ name: 'AbortError' });
    expect(stream.cancelled).toHaveBeenCalledTimes(1);
    expect(events).toHaveLength(1);
  });

  it('delivers no event after the abort, even one already received', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([OBSERVING, DONE], { open: true }).response);
    const controller = new AbortController();
    const events: MarketTrendsEvent[] = [];

    const reading = marketTrendsVisualApi.streamAnalysis(REQUEST, {
      signal: controller.signal,
      onEvent: (event) => {
        events.push(event);
        controller.abort(); // what the hook does on the event that ends a run
      },
    });

    await expect(reading).rejects.toMatchObject({ name: 'AbortError' });
    expect(events.map((event) => event.type)).toEqual(['message']);
  });

  it('rejects with a network error when the connection is lost midway, after the events it got', async () => {
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(OBSERVING)}\n\n`));
      },
      pull(controller) {
        controller.error(new TypeError('network error'));
      },
    });
    fetchMock.mockResolvedValueOnce(new Response(body, { status: 200 }));
    const events: MarketTrendsEvent[] = [];

    const reading = marketTrendsVisualApi.streamAnalysis(REQUEST, { onEvent: (event) => events.push(event) });

    await expect(reading).rejects.toMatchObject({ status: 0, code: ErrorCodes.NETWORK_ERROR });
    expect(events.map((event) => event.type)).toEqual(['message']);
  });

  it('ends the request when a handler throws', async () => {
    const stream = eventStream([OBSERVING], { open: true });
    fetchMock.mockResolvedValueOnce(stream.response);
    const failure = new Error('handler failed');

    const reading = marketTrendsVisualApi.streamAnalysis(REQUEST, {
      onEvent: () => {
        throw failure;
      },
    });

    await expect(reading).rejects.toBe(failure);
    expect(stream.cancelled).toHaveBeenCalledTimes(1);
  });

  it('rejects an answer without a body', async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 200 }));

    await expect(collect()).rejects.toBeInstanceOf(ApiError);
  });

  it('skips frames that are not events of the analysis', async () => {
    fetchMock.mockResolvedValueOnce(
      eventStream(['not json', '[1,2]', { agent: 'system', content: 'Analyzing...' }, OBSERVING, DONE]).response
    );

    expect((await collect()).map((event) => event.type)).toEqual(['message', 'done']);
  });
});

describe('marketTrendsInput', () => {
  it('is the product, the category and the metrics of the scenario', () => {
    expect(marketTrendsInput({ product: 'Desk Lamp', category: 'home', scenario: 'bullish', image: null })).toEqual({
      product: 'Desk Lamp',
      category: 'home',
      ...SCENARIO_METRICS.bullish,
    });
  });

  it('gives each scenario its direction', () => {
    const { bullish, neutral, bearish } = SCENARIO_METRICS;
    expect(bullish.sentiment_score).toBeGreaterThan(neutral.sentiment_score);
    expect(neutral.sentiment_score).toBeGreaterThan(bearish.sentiment_score);
    expect(bullish.price_change_7d).toBeGreaterThan(0);
    expect(bearish.price_change_7d).toBeLessThan(0);
    expect([bullish.sentiment_trend, bullish.volume_trend, bullish.social_trend]).toEqual(['up', 'up', 'up']);
    expect([neutral.sentiment_trend, neutral.volume_trend, neutral.social_trend]).toEqual([
      'stable',
      'stable',
      'stable',
    ]);
    expect([bearish.sentiment_trend, bearish.volume_trend, bearish.social_trend]).toEqual(['down', 'down', 'down']);
  });

  it('points at the two analysis routes', () => {
    expect(MARKET_TRENDS_STREAM).toBe('/api/v1/trends-visual/analyze/stream');
    expect(MARKET_TRENDS_IMAGE_STREAM).toBe('/api/v1/trends-visual/analyze/with-image');
  });
});

describe('parseTrendsEvent', () => {
  const parse = (value: unknown) => parseTrendsEvent(JSON.stringify(value));

  it('reads the end of the analysis', () => {
    expect(parse({ done: true })).toEqual({ type: 'done' });
  });

  it('reads an error the server reports, with a message even when it sent none', () => {
    expect(parse({ error: 'Gemini quota exceeded' })).toEqual({ type: 'error', message: 'Gemini quota exceeded' });
    expect(parse({ error: '  ' })).toEqual({ type: 'error', message: 'The analysis failed.' });
    expect(parse({ error: { code: 500 } })).toEqual({ type: 'error', message: 'The analysis failed.' });
  });

  it('reads an agent message, and leaves out a thought type it does not know', () => {
    expect(parse({ agent: 'analyst', thought_type: 'hypothesis', content: 'Likely due to demand' })).toEqual({
      type: 'message',
      agent: 'analyst',
      content: 'Likely due to demand',
      thoughtType: 'hypothesis',
    });
    const event = parse({ agent: 'analyst', thought_type: 'musing', content: 'Hmm' });
    expect(event).toMatchObject({ type: 'message', agent: 'analyst', content: 'Hmm' });
    expect(event).not.toHaveProperty('thoughtType', 'musing');
    expect(parse({ agent: 'observer', thought_type: null, content: '' })).toMatchObject({ content: '' });
  });

  it('returns null for anything else', () => {
    expect(parseTrendsEvent('not json')).toBeNull();
    expect(parse(null)).toBeNull();
    expect(parse([{ done: true }])).toBeNull();
    expect(parse({ agent: 'system', content: 'Analyzing...' })).toBeNull();
    expect(parse({ agent: 'observer', content: 42 })).toBeNull();
    expect(parse({ done: false })).toBeNull();
  });

  describe('forecast', () => {
    const forecastOf = (forecast: unknown) => {
      const event = parse({ agent: 'forecaster', content: 'done', is_final: true, metadata: { forecast } });
      return event?.type === 'message' ? event.forecast : 'not a message';
    };

    it('takes the timeframe from `timing`, the key the forecaster writes, or from `timeframe`', () => {
      expect(forecastOf({ direction: 'up', confidence: 70, recommended_action: 'Hold', timing: 'this_week' })).toEqual({
        direction: 'up',
        confidence: 70,
        recommended_action: 'Hold',
        timeframe: 'this_week',
      });
      expect(
        forecastOf({ direction: 'up', confidence: 70, recommended_action: 'Hold', timeframe: '2 weeks', timing: 'x' })
      ).toMatchObject({ timeframe: '2 weeks' });
    });

    it('reads a direction in any case, and a confidence written as text', () => {
      expect(forecastOf({ direction: ' STRONG_UP ', confidence: '85%', recommended_action: 'Raise' })).toEqual({
        direction: 'strong_up',
        confidence: 85,
        recommended_action: 'Raise',
        timeframe: '',
      });
    });

    it('keeps a confidence it cannot read as unknown, not as a number', () => {
      expect(forecastOf({ direction: 'down', confidence: 'high' })).toEqual({
        direction: 'down',
        confidence: null,
        recommended_action: '',
        timeframe: '',
      });
    });

    it('has no forecast without a direction', () => {
      expect(forecastOf({ confidence: 70 })).toBeUndefined();
      expect(forecastOf({ direction: 3 })).toBeUndefined();
      expect(forecastOf('up')).toBeUndefined();
    });
  });
});

describe('lib/api/market-trends-visual.ts and the shared client', () => {
  it('sends no request of its own: no fetch(), no token, no session refresh of its own', () => {
    const source = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '../market-trends-visual.ts'), 'utf8');
    const code = source.replace(/\/\*[\s\S]*?\*\/|\/\/[^\n]*/g, ''); // the comments may tell the story

    expect(code).not.toMatch(/\bfetch\(/);
    expect(code).not.toMatch(/getBearerToken|Authorization|auth\/me|auth\/refresh|apiClient/);
    expect(code).toMatch(/\b(readEventStream|openStream)\(/);
  });
});

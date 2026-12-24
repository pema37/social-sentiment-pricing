// frontend/lib/api/__tests__/crisis.test.ts

/**
 * The crisis detector API (lib/api/crisis.ts).
 *
 * GET /api/v1/crisis/analyze/stream (backend/api/v1/routes/crisis_detection.py) requires
 * sign-in since 2026-12-15 and counts against the user's AI budget: 401 without a session,
 * 429 when the budget is spent. The pages read it with a fetch() of their own before, without
 * credentials on the demo page and without a look at the status on either.
 *
 * The stream is opened by the shared client (openStream in lib/api/client.ts) and read by
 * readEventStream (lib/api/event-stream.ts). Only fetch is stubbed (not MSW), so the session
 * refresh after a 401 (POST /api/v1/auth/refresh) is a fetch call of its own.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { getBearerToken, removeAllTokens, setToken } from '@/lib/auth/token';
import {
  CRISIS_ANALYSIS_FAILED,
  CRISIS_STREAM,
  crisisApi,
  parseCrisisEvent,
  type CrisisAnalysisRequest,
  type CrisisStreamEvent,
} from '@/lib/api/crisis';

const API = 'http://localhost:8000';
const REFRESH_URL = `${API}/api/v1/auth/refresh`;

const REQUEST: CrisisAnalysisRequest = { product: 'Trail Shoe & Co', simulateCrisis: true };
const STREAM_URL = `${API}/api/v1/crisis/analyze/stream?product=Trail+Shoe+%26+Co&simulate_crisis=true`;

// Events as the route sends them, then {"done": true}.
const MONITORING = {
  agent: 'monitor',
  thought_type: 'observation',
  content: 'Scanning sentiment data',
  is_final: false,
  metadata: {},
};
const RESPONDING = {
  agent: 'response',
  thought_type: null,
  content: 'Reply to the reviews',
  is_final: true,
  metadata: { severity: 'high' },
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

function jsonResponse(status: number, body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } });
}

type FetchCall = [input: string, init: RequestInit];

describe('crisisApi.streamAnalysis', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  async function collect(request: CrisisAnalysisRequest = REQUEST, signal?: AbortSignal) {
    const events: CrisisStreamEvent[] = [];
    await crisisApi.streamAnalysis(request, { signal, onEvent: (event) => events.push(event) });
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

  it('GETs the stream with the product name and the simulate flag, and the session cookies', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    expect(url).toBe(STREAM_URL);
    expect(init).toMatchObject({ method: 'GET', credentials: 'include', cache: 'no-store' });
    expect(init.headers).toEqual({ Accept: 'text/event-stream' });
    expect(init.body).toBeUndefined();
  });

  it("asks for one of the merchant's products by its id alone (BUG-544)", async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect({ productId: '6f1c2d3e-0000-4000-8000-000000000001' });

    expect(calls()[0][0]).toBe(`${API}${CRISIS_STREAM}?product_id=6f1c2d3e-0000-4000-8000-000000000001`);
  });

  it('sends simulate_crisis=false when the flag is off', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect({ product: 'Widget', simulateCrisis: false });

    expect(calls()[0][0]).toBe(`${API}${CRISIS_STREAM}?product=Widget&simulate_crisis=false`);
  });

  it('sends the bearer token of the Shopify embedded session, which has no cookie', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();

    expect(calls()[0][1].headers).toEqual({
      Accept: 'text/event-stream',
      Authorization: 'Bearer shopify-session-token',
    });
  });

  it('reads the events in order: agent messages, then the end', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([MONITORING, RESPONDING, DONE]).response);

    expect(await collect()).toEqual([
      { type: 'message', agent: 'monitor', content: 'Scanning sentiment data', thoughtType: 'observation' },
      { type: 'message', agent: 'response', content: 'Reply to the reviews', thoughtType: undefined },
      { type: 'done' },
    ]);
  });

  it('passes on a failure the stream reports', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([MONITORING, { error: 'Crisis analysis failed.' }]).response);

    expect((await collect()).at(-1)).toEqual({ type: 'error', message: 'Crisis analysis failed.' });
  });

  it('skips frames that are not events of the analysis', async () => {
    fetchMock.mockResolvedValueOnce(
      eventStream(['not json', '[1, 2]', { agent: 'someone-else', content: 'x' }, { agent: 'monitor' }, DONE]).response
    );

    expect(await collect()).toEqual([{ type: 'done' }]);
  });

  it('rejects with the rate limit when the AI budget is spent, and does not ask again', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(429, { detail: 'Too many requests. Please try again later.' }, { 'Retry-After': '42' })
    );

    const reading = collect();

    await expect(reading).rejects.toBeInstanceOf(ApiError);
    await expect(reading).rejects.toMatchObject({ status: 429, code: ErrorCodes.RATE_LIMIT });
    const message = await reading.then(
      () => '',
      (error: ApiError) => error.message
    );
    expect(message.trim()).not.toBe('');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('rejects with the validation error of a product name the route refuses', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(422, {
        detail: [{ type: 'string_too_long', loc: ['query', 'product'], msg: 'String should have at most 255 characters' }],
      })
    );

    await expect(collect()).rejects.toMatchObject({
      status: 422,
      message: 'String should have at most 255 characters',
    });
  });

  it('on a 401 refreshes the session through the client, then asks once more', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(200, { access_token: 'fresh-token', token_type: 'bearer' }))
      .mockResolvedValueOnce(eventStream([MONITORING, DONE]).response);

    const events = await collect();

    expect(calls().map(([url, init]) => `${init.method} ${url}`)).toEqual([
      `GET ${STREAM_URL}`,
      `POST ${REFRESH_URL}`,
      `GET ${STREAM_URL}`,
    ]);
    expect(calls()[2][1].headers).toMatchObject({ Authorization: 'Bearer fresh-token' });
    expect(events.map((event) => event.type)).toEqual(['message', 'done']);
  });

  it('rejects with an authentication error for a visitor who is not signed in', async () => {
    window.history.replaceState({}, '', '/login'); // the client does not navigate away from /login
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Refresh token missing' }));

    const reading = collect();

    await expect(reading).rejects.toBeInstanceOf(ApiError);
    await expect(reading).rejects.toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(calls().map(([url]) => url)).toEqual([STREAM_URL, REFRESH_URL]);
    expect(getBearerToken()).toBeNull();
  });

  it('rejects with the abort, not an API error, when stopped: nothing more is delivered', async () => {
    const { response, cancelled } = eventStream([MONITORING], { open: true });
    fetchMock.mockResolvedValueOnce(response);
    const controller = new AbortController();
    const events: CrisisStreamEvent[] = [];

    const reading = crisisApi.streamAnalysis(REQUEST, {
      signal: controller.signal,
      onEvent: (event) => {
        events.push(event);
        controller.abort();
      },
    });

    const failure: unknown = await reading.catch((error: unknown) => error);
    expect(failure).not.toBeInstanceOf(ApiError);
    expect(controller.signal.aborted).toBe(true);
    expect(events).toHaveLength(1);
    expect(cancelled).toHaveBeenCalled();
  });
});

describe('parseCrisisEvent', () => {
  it('reads the end of the analysis', () => {
    expect(parseCrisisEvent('{"done": true}')).toEqual({ type: 'done' });
  });

  it('reads a failure, with a text even when the server sent none', () => {
    expect(parseCrisisEvent('{"error": "Crisis analysis failed."}')).toEqual({
      type: 'error',
      message: 'Crisis analysis failed.',
    });
    expect(parseCrisisEvent('{"error": true}')).toEqual({ type: 'error', message: CRISIS_ANALYSIS_FAILED });
    expect(parseCrisisEvent('{"error": "  "}')).toEqual({ type: 'error', message: CRISIS_ANALYSIS_FAILED });
  });

  it('reads an agent message, with or without a thought type', () => {
    expect(parseCrisisEvent(JSON.stringify(MONITORING))).toEqual({
      type: 'message',
      agent: 'monitor',
      content: 'Scanning sentiment data',
      thoughtType: 'observation',
    });
    expect(parseCrisisEvent(JSON.stringify({ agent: 'investigator', content: 'Looking closer' }))).toEqual({
      type: 'message',
      agent: 'investigator',
      content: 'Looking closer',
      thoughtType: undefined,
    });
  });

  it('reads a notice (no analysis, no model asked), and skips an empty one', () => {
    expect(parseCrisisEvent('{"notice": "  Too few mentions. "}')).toEqual({ type: 'notice', message: 'Too few mentions.' });
    expect(parseCrisisEvent('{"notice": " "}')).toBeNull();
    expect(parseCrisisEvent('{"notice": 3}')).toBeNull();
  });

  it('returns null for anything else', () => {
    expect(parseCrisisEvent('')).toBeNull();
    expect(parseCrisisEvent('not json')).toBeNull();
    expect(parseCrisisEvent('null')).toBeNull();
    expect(parseCrisisEvent('"monitor"')).toBeNull();
    expect(parseCrisisEvent('{"agent": "pipeline", "content": "x"}')).toBeNull();
    expect(parseCrisisEvent('{"agent": "monitor", "content": ""}')).toBeNull();
    expect(parseCrisisEvent('{"agent": "monitor", "content": 7}')).toBeNull();
    expect(parseCrisisEvent('{"done": false}')).toBeNull();
  });
});

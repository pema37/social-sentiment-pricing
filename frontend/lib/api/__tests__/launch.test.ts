// frontend/lib/api/__tests__/launch.test.ts

/**
 * The launch detector API (lib/api/launch.ts).
 *
 * POST /api/v1/launch/analyze/stream (backend/api/v1/routes/launch_detection.py) requires
 * sign-in. Since 2026-12-15 it counts against the user's AI budget (429 when it is spent),
 * bounds the two names (422) and checks the screenshot before the stream starts (400). The
 * pages read it with a fetch() of their own, without a look at the status, so none of these
 * answers was shown.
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
  LAUNCH_ANALYSIS_FAILED,
  LAUNCH_STREAM,
  launchApi,
  parseLaunchEvents,
  type LaunchAnalysisRequest,
  type LaunchStreamEvent,
} from '@/lib/api/launch';

const API = 'http://localhost:8000';
const STREAM_URL = `${API}${LAUNCH_STREAM}`;
const REFRESH_URL = `${API}/api/v1/auth/refresh`;

const REQUEST: LaunchAnalysisRequest = {
  competitor: 'Acme & Sons',
  yourProduct: 'Trail Shoe',
  simulateLaunch: true,
};

// Frames as the route sends them, then {"done": true}.
const SCANNING = {
  agent: 'scanner',
  thought_type: 'observation',
  content: 'Scanning 3 signals',
  is_final: false,
  metadata: {},
};
const VALIDATED = {
  agent: 'validator',
  thought_type: null,
  content: 'A new product line',
  is_final: true,
  metadata: { validated: { product_name: 'Acme Runner', is_new_launch: true }, full_analysis: '...' },
};
const ASSESSED = {
  agent: 'assessor',
  thought_type: 'recommendation',
  content: 'Hold the price',
  is_final: true,
  metadata: { assessment: { threat_level: 'high', actions: ['watch'], urgency: 'soon' }, full_analysis: '...' },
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

/** The form a request sent, as [name, value] pairs: a file as its name, type and size. */
function fieldsOf(init: RequestInit): [string, string][] {
  expect(init.body).toBeInstanceOf(FormData);
  return Array.from((init.body as FormData).entries()).map(([name, value]) => [
    name,
    typeof value === 'string' ? value : `file ${value.name} ${value.type} ${value.size}`,
  ]);
}

describe('launchApi.streamAnalysis', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  async function collect(request: LaunchAnalysisRequest = REQUEST, signal?: AbortSignal) {
    const events: LaunchStreamEvent[] = [];
    await launchApi.streamAnalysis(request, { signal, onEvent: (event) => events.push(event) });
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

  it('POSTs the two names and the simulate flag as a form, with the session cookies', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    expect(url).toBe(STREAM_URL);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include', cache: 'no-store' });
    // No Content-Type: fetch() gives the form its own, with the boundary.
    expect(init.headers).toEqual({ Accept: 'text/event-stream' });
    expect(fieldsOf(init)).toEqual([
      ['competitor', 'Acme & Sons'],
      ['your_product', 'Trail Shoe'],
      ['simulate_launch', 'true'],
    ]);
  });

  it('sends simulate_launch=false when the flag is off, and no file field without a screenshot', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);

    await collect({ competitor: 'Acme', yourProduct: 'Widget', simulateLaunch: false, image: null });

    expect(fieldsOf(calls()[0][1])).toEqual([
      ['competitor', 'Acme'],
      ['your_product', 'Widget'],
      ['simulate_launch', 'false'],
    ]);
  });

  it('sends the screenshot as the form field "image"', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([DONE]).response);
    const screenshot = new File([new Uint8Array([137, 80, 78, 71])], 'shot.png', { type: 'image/png' });

    await collect({ ...REQUEST, image: screenshot });

    expect(fieldsOf(calls()[0][1])).toEqual([
      ['competitor', 'Acme & Sons'],
      ['your_product', 'Trail Shoe'],
      ['simulate_launch', 'true'],
      ['image', 'file shot.png image/png 4'],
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

  it('reads the events in order: agent messages, the threat level, then the end', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, VALIDATED, ASSESSED, DONE]).response);

    expect(await collect()).toEqual([
      { type: 'message', agent: 'scanner', content: 'Scanning 3 signals', thoughtType: 'observation' },
      { type: 'message', agent: 'validator', content: 'A new product line', thoughtType: undefined },
      { type: 'message', agent: 'assessor', content: 'Hold the price', thoughtType: 'recommendation' },
      { type: 'threat', level: 'high' },
      { type: 'done' },
    ]);
  });

  it('passes on a failure the stream reports', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, { error: 'Launch analysis failed.' }]).response);

    expect((await collect()).at(-1)).toEqual({ type: 'error', message: 'Launch analysis failed.' });
  });

  it('skips frames that are not events of the analysis', async () => {
    fetchMock.mockResolvedValueOnce(
      eventStream(['not json', '[1, 2]', { agent: 'someone-else', content: 'x' }, { agent: 'scanner' }, DONE]).response
    );

    expect(await collect()).toEqual([{ type: 'done' }]);
  });

  it('rejects with the rate limit when the AI budget is spent, and does not ask again', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(429, { detail: 'Too many requests. Please try again later.' }, { 'Retry-After': '42' })
    );

    const reading = collect();

    await expect(reading).rejects.toBeInstanceOf(ApiError);
    await expect(reading).rejects.toMatchObject({
      status: 429,
      code: ErrorCodes.RATE_LIMIT,
      message: 'Too many requests. Please try again later.',
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('rejects with the reason the route gives for a screenshot it refuses', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(400, { detail: 'Image too large. Maximum size is 10MB.' }));
    const screenshot = new File([new Uint8Array(8)], 'shot.png', { type: 'image/png' });

    await expect(collect({ ...REQUEST, image: screenshot })).rejects.toMatchObject({
      status: 400,
      message: 'Image too large. Maximum size is 10MB.',
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('rejects with the validation error of a name the route refuses', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(422, {
        detail: [{ type: 'string_too_long', loc: ['body', 'competitor'], msg: 'String should have at most 255 characters' }],
      })
    );

    await expect(collect()).rejects.toMatchObject({
      status: 422,
      message: 'String should have at most 255 characters',
    });
  });

  it('on a 401 refreshes the session through the client, then sends the same form once more', async () => {
    const screenshot = new File([new Uint8Array([1, 2, 3])], 'shot.webp', { type: 'image/webp' });
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(200, { access_token: 'fresh-token', token_type: 'bearer' }))
      .mockResolvedValueOnce(eventStream([SCANNING, DONE]).response);

    const events = await collect({ ...REQUEST, image: screenshot });

    expect(calls().map(([url, init]) => `${init.method} ${url}`)).toEqual([
      `POST ${STREAM_URL}`,
      `POST ${REFRESH_URL}`,
      `POST ${STREAM_URL}`,
    ]);
    expect(calls()[2][1].headers).toMatchObject({ Authorization: 'Bearer fresh-token' });
    expect(fieldsOf(calls()[2][1])).toEqual(fieldsOf(calls()[0][1]));
    expect(fieldsOf(calls()[2][1])).toContainEqual(['image', 'file shot.webp image/webp 3']);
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
    const { response, cancelled } = eventStream([SCANNING], { open: true });
    fetchMock.mockResolvedValueOnce(response);
    const controller = new AbortController();
    const events: LaunchStreamEvent[] = [];

    const reading = launchApi.streamAnalysis(REQUEST, {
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

  it('delivers nothing after a stop between the message and the threat level of one frame', async () => {
    const { response } = eventStream([ASSESSED], { open: true });
    fetchMock.mockResolvedValueOnce(response);
    const controller = new AbortController();
    const events: LaunchStreamEvent[] = [];

    const reading = launchApi.streamAnalysis(REQUEST, {
      signal: controller.signal,
      onEvent: (event) => {
        events.push(event);
        controller.abort();
      },
    });

    await reading.catch(() => undefined);
    expect(events).toEqual([
      { type: 'message', agent: 'assessor', content: 'Hold the price', thoughtType: 'recommendation' },
    ]);
  });
});

describe('parseLaunchEvents', () => {
  it('reads the end of the analysis', () => {
    expect(parseLaunchEvents('{"done": true}')).toEqual([{ type: 'done' }]);
  });

  it('reads a failure, with a text even when the server sent none', () => {
    expect(parseLaunchEvents('{"error": "Launch analysis failed."}')).toEqual([
      { type: 'error', message: 'Launch analysis failed.' },
    ]);
    expect(parseLaunchEvents('{"error": true}')).toEqual([{ type: 'error', message: LAUNCH_ANALYSIS_FAILED }]);
    expect(parseLaunchEvents('{"error": "  "}')).toEqual([{ type: 'error', message: LAUNCH_ANALYSIS_FAILED }]);
  });

  it('reads an agent message, with or without a thought type', () => {
    expect(parseLaunchEvents(JSON.stringify(SCANNING))).toEqual([
      { type: 'message', agent: 'scanner', content: 'Scanning 3 signals', thoughtType: 'observation' },
    ]);
    expect(parseLaunchEvents(JSON.stringify({ agent: 'validator', content: 'Looking closer' }))).toEqual([
      { type: 'message', agent: 'validator', content: 'Looking closer', thoughtType: undefined },
    ]);
  });

  it('reads the threat level of the verdict, after the message of its frame', () => {
    expect(parseLaunchEvents(JSON.stringify(ASSESSED))).toEqual([
      { type: 'message', agent: 'assessor', content: 'Hold the price', thoughtType: 'recommendation' },
      { type: 'threat', level: 'high' },
    ]);
  });

  it('reads the threat level of a frame that has no text to show', () => {
    expect(
      parseLaunchEvents('{"agent": "assessor", "content": "", "metadata": {"assessment": {"threat_level": "none"}}}')
    ).toEqual([{ type: 'threat', level: 'none' }]);
  });

  it('says when the launch is not confirmed (BUG-545)', () => {
    const verdict = (confirmed: unknown) =>
      parseLaunchEvents(
        JSON.stringify({ metadata: { assessment: { threat_level: 'high' }, launch_confirmed: confirmed } })
      );

    expect(verdict(false)).toStrictEqual([{ type: 'threat', level: 'high', unconfirmed: true }]);
    expect(verdict(true)).toStrictEqual([{ type: 'threat', level: 'high' }]);
    expect(verdict(undefined)).toStrictEqual([{ type: 'threat', level: 'high' }]);
  });

  it('does not take a threat level it does not know, or one in another place', () => {
    const message = { type: 'message', agent: 'assessor', content: 'x', thoughtType: undefined };
    const frame = (metadata: unknown) => JSON.stringify({ agent: 'assessor', content: 'x', metadata });

    expect(parseLaunchEvents(frame({ assessment: { threat_level: 'apocalyptic' } }))).toEqual([message]);
    expect(parseLaunchEvents(frame({ assessment: { threat_level: 3 } }))).toEqual([message]);
    expect(parseLaunchEvents(frame({ assessment: 'high' }))).toEqual([message]);
    expect(parseLaunchEvents(frame({ threat_level: 'high' }))).toEqual([message]);
    expect(parseLaunchEvents(frame(null))).toEqual([message]);
    expect(parseLaunchEvents(frame(['high']))).toEqual([message]);
  });

  it('returns nothing for anything else', () => {
    expect(parseLaunchEvents('')).toEqual([]);
    expect(parseLaunchEvents('not json')).toEqual([]);
    expect(parseLaunchEvents('null')).toEqual([]);
    expect(parseLaunchEvents('"scanner"')).toEqual([]);
    expect(parseLaunchEvents('{"agent": "pipeline", "content": "x"}')).toEqual([]);
    expect(parseLaunchEvents('{"agent": "scanner", "content": ""}')).toEqual([]);
    expect(parseLaunchEvents('{"agent": "scanner", "content": 7}')).toEqual([]);
    expect(parseLaunchEvents('{"done": false}')).toEqual([]);
  });
});

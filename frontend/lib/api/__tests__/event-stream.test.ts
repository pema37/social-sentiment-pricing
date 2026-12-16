// frontend/lib/api/__tests__/event-stream.test.ts

/**
 * The fetch-based server-sent events reader (lib/api/event-stream.ts) and openStream
 * (lib/api/client.ts), which replaced EventSource for the autonomous pipeline stream on
 * 2026-12-10. An EventSource sent cookies only: no bearer header for the Shopify embedded
 * session, and no refresh of an expired access cookie.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError } from '@/lib/api/client';
import {
  createEventStreamParser,
  readEventStream,
  type ServerSentEvent,
} from '@/lib/api/event-stream';
import { removeAllTokens, setToken } from '@/lib/auth/token';

const API = 'http://localhost:8000';
const STREAM = '/api/v1/autonomous/stream/prod-42';

function parse(chunks: string[], end = true): ServerSentEvent[] {
  const events: ServerSentEvent[] = [];
  const parser = createEventStreamParser((event) => events.push(event));
  chunks.forEach((chunk) => parser.push(chunk));
  if (end) parser.end();
  return events;
}

/** A text/event-stream response whose body arrives in the given chunks. */
function streamResponse(chunks: string[], { keepOpen = false } = {}) {
  const encoder = new TextEncoder();
  const cancelled = vi.fn();
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      chunks.forEach((chunk) => c.enqueue(encoder.encode(chunk)));
      if (!keepOpen) c.close();
    },
    cancel: cancelled,
  });
  const response = new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
  return { response, cancelled };
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

type FetchCall = [input: string, init: RequestInit];

describe('createEventStreamParser', () => {
  it('dispatches each event at the blank line that ends it', () => {
    expect(parse(['data: {"agent":"scout"}\n\ndata: {"agent":"analyst"}\n\n'])).toEqual([
      { event: 'message', data: '{"agent":"scout"}' },
      { event: 'message', data: '{"agent":"analyst"}' },
    ]);
  });

  it('puts together frames split anywhere across chunks', () => {
    const whole = 'data: {"agent":"scout","content":"scanning"}\n\ndata: {"agent":"pipeline"}\n\n';
    for (const size of [1, 2, 3, 7, 16]) {
      const chunks: string[] = [];
      for (let i = 0; i < whole.length; i += size) chunks.push(whole.slice(i, i + size));
      expect(parse(chunks)).toEqual([
        { event: 'message', data: '{"agent":"scout","content":"scanning"}' },
        { event: 'message', data: '{"agent":"pipeline"}' },
      ]);
    }
  });

  it('reads \\r\\n and \\r line ends, including a \\r\\n split between chunks', () => {
    expect(parse(['data: a\r', '\ndata: b\r', '\n\r', '\n'])).toEqual([{ event: 'message', data: 'a\nb' }]);
    expect(parse(['data: c\r\r'])).toEqual([{ event: 'message', data: 'c' }]);
    expect(parse(['data: d\r', '', '\n', '\n'])).toEqual([{ event: 'message', data: 'd' }]);
  });

  it('joins data lines, keeps the event type, skips comments and other fields', () => {
    expect(parse([': keep-alive\n', 'event: step\nid: 7\nretry: 1000\ndata: one\ndata:two\n\n'])).toEqual([
      { event: 'step', data: 'one\ntwo' },
    ]);
  });

  it('does not dispatch an event without data, nor one the stream cut off', () => {
    expect(parse(['event: ping\n\n', 'data: cut off'])).toEqual([]);
    expect(parse(['data: cut off\n'])).toEqual([]);
  });
});

describe('readEventStream', () => {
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
    window.history.replaceState({}, '', '/');
  });

  it('opens the stream with the session cookie and reads every event', async () => {
    const { response } = streamResponse(['data: {"n":1}\n', '\ndata: {"n"', ':2}\n\n']);
    fetchMock.mockResolvedValueOnce(response);
    const received: string[] = [];

    await readEventStream(STREAM, { params: { current_price: 59.5 }, onEvent: (e) => received.push(e.data) });

    expect(received).toEqual(['{"n":1}', '{"n":2}']);
    const [url, init] = calls()[0];
    expect(url).toBe(`${API}${STREAM}?current_price=59.5`);
    expect(init.credentials).toBe('include');
    expect(init.method).toBe('GET');
    expect(init.headers).toMatchObject({ Accept: 'text/event-stream' });
    expect(init.headers).not.toHaveProperty('Authorization');
  });

  it('sends the bearer token of the Shopify embedded session, which has no cookie', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(streamResponse([]).response);

    await readEventStream(STREAM, { onEvent: () => {} });

    expect(calls()[0][1].headers).toMatchObject({ Authorization: 'Bearer shopify-session-token' });
  });

  it('on a 401 refreshes the session once, through the API client, and retries once', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(200, { access_token: 'fresh-token', token_type: 'bearer' }))
      .mockResolvedValueOnce(streamResponse(['data: {"agent":"scout"}\n\n']).response);
    const received: string[] = [];

    await readEventStream(STREAM, { onEvent: (e) => received.push(e.data) });

    expect(calls().map(([url, init]) => `${init.method} ${url}`)).toEqual([
      `GET ${API}${STREAM}`,
      `POST ${API}/api/v1/auth/refresh`,
      `GET ${API}${STREAM}`,
    ]);
    expect(calls()[1][1].credentials).toBe('include');
    expect(calls()[2][1].headers).toMatchObject({ Authorization: 'Bearer fresh-token' });
    expect(received).toEqual(['{"agent":"scout"}']);
  });

  it('gives up after one retry: a second 401 ends in an authentication error', async () => {
    window.history.replaceState({}, '', '/login'); // no redirect from the login page itself
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, {}))
      .mockResolvedValueOnce(jsonResponse(200, { access_token: 'fresh-token' }))
      .mockResolvedValueOnce(jsonResponse(401, {}));

    const reading = readEventStream(STREAM, { onEvent: () => {} });

    await expect(reading).rejects.toMatchObject({ status: 401 });
    await expect(reading).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('does not retry when the session cannot be refreshed', async () => {
    window.history.replaceState({}, '', '/login');
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, {}))
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Invalid refresh token' }));

    await expect(readEventStream(STREAM, { onEvent: () => {} })).rejects.toMatchObject({ status: 401 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("rejects with the API's message when the stream cannot be opened", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(503, { detail: 'The autonomous pipeline is not available: its AI provider is not configured.' })
    );

    await expect(readEventStream(STREAM, { onEvent: () => {} })).rejects.toMatchObject({
      status: 503,
      message: 'The autonomous pipeline is not available: its AI provider is not configured.',
    });
  });

  it('stops on abort: the read rejects with the abort and the body is cancelled', async () => {
    const stream = streamResponse(['data: first\n\n'], { keepOpen: true });
    fetchMock.mockResolvedValueOnce(stream.response);
    const controller = new AbortController();
    const received: string[] = [];

    const reading = readEventStream(STREAM, {
      signal: controller.signal,
      onEvent: (e) => received.push(e.data),
    });
    await vi.waitFor(() => expect(received).toEqual(['first']));
    controller.abort();

    await expect(reading).rejects.toMatchObject({ name: 'AbortError' });
    expect(stream.cancelled).toHaveBeenCalledTimes(1);
    expect(calls()[0][1].signal).toBe(controller.signal);
  });

  it('delivers no event after the abort, even one already received', async () => {
    fetchMock.mockResolvedValueOnce(
      streamResponse(['data: complete\n\ndata: after the abort\n\n'], { keepOpen: true }).response
    );
    const controller = new AbortController();
    const received: string[] = [];

    const reading = readEventStream(STREAM, {
      signal: controller.signal,
      onEvent: (e) => {
        received.push(e.data);
        controller.abort(); // what a caller does on the event that ends the run
      },
    });

    await expect(reading).rejects.toMatchObject({ name: 'AbortError' });
    expect(received).toEqual(['complete']);
  });

  it('rejects with a network error when the connection is lost midway', async () => {
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode('data: first\n\n'));
      },
      pull(controller) {
        controller.error(new TypeError('network error'));
      },
    });
    fetchMock.mockResolvedValueOnce(new Response(body, { status: 200 }));
    const received: string[] = [];

    const reading = readEventStream(STREAM, { onEvent: (e) => received.push(e.data) });

    await expect(reading).rejects.toMatchObject({ status: 0, code: 'NETWORK_ERROR' });
    await expect(reading).rejects.toBeInstanceOf(ApiError);
    expect(received).toEqual(['first']);
  });

  it('ends the request when a handler throws', async () => {
    const stream = streamResponse(['data: first\n\n'], { keepOpen: true });
    fetchMock.mockResolvedValueOnce(stream.response);
    const failure = new Error('handler failed');

    const reading = readEventStream(STREAM, {
      onEvent: () => {
        throw failure;
      },
    });

    await expect(reading).rejects.toBe(failure);
    expect(stream.cancelled).toHaveBeenCalledTimes(1);
  });

  it('rejects with the abort, not a network error, when stopped before the answer', async () => {
    const controller = new AbortController();
    fetchMock.mockImplementationOnce((_url: string, init: RequestInit) =>
      new Promise((_resolve, reject) => {
        init.signal?.addEventListener('abort', () => reject(init.signal?.reason));
      })
    );

    const reading = readEventStream(STREAM, { signal: controller.signal, onEvent: () => {} });
    controller.abort();

    await expect(reading).rejects.toMatchObject({ name: 'AbortError' });
  });
});

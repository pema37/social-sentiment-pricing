// frontend/lib/api/__tests__/client-refresh-abort.test.ts

/**
 * The API client (lib/api/client.ts) after a 401, for a caller that stops waiting, and its
 * one public way to read an answer as a Blob.
 *
 * - The session refresh is shared: every request that gets a 401 while it runs waits for the
 *   same POST /api/v1/auth/refresh. A request whose AbortSignal aborts meanwhile (a stream the
 *   merchant closed, the sign-out's timeout) stopped only once the refresh had answered; it now
 *   stops at once, with its abort reason, and sends no retry. The refresh itself goes on for the
 *   other requests that wait for it.
 * - postBlob (api.postBlob) reads an answer as a Blob. apiClient took a public `responseType`
 *   option that let any caller claim apiClient<T> for a Blob; that option is internal now, and
 *   postBlob is exported from lib/api like the client's other functions.
 *
 * Only the global fetch is mocked (not MSW), so each test sees every request the client sends.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError, apiClient, openStream, postBlob } from '@/lib/api/client';
import * as apiModule from '@/lib/api';
import { ErrorCodes } from '@/lib/api/errors';
import { getBearerToken, removeAllTokens, setToken } from '@/lib/auth/token';

const API = 'https://api.example.test';
const REFRESH = `${API}/api/v1/auth/refresh`;
const GET_STREAM = '/api/v1/autonomous/stream/prod-42';
const POST_STREAM = '/api/v1/trends-visual/analyze/stream';
const PRODUCTS = '/api/v1/products/';
const LOGOUT = '/api/v1/auth/logout';
const PDF = '/api/v1/audit/retrospective/pdf';

const fetchMock = vi.fn<typeof fetch>();

/** "METHOD url" of every fetch call, in order. */
function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

/** The headers of the n-th fetch call: the client always sends a plain object. */
function headersOf(n: number): Record<string, string> {
  return (fetchMock.mock.calls[n]?.[1]?.headers ?? {}) as Record<string, string>;
}

function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

/** The refreshes of the running test that have not answered yet (afterEach answers them). */
const unanswered: Array<(response: Response) => void> = [];

/** A refresh that answers only when `answer` is called. */
function pendingRefresh() {
  let answer: (response: Response) => void = () => {};
  const response = new Promise<Response>((resolve) => {
    answer = resolve;
  });
  unanswered.push(answer);
  return { response, answer };
}

/** Lets the client's pending promise callbacks run. */
async function settle() {
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  removeAllTokens();
  // handleAuthError does not navigate away from /login.
  window.history.replaceState({}, '', '/login');
});

afterEach(async () => {
  // A refresh left waiting would be shared with the next test's requests (it is module state).
  unanswered.splice(0).forEach((answer) => answer(jsonAnswer(401, { detail: 'Invalid refresh token' })));
  await settle();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  removeAllTokens();
  window.history.replaceState({}, '', '/');
});

describe('a request whose signal aborts while the session refresh runs', () => {
  it.each([
    ['a GET stream', () => ({ endpoint: GET_STREAM, options: {} })],
    ['a POST stream', () => ({ endpoint: POST_STREAM, options: { method: 'POST' as const, body: { product: 'Desk Lamp' } } })],
  ])('%s rejects with its abort reason at once, and sends no retry', async (_kind, make) => {
    const { endpoint, options } = make();
    const refresh = pendingRefresh();
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockReturnValueOnce(refresh.response);
    const controller = new AbortController();

    const opening = openStream(endpoint, { ...options, signal: controller.signal });
    const outcome = opening.then(
      () => 'resolved',
      (reason: unknown) => reason
    );
    await vi.waitFor(() => expect(requests()).toHaveLength(2));
    controller.abort();

    await expect(outcome).resolves.toMatchObject({ name: 'AbortError' });
    expect(requests()[1]).toBe(`POST ${REFRESH}`);

    // The refresh answers later: the stopped stream is not sent again.
    refresh.answer(jsonAnswer(200, { access_token: 'fresh-token' }));
    await settle();
    expect(requests()).toHaveLength(2);
    expect(getBearerToken()).toBe('fresh-token');
  });

  it('the other requests still get the refresh: one refresh, and the waiting request is retried', async () => {
    const refresh = pendingRefresh();
    fetchMock.mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === REFRESH) return refresh.response;
      if (url === `${API}${PRODUCTS}`) {
        const headers = (init?.headers ?? {}) as Record<string, string>;
        return headers.Authorization === 'Bearer fresh-token'
          ? jsonAnswer(200, { items: [] })
          : jsonAnswer(401, { detail: 'Could not validate credentials' });
      }
      return jsonAnswer(401, { detail: 'Could not validate credentials' });
    });
    const controller = new AbortController();

    const stream = openStream(GET_STREAM, { signal: controller.signal }).catch((reason: unknown) => reason);
    await vi.waitFor(() => expect(requests()).toContain(`POST ${REFRESH}`));
    const products = apiClient<{ items: unknown[] }>(PRODUCTS);
    await vi.waitFor(() => expect(requests().filter((r) => r === `GET ${API}${PRODUCTS}`)).toHaveLength(1));
    controller.abort();

    await expect(stream).resolves.toMatchObject({ name: 'AbortError' });
    refresh.answer(jsonAnswer(200, { access_token: 'fresh-token' }));

    await expect(products).resolves.toEqual({ items: [] });
    expect(requests().filter((r) => r === `POST ${REFRESH}`)).toHaveLength(1);
    expect(requests().filter((r) => r === `GET ${API}${GET_STREAM}`)).toHaveLength(1);
    expect(headersOf(requests().length - 1).Authorization).toBe('Bearer fresh-token');
  });

  it("apiClient stops waiting too: the sign-out's timeout ends it, with a network ApiError and no retry", async () => {
    const refresh = pendingRefresh();
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockReturnValueOnce(refresh.response);
    const timeout = new AbortController();

    const signingOut = apiClient(LOGOUT, { method: 'POST', signal: timeout.signal }).catch((reason: unknown) => reason);
    await vi.waitFor(() => expect(requests()).toHaveLength(2));
    timeout.abort(new DOMException('signal timed out', 'TimeoutError'));

    const error = await signingOut;
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 0, code: ErrorCodes.NETWORK_ERROR });

    refresh.answer(jsonAnswer(200, { access_token: 'fresh-token' }));
    await settle();
    expect(requests()).toEqual([`POST ${API}${LOGOUT}`, `POST ${REFRESH}`]);
  });

  it('a request without a signal still waits for the refresh and is retried', async () => {
    const refresh = pendingRefresh();
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockReturnValueOnce(refresh.response)
      .mockResolvedValueOnce(jsonAnswer(200, { items: [] }));

    const products = apiClient<{ items: unknown[] }>(PRODUCTS);
    await vi.waitFor(() => expect(requests()).toHaveLength(2));
    refresh.answer(jsonAnswer(200, { access_token: 'fresh-token' }));

    await expect(products).resolves.toEqual({ items: [] });
    expect(requests()).toEqual([`GET ${API}${PRODUCTS}`, `POST ${REFRESH}`, `GET ${API}${PRODUCTS}`]);
  });
});

describe('postBlob, the one public way to read an answer as a Blob', () => {
  it('is exported from lib/api with the rest of the client', () => {
    expect(apiModule.postBlob).toBe(postBlob);
  });

  it('apiClient takes no response type: it reads the answer as JSON whatever it is given', async () => {
    setToken('session-token');
    fetchMock.mockImplementation(
      async () => new Response('%PDF-1.4\n%%EOF\n', { status: 200, headers: { 'Content-Type': 'application/pdf' } })
    );

    // @ts-expect-error -- responseType is not an option of apiClient's (postBlob's request only)
    const publicOption = apiClient(PDF, { method: 'POST', responseType: 'blob' }).catch((reason: unknown) => reason);
    // Not an object literal, so TypeScript lets the extra key through: apiClient still ignores it.
    const smuggled = { method: 'POST' as const, _responseType: 'blob' as const };
    const internalOption = apiClient(PDF, smuggled).catch((reason: unknown) => reason);

    expect(await publicOption).toBeInstanceOf(ApiError);
    expect(await internalOption).toBeInstanceOf(ApiError);
    expect(await postBlob(PDF)).toBeInstanceOf(Blob);
  });
});

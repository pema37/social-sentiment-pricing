// frontend/lib/api/__tests__/client-refresh-outcome.test.ts

/**
 * The API client (lib/api/client.ts) in standalone mode, after a 401: what the answer of the
 * session refresh (POST /api/v1/auth/refresh) does to the session.
 *
 * Decided for round 10 (R10-codefix-answers.md, "Files handed over for round 10"): the client
 * signs out ONLY on a 401 or a 403 from /auth/refresh. Since BUG-592, /auth/refresh answers 503
 * and keeps the session cookies when Redis (the sign-out list) cannot be asked; the client took
 * any failed refresh for an ended session, cleared the hint cookie and the access token, and
 * sent the merchant to /login. Now a 5xx, a 429, a network error (or any other answer that is
 * not a refusal) keeps the session: nothing is cleared, nothing navigates, and the request that
 * needed the refresh fails with the client's retryable error, the one a 503 without a body
 * gives (status 503, SERVER_ERROR, "Service temporarily unavailable. Please try again later.").
 * The refresh is still one at a time, shared by every request that waits for it, and those
 * requests all get its outcome.
 *
 * Only the global fetch is mocked (not MSW), so each test sees every request the client sends.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError, apiClient, openStream, postBlob } from '@/lib/api/client';
import { ErrorCodes, isAuthError, isRetryableError } from '@/lib/api/errors';
import { getBearerToken, isAuthenticated, removeAllTokens, setToken } from '@/lib/auth/token';

const API = 'https://api.example.test';
const REFRESH = `${API}/api/v1/auth/refresh`;
const PRODUCTS = '/api/v1/products/';
const ALERTS = '/api/v1/alerts/';
const GET_STREAM = '/api/v1/autonomous/stream/prod-42';
const POST_STREAM = '/api/v1/trends-visual/analyze/stream';
const PDF = '/api/v1/audit/retrospective/pdf';
const PAGE = { pathname: '/pricing', search: '?tab=pending', href: 'https://app.example.test/pricing?tab=pending' };
const RETRYABLE = {
  status: 503,
  code: ErrorCodes.SERVER_ERROR,
  message: 'Service temporarily unavailable. Please try again later.',
};

const fetchMock = vi.fn<typeof fetch>();
const realLocation = window.location;
let fakeLocation: { pathname: string; search: string; href: string };

/** "METHOD url" of every fetch call, in order. */
function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

/** The value a promise rejects with (fails the test when it resolves). */
async function rejectionOf(promise: Promise<unknown>): Promise<unknown> {
  return promise.then(
    () => {
      throw new Error('expected a rejection');
    },
    (reason: unknown) => reason
  );
}

function hasHintCookie(): boolean {
  return document.cookie.split(';').some((c) => c.trim().startsWith('ssp_auth=1'));
}

/** A signed-in tab: the hint cookie, and the access token of the last sign-in in memory. */
function signedIn() {
  setToken('expired-access-token');
  document.cookie = 'ssp_auth=1; path=/';
}

function wentToLogin(): boolean {
  return fakeLocation.href.startsWith('/login');
}

/** What a refresh that does not end the session leaves: everything as it was. */
function expectSessionKept() {
  expect(getBearerToken()).toBe('expired-access-token');
  expect(hasHintCookie()).toBe(true);
  expect(isAuthenticated()).toBe(true);
  expect(wentToLogin()).toBe(false);
  expect(fakeLocation.href).toBe(PAGE.href);
}

/** What a refused refresh does: the tab signs out and goes to /login, coming back here. */
function expectSignedOut() {
  expect(getBearerToken()).toBeNull();
  expect(hasHintCookie()).toBe(false);
  expect(wentToLogin()).toBe(true);
  expect(fakeLocation.href).toContain(encodeURIComponent('/pricing?tab=pending'));
  expect(fakeLocation.href).toContain('expired=true');
}

/** fetch answers 401 to every API request, and `refresh()` to POST /auth/refresh. */
function refreshAnswering(refresh: () => Promise<Response>) {
  fetchMock.mockImplementation(async (input) =>
    String(input) === REFRESH ? refresh() : jsonAnswer(401, { detail: 'Could not validate credentials' })
  );
}

/** A refresh that answers only when `answer` is called. */
function pendingRefresh() {
  let answer: (response: Response) => void = () => {};
  const response = new Promise<Response>((resolve) => {
    answer = resolve;
  });
  return { response, answer: (r: Response) => answer(r) };
}

const KEEPS_THE_SESSION: [kind: string, refresh: () => Promise<Response>][] = [
  [
    '503 (the sign-out list cannot be asked)',
    async () => jsonAnswer(503, { detail: 'The session could not be refreshed right now. Please try again.' }),
  ],
  ['500', async () => jsonAnswer(500, { error: 'Internal server error', correlation_id: 'corr-1' })],
  ['502 from the edge, not JSON', async () => new Response('<html>Bad Gateway</html>', { status: 502 })],
  ['429 (too many refreshes)', async () => jsonAnswer(429, { error: 'Rate limit exceeded: 5 per 1 minute' })],
  ['a network error', async () => Promise.reject(new TypeError('Failed to fetch'))],
  ['404 (neither a 401 nor a 403)', async () => jsonAnswer(404, { detail: 'Not Found' })],
  ['200 whose body is not JSON', async () => new Response('<html>maintenance</html>', { status: 200 })],
];

const ENDS_THE_SESSION: [kind: string, refresh: () => Promise<Response>][] = [
  ['401 (a dead or signed-out refresh token)', async () => jsonAnswer(401, { detail: 'Invalid or expired refresh token' })],
  ['403 (a deactivated account)', async () => jsonAnswer(403, { detail: 'User account is deactivated' })],
  ['403 (a request from another site)', async () => jsonAnswer(403, { detail: 'Origin not allowed' })],
];

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  removeAllTokens();
  fakeLocation = { ...PAGE };
  Object.defineProperty(window, 'location', { configurable: true, value: fakeLocation });
});

afterEach(() => {
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  removeAllTokens();
  document.cookie = 'ssp_auth=; path=/; max-age=0';
});

describe('a refresh that cannot be done now keeps the session, and the request fails with the retryable error', () => {
  it.each(KEEPS_THE_SESSION)('apiClient, refresh answered %s', async (_kind, refresh) => {
    signedIn();
    refreshAnswering(refresh);

    const error = await rejectionOf(apiClient(PRODUCTS));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject(RETRYABLE);
    expect(isRetryableError(error)).toBe(true);
    expect(isAuthError(error)).toBe(false); // the app-wide handler does not send it to /login
    expect(requests()).toEqual([`GET ${API}${PRODUCTS}`, `POST ${REFRESH}`]); // not sent again
    expectSessionKept();
  });

  it.each(KEEPS_THE_SESSION)('openStream (GET and POST), refresh answered %s', async (_kind, refresh) => {
    signedIn();
    refreshAnswering(refresh);

    const get = await rejectionOf(openStream(GET_STREAM));
    const post = await rejectionOf(openStream(POST_STREAM, { method: 'POST', body: { product: 'Desk Lamp' } }));

    for (const error of [get, post]) {
      expect(error).toBeInstanceOf(ApiError);
      expect(error).toMatchObject(RETRYABLE);
    }
    expect(requests()).toEqual([
      `GET ${API}${GET_STREAM}`,
      `POST ${REFRESH}`,
      `POST ${API}${POST_STREAM}`,
      `POST ${REFRESH}`,
    ]);
    expectSessionKept();
  });

  it('postBlob, refresh answered 503', async () => {
    signedIn();
    refreshAnswering(async () => jsonAnswer(503, { detail: 'The session could not be refreshed right now. Please try again.' }));

    const error = await rejectionOf(postBlob(PDF, { lookback_days: 90 }));

    expect(error).toMatchObject(RETRYABLE);
    expectSessionKept();
  });

  it('the next request refreshes again, and a refresh that works then is used as always', async () => {
    signedIn();
    let refreshes = 0;
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input) === REFRESH) {
        refreshes += 1;
        return refreshes === 1
          ? jsonAnswer(503, { detail: 'The session could not be refreshed right now. Please try again.' })
          : jsonAnswer(200, { access_token: 'fresh-token', token_type: 'bearer' });
      }
      const headers = (init?.headers ?? {}) as Record<string, string>;
      return headers.Authorization === 'Bearer fresh-token'
        ? jsonAnswer(200, { items: [] })
        : jsonAnswer(401, { detail: 'Could not validate credentials' });
    });

    await expect(rejectionOf(apiClient(PRODUCTS))).resolves.toMatchObject(RETRYABLE);
    await expect(apiClient(PRODUCTS)).resolves.toEqual({ items: [] });

    expect(refreshes).toBe(2);
    expect(getBearerToken()).toBe('fresh-token');
    expect(wentToLogin()).toBe(false);
  });
});

describe('a refused refresh (401 or 403) still signs out', () => {
  it.each(ENDS_THE_SESSION)('apiClient, refresh answered %s', async (_kind, refresh) => {
    signedIn();
    refreshAnswering(refresh);

    const error = await rejectionOf(apiClient(PRODUCTS));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(requests()).toEqual([`GET ${API}${PRODUCTS}`, `POST ${REFRESH}`]);
    expectSignedOut();
  });

  it.each(ENDS_THE_SESSION)('openStream, refresh answered %s', async (_kind, refresh) => {
    signedIn();
    refreshAnswering(refresh);

    const error = await rejectionOf(openStream(GET_STREAM));

    expect(error).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expectSignedOut();
  });
});

describe('requests waiting on one refresh all get its outcome', () => {
  it.each([
    ['a 503: all fail with the retryable error, the session kept', 503],
    ['a 429: all fail with the retryable error, the session kept', 429],
  ])('%s', async (_kind, status) => {
    signedIn();
    const refresh = pendingRefresh();
    refreshAnswering(() => refresh.response);

    const waiting = [apiClient(PRODUCTS), apiClient(ALERTS), openStream(GET_STREAM), postBlob(PDF)].map(rejectionOf);
    await vi.waitFor(() => expect(requests().filter((r) => r === `POST ${REFRESH}`)).toHaveLength(1));
    await vi.waitFor(() => expect(requests()).toHaveLength(5));
    refresh.answer(jsonAnswer(status, { detail: 'not now' }));
    const errors = await Promise.all(waiting);

    for (const error of errors) {
      expect(error).toBeInstanceOf(ApiError);
      expect(error).toMatchObject(RETRYABLE);
    }
    expect(requests().filter((r) => r === `POST ${REFRESH}`)).toHaveLength(1);
    expect(requests()).toHaveLength(5); // none sent again
    expectSessionKept();
  });

  it('a network error: all fail with the retryable error, the session kept', async () => {
    signedIn();
    const refresh = pendingRefresh();
    fetchMock.mockImplementation(async (input) =>
      String(input) === REFRESH
        ? refresh.response.then(() => Promise.reject(new TypeError('Failed to fetch')))
        : jsonAnswer(401, { detail: 'Could not validate credentials' })
    );

    const waiting = [apiClient(PRODUCTS), apiClient(ALERTS), openStream(GET_STREAM)].map(rejectionOf);
    await vi.waitFor(() => expect(requests()).toHaveLength(4));
    refresh.answer(new Response(null, { status: 204 }));
    const errors = await Promise.all(waiting);

    for (const error of errors) expect(error).toMatchObject(RETRYABLE);
    expect(requests().filter((r) => r === `POST ${REFRESH}`)).toHaveLength(1);
    expectSessionKept();
  });

  it('a 401: all fail with an authentication error, and the tab signs out', async () => {
    signedIn();
    const refresh = pendingRefresh();
    refreshAnswering(() => refresh.response);

    const waiting = [apiClient(PRODUCTS), apiClient(ALERTS), openStream(GET_STREAM)].map(rejectionOf);
    await vi.waitFor(() => expect(requests()).toHaveLength(4));
    refresh.answer(jsonAnswer(401, { detail: 'Invalid or expired refresh token' }));
    const errors = await Promise.all(waiting);

    for (const error of errors) {
      expect(error).toBeInstanceOf(ApiError);
      expect(error).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    }
    expect(requests().filter((r) => r === `POST ${REFRESH}`)).toHaveLength(1);
    expectSignedOut();
  });

  it('a 200: all are sent once more with the new token', async () => {
    signedIn();
    const refresh = pendingRefresh();
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input) === REFRESH) return refresh.response;
      const headers = (init?.headers ?? {}) as Record<string, string>;
      return headers.Authorization === 'Bearer fresh-token'
        ? jsonAnswer(200, { items: [] })
        : jsonAnswer(401, { detail: 'Could not validate credentials' });
    });

    const waiting = Promise.all([apiClient(PRODUCTS), apiClient(ALERTS)]);
    await vi.waitFor(() => expect(requests()).toHaveLength(3));
    refresh.answer(jsonAnswer(200, { access_token: 'fresh-token', token_type: 'bearer' }));

    await expect(waiting).resolves.toEqual([{ items: [] }, { items: [] }]);
    expect(requests().filter((r) => r === `POST ${REFRESH}`)).toHaveLength(1);
    expect(requests()).toHaveLength(5);
    expect(wentToLogin()).toBe(false);
  });
});

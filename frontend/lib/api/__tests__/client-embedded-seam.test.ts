// frontend/lib/api/__tests__/client-embedded-seam.test.ts

/**
 * The API client (lib/api/client.ts) in embedded mode: a document framed in the Shopify admin,
 * where the browser sends no cookie and the only credential is the app JWT of the exchange
 * (POST /api/v1/auth/shopify/session), held in memory by lib/auth/embedded-session.ts.
 * Design R9 4.5 "The seam in the API client" (BUG-902's frontend half):
 *
 * 1. credentials follow the mode: 'omit' in embedded mode, 'include' otherwise;
 * 2. the per-request `bearer` option is sent for that one request, never stored, and its 401 is
 *    thrown as it is: no refresh, no handleAuthError;
 * 3. a refresh in embedded mode is the registered embedded renewer, never /auth/refresh;
 * 4. handleAuthError in embedded mode clears the embedded bearer, reports "session lost" and
 *    navigates nowhere;
 * 5. before a request whose embedded bearer is missing or within 30 seconds of its deadline, a
 *    renewal through the client's one shared flight;
 * 6. getBearerToken reads the embedded bearer in embedded mode, the standalone one otherwise.
 *
 * Only the global fetch is mocked (not MSW), so each test sees every request the client sends.
 * Each test is one document: fresh modules, the mode set once.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import type { EmbeddedRenewal } from '@/lib/auth/embedded-session';

type ClientModule = typeof import('@/lib/api/client');
type SessionModule = typeof import('@/lib/auth/embedded-session');
type TokenModule = typeof import('@/lib/auth/token');
type ErrorsModule = typeof import('@/lib/api/errors');

const API = 'https://api.example.test';
const REFRESH = `${API}/api/v1/auth/refresh`;
const PRODUCTS = '/api/v1/products/';
const ALERTS = '/api/v1/alerts/';
const GET_STREAM = '/api/v1/autonomous/stream/prod-42';
const POST_STREAM = '/api/v1/trends-visual/analyze/stream';
const PDF = '/api/v1/audit/retrospective/pdf';
const EXCHANGE = '/api/v1/auth/shopify/session';
const CLAIM = '/api/v1/integrations/int-7/claim';
const LOGIN = '/api/v1/auth/login';
const PAGE = { pathname: '/pricing', search: '?tab=pending', href: 'https://app.example.test/pricing?tab=pending' };

const fetchMock = vi.fn<typeof fetch>();

let client: ClientModule;
let session: SessionModule;
let token: TokenModule;
let ErrorCodes: ErrorsModule['ErrorCodes'];
let isRetryableError: ErrorsModule['isRetryableError'];
let now = 1_000_000;
let fakeLocation: { pathname: string; search: string; href: string };
const realLocation = window.location;
const lost = vi.fn();

/** "METHOD url" of every fetch call, in order. */
function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

function initOf(n: number): RequestInit {
  return fetchMock.mock.calls[n]?.[1] ?? {};
}

/** The headers of the n-th fetch call: the client always sends a plain object. */
function headersOf(n: number): Record<string, string> {
  return (initOf(n).headers ?? {}) as Record<string, string>;
}

function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function streamAnswer(): Response {
  return new Response('data: {"done": true}\n\n', { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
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

/** Lets the client's pending promise callbacks run. */
async function settle() {
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
}

/** A renewer that answers app-jwt-1, app-jwt-2, ... in turn, and counts its calls. */
function countingRenewer() {
  let n = 0;
  return vi.fn(async (): Promise<EmbeddedRenewal> => {
    n += 1;
    return { outcome: 'renewed', accessToken: `app-jwt-${n}`, expiresIn: 300 };
  });
}

/** A renewer whose answers the test gives, one call at a time, with `answer`. */
function pendingRenewer() {
  const waiting: Array<(renewal: EmbeddedRenewal) => void> = [];
  const renewer = vi.fn(
    () =>
      new Promise<EmbeddedRenewal>((resolve) => {
        waiting.push(resolve);
      })
  );
  return {
    renewer,
    answer(renewal: EmbeddedRenewal) {
      const next = waiting.shift();
      if (!next) throw new Error('no renewal is waiting');
      next(renewal);
    },
  };
}

/** Holds `jwt` as the embedded bearer for 300 s from now, through a renewal (as the app does). */
async function holdBearer(jwt: string) {
  const unregister = session.registerEmbeddedRenewer(async () => ({ outcome: 'renewed', accessToken: jwt, expiresIn: 300 }));
  await expect(session.renewEmbeddedSession()).resolves.toBe('renewed');
  unregister();
}

/** fetch answers 200 to a request that carries `good`, 401 to any other, and fails a refresh. */
function apiAccepting(good: string) {
  fetchMock.mockImplementation(async (input, init) => {
    const url = String(input);
    if (url === REFRESH) return jsonAnswer(500, { detail: '/auth/refresh must not be called in embedded mode' });
    const headers = (init?.headers ?? {}) as Record<string, string>;
    if (headers.Authorization !== `Bearer ${good}`) {
      return jsonAnswer(401, { detail: 'Could not validate credentials' });
    }
    return url.includes('/stream') ? streamAnswer() : jsonAnswer(200, { items: [] });
  });
}

function navigated(): boolean {
  return fakeLocation.href !== PAGE.href;
}

beforeEach(async () => {
  vi.resetModules();
  fetchMock.mockReset();
  lost.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  now = 1_000_000;
  vi.spyOn(performance, 'now').mockImplementation(() => now);
  fakeLocation = { ...PAGE };
  Object.defineProperty(window, 'location', { configurable: true, value: fakeLocation });

  session = await import('@/lib/auth/embedded-session');
  token = await import('@/lib/auth/token');
  client = await import('@/lib/api/client');
  ({ ErrorCodes, isRetryableError } = await import('@/lib/api/errors'));
  session.setSessionMode('embedded');
  session.onEmbeddedSessionLost(lost);
});

afterEach(() => {
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

// ─────────────────────────────────────────────────────────────────────────────
// 1 and 6: no cookie, and the embedded bearer
// ─────────────────────────────────────────────────────────────────────────────

describe('every request sends no cookie and the embedded bearer', () => {
  beforeEach(async () => {
    await holdBearer('app-jwt-1');
  });

  it('apiClient and the api methods', async () => {
    fetchMock.mockImplementation(async () => jsonAnswer(200, { ok: true }));

    await client.apiClient(PRODUCTS);
    await client.api.post(ALERTS, { name: 'Price drop' });

    for (const n of [0, 1]) {
      expect(initOf(n).credentials).toBe('omit');
      expect(headersOf(n).Authorization).toBe('Bearer app-jwt-1');
    }
  });

  it('openStream, GET and POST, and postBlob', async () => {
    fetchMock
      .mockResolvedValueOnce(streamAnswer())
      .mockResolvedValueOnce(streamAnswer())
      .mockResolvedValueOnce(new Response('%PDF-1.4\n', { status: 200, headers: { 'Content-Type': 'application/pdf' } }));

    await client.openStream(GET_STREAM);
    await client.openStream(POST_STREAM, { method: 'POST', body: { product: 'Desk Lamp' } });
    await client.postBlob(PDF, { lookback_days: 90 });

    for (const n of [0, 1, 2]) {
      expect(initOf(n).credentials).toBe('omit');
      expect(headersOf(n).Authorization).toBe('Bearer app-jwt-1');
    }
  });

  it('getBearerToken is the embedded bearer; a token setToken was given is never sent', async () => {
    token.setToken('a-raw-shopify-id-token');
    fetchMock.mockImplementation(async () => jsonAnswer(200, { ok: true }));

    await client.apiClient(PRODUCTS);

    expect(token.getBearerToken()).toBe('app-jwt-1');
    expect(headersOf(0).Authorization).toBe('Bearer app-jwt-1');
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// 5: a renewal before the request
// ─────────────────────────────────────────────────────────────────────────────

describe('a renewal before the request, when the bearer is missing or nearly expired', () => {
  it('no bearer yet: renews first, then sends the request with the new one', async () => {
    const renewer = countingRenewer();
    session.registerEmbeddedRenewer(renewer);
    apiAccepting('app-jwt-1');

    await expect(client.apiClient(PRODUCTS)).resolves.toEqual({ items: [] });

    expect(renewer).toHaveBeenCalledTimes(1);
    expect(requests()).toEqual([`GET ${API}${PRODUCTS}`]);
    expect(headersOf(0).Authorization).toBe('Bearer app-jwt-1');
  });

  it('renews when 30 seconds or less are left, and not before', async () => {
    await holdBearer('app-jwt-0');
    const renewer = countingRenewer();
    session.registerEmbeddedRenewer(renewer);
    fetchMock.mockImplementation(async () => jsonAnswer(200, { items: [] }));

    now += 269_000; // 31 s left
    await client.apiClient(PRODUCTS);
    expect(renewer).not.toHaveBeenCalled();
    expect(headersOf(0).Authorization).toBe('Bearer app-jwt-0');

    now += 1_000; // 30 s left
    await client.apiClient(PRODUCTS);
    expect(renewer).toHaveBeenCalledTimes(1);
    expect(headersOf(1).Authorization).toBe('Bearer app-jwt-1');
  });

  it('requests made together share one renewal', async () => {
    const { renewer, answer } = pendingRenewer();
    session.registerEmbeddedRenewer(renewer);
    apiAccepting('app-jwt-new');

    const all = Promise.all([
      client.apiClient(PRODUCTS),
      client.apiClient(ALERTS),
      client.openStream(GET_STREAM),
      client.postBlob(PDF).catch(() => 'json, not a pdf'),
    ]);
    await settle();
    expect(renewer).toHaveBeenCalledTimes(1);
    expect(requests()).toEqual([]);
    answer({ outcome: 'renewed', accessToken: 'app-jwt-new', expiresIn: 300 });
    await all;

    expect(renewer).toHaveBeenCalledTimes(1);
    expect(requests()).toHaveLength(4);
    for (const n of [0, 1, 2, 3]) expect(headersOf(n).Authorization).toBe('Bearer app-jwt-new');
  });

  it('streams renew first too', async () => {
    const renewer = countingRenewer();
    session.registerEmbeddedRenewer(renewer);
    apiAccepting('app-jwt-1');

    const response = await client.openStream(POST_STREAM, { method: 'POST', body: { product: 'Desk Lamp' } });

    expect(response.ok).toBe(true);
    expect(renewer).toHaveBeenCalledTimes(1);
    expect(headersOf(0).Authorization).toBe('Bearer app-jwt-1');
    expect(initOf(0).credentials).toBe('omit');
  });

  it('a refused renewal: nothing is sent, the session is lost, a 401 ApiError, and no navigation', async () => {
    session.registerEmbeddedRenewer(async () => ({ outcome: 'refused' }));

    const error = await rejectionOf(client.apiClient(PRODUCTS));

    expect(error).toBeInstanceOf(client.ApiError);
    expect(error).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(requests()).toEqual([]);
    expect(lost).toHaveBeenCalledTimes(1);
    expect(lost).toHaveBeenCalledWith('renewal_refused');
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(navigated()).toBe(false);
  });

  it('a renewal that cannot be done now, with no bearer: nothing is sent, a retryable error, the session kept', async () => {
    session.registerEmbeddedRenewer(async () => ({ outcome: 'unavailable' }));

    const error = await rejectionOf(client.apiClient(PRODUCTS));
    const streamError = await rejectionOf(client.openStream(GET_STREAM));

    for (const failure of [error, streamError]) {
      expect(failure).toBeInstanceOf(client.ApiError);
      expect(failure).toMatchObject({ status: 503, code: ErrorCodes.SERVER_ERROR });
      expect(isRetryableError(failure)).toBe(true);
    }
    expect(requests()).toEqual([]);
    expect(lost).not.toHaveBeenCalled();
    expect(navigated()).toBe(false);
  });

  it('a renewal that cannot be done now, while the bearer lasts: the request goes with it', async () => {
    await holdBearer('app-jwt-0');
    session.registerEmbeddedRenewer(async () => ({ outcome: 'unavailable' }));
    fetchMock.mockImplementation(async () => jsonAnswer(200, { items: [] }));
    now += 280_000; // 20 s left

    await expect(client.apiClient(PRODUCTS)).resolves.toEqual({ items: [] });

    expect(headersOf(0).Authorization).toBe('Bearer app-jwt-0');
    expect(lost).not.toHaveBeenCalled();
  });

  it('a renewal that cannot be done now, after the deadline: nothing is sent, a retryable error', async () => {
    await holdBearer('app-jwt-0');
    session.registerEmbeddedRenewer(async () => ({ outcome: 'unavailable' }));
    now += 300_000;

    const error = await rejectionOf(client.apiClient(PRODUCTS));

    expect(error).toMatchObject({ status: 503, code: ErrorCodes.SERVER_ERROR });
    expect(requests()).toEqual([]);
    expect(session.getEmbeddedBearer()).toBe('app-jwt-0');
  });

  it('the sign-in and sign-up of the account-linking card go out without a renewal (the shop has no session yet)', async () => {
    const renewer = vi.fn(async (): Promise<EmbeddedRenewal> => ({ outcome: 'refused' }));
    session.registerEmbeddedRenewer(renewer);
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(200, { access_token: 'linking-token', refresh_token: 'dropped', token_type: 'bearer' }))
      .mockResolvedValueOnce(jsonAnswer(201, { id: 'user-1', email: 'merchant@example.com' }));

    await expect(client.api.post(LOGIN, { email: 'merchant@example.com', password: 'right' })).resolves.toMatchObject({
      access_token: 'linking-token',
    });
    await client.api.post('/api/v1/auth/register', { email: 'merchant@example.com', password: 'right', full_name: 'M' });

    expect(renewer).not.toHaveBeenCalled();
    expect(requests()).toEqual([`POST ${API}${LOGIN}`, `POST ${API}/api/v1/auth/register`]);
    expect(initOf(0).credentials).toBe('omit');
    expect(headersOf(0).Authorization).toBeUndefined();
    // The answer's tokens are the caller's to keep or drop: nothing was stored.
    expect(token.getBearerToken()).toBeNull();
    expect(lost).not.toHaveBeenCalled();
  });

  it('a caller that aborts while the renewal runs stops waiting; the renewal goes on', async () => {
    const { renewer, answer } = pendingRenewer();
    session.registerEmbeddedRenewer(renewer);
    const forApi = new AbortController();
    const forStream = new AbortController();

    const request = rejectionOf(client.apiClient(PRODUCTS, { signal: forApi.signal }));
    const stream = rejectionOf(client.openStream(GET_STREAM, { signal: forStream.signal }));
    await settle();
    forApi.abort();
    forStream.abort();

    // apiClient rejects as for an aborted fetch; openStream with the abort reason.
    await expect(request).resolves.toMatchObject({ status: 0, code: ErrorCodes.NETWORK_ERROR });
    await expect(stream).resolves.toMatchObject({ name: 'AbortError' });
    answer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 });
    await settle();
    expect(requests()).toEqual([]);
    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// 3 and 4: a 401 from the API
// ─────────────────────────────────────────────────────────────────────────────

describe('a 401 from the API', () => {
  beforeEach(async () => {
    await holdBearer('app-jwt-0');
  });

  it('renews through the renewer, never /auth/refresh, and sends the request once more', async () => {
    const renewer = countingRenewer();
    session.registerEmbeddedRenewer(renewer);
    apiAccepting('app-jwt-1');

    await expect(client.apiClient(PRODUCTS)).resolves.toEqual({ items: [] });

    expect(renewer).toHaveBeenCalledTimes(1);
    expect(requests()).toEqual([`GET ${API}${PRODUCTS}`, `GET ${API}${PRODUCTS}`]);
    expect(requests()).not.toContain(`POST ${REFRESH}`);
    expect(headersOf(0).Authorization).toBe('Bearer app-jwt-0');
    expect(headersOf(1).Authorization).toBe('Bearer app-jwt-1');
  });

  it('N requests that get a 401 together: one renewal, and each is sent once more, once', async () => {
    const { renewer, answer } = pendingRenewer();
    session.registerEmbeddedRenewer(renewer);
    apiAccepting('app-jwt-1');

    const all = Promise.all([
      client.apiClient(PRODUCTS),
      client.apiClient(ALERTS),
      client.api.post(PRODUCTS, { name: 'Desk Lamp' }),
      client.openStream(GET_STREAM),
    ]);
    await vi.waitFor(() => expect(renewer).toHaveBeenCalledTimes(1));
    await settle();
    expect(requests()).toHaveLength(4);
    answer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 });
    await all;

    expect(renewer).toHaveBeenCalledTimes(1);
    expect(requests()).toHaveLength(8);
    expect(requests()).not.toContain(`POST ${REFRESH}`);
    for (const n of [4, 5, 6, 7]) expect(headersOf(n).Authorization).toBe('Bearer app-jwt-1');
  });

  it('a second 401 after the replay ends the session: reported, the bearer cleared, no navigation', async () => {
    session.registerEmbeddedRenewer(countingRenewer());
    fetchMock.mockImplementation(async () => jsonAnswer(401, { detail: 'Could not validate credentials' }));

    const error = await rejectionOf(client.apiClient(PRODUCTS));

    expect(error).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(requests()).toEqual([`GET ${API}${PRODUCTS}`, `GET ${API}${PRODUCTS}`]);
    expect(lost).toHaveBeenCalledTimes(1);
    expect(lost).toHaveBeenCalledWith('request_refused');
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(navigated()).toBe(false);
  });

  it('a refused renewal ends the session: reported, the bearer cleared, no navigation', async () => {
    session.registerEmbeddedRenewer(async () => ({ outcome: 'refused' }));
    fetchMock.mockImplementation(async () => jsonAnswer(401, { detail: 'Could not validate credentials' }));

    const error = await rejectionOf(client.apiClient(PRODUCTS));
    const streamError = await rejectionOf(client.openStream(GET_STREAM));

    expect(error).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(streamError).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(lost).toHaveBeenCalledWith('renewal_refused');
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(requests()).not.toContain(`POST ${REFRESH}`);
    expect(navigated()).toBe(false);
  });

  it('a renewal that cannot be done now: a retryable error, the session kept, nothing reported', async () => {
    session.registerEmbeddedRenewer(async () => ({ outcome: 'unavailable' }));
    fetchMock.mockImplementation(async () => jsonAnswer(401, { detail: 'Could not validate credentials' }));

    const error = await rejectionOf(client.apiClient(PRODUCTS));

    expect(error).toMatchObject({ status: 503, code: ErrorCodes.SERVER_ERROR });
    expect(isRetryableError(error)).toBe(true);
    expect(requests()).toEqual([`GET ${API}${PRODUCTS}`]);
    expect(lost).not.toHaveBeenCalled();
    expect(session.getEmbeddedBearer()).toBe('app-jwt-0');
    expect(navigated()).toBe(false);
  });

  it('a stream renews and opens once more', async () => {
    session.registerEmbeddedRenewer(countingRenewer());
    apiAccepting('app-jwt-1');

    const response = await client.openStream(POST_STREAM, { method: 'POST', body: { product: 'Desk Lamp' } });

    expect(response.ok).toBe(true);
    expect(requests()).toEqual([`POST ${API}${POST_STREAM}`, `POST ${API}${POST_STREAM}`]);
    expect(headersOf(1).Authorization).toBe('Bearer app-jwt-1');
  });

  it("a wrong password in the linking card (a 401 from /auth/login) does not end the embedded session", async () => {
    fetchMock.mockImplementation(async () => jsonAnswer(401, { detail: 'Incorrect email or password' }));

    const error = await rejectionOf(client.api.post(LOGIN, { email: 'merchant@example.com', password: 'wrong' }));

    expect(error).toMatchObject({ status: 401, message: 'Incorrect email or password. Please try again.' });
    expect(requests()).toEqual([`POST ${API}${LOGIN}`]);
    expect(lost).not.toHaveBeenCalled();
    expect(session.getEmbeddedBearer()).toBe('app-jwt-0');
    expect(navigated()).toBe(false);
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// 2: the per-request bearer
// ─────────────────────────────────────────────────────────────────────────────

describe('the per-request bearer option', () => {
  const EXCHANGE_REFUSED = { detail: { message: 'The Shopify session token is not valid.', error_code: 'SHOPIFY_SESSION_INVALID' } };

  it('is sent for that request only, with no renewal first, and is never stored', async () => {
    const renewer = countingRenewer();
    session.registerEmbeddedRenewer(renewer);
    fetchMock.mockImplementation(async () => jsonAnswer(200, { access_token: 'app-jwt-9', expires_in: 300 }));

    await client.apiClient(EXCHANGE, { method: 'POST', bearer: 'raw-shopify-id-token' });

    expect(headersOf(0).Authorization).toBe('Bearer raw-shopify-id-token');
    expect(initOf(0).credentials).toBe('omit');
    expect(renewer).not.toHaveBeenCalled();
    expect(token.getBearerToken()).toBeNull();
    expect(session.getEmbeddedBearer()).toBeNull();
  });

  it('wins over the embedded bearer for that one request', async () => {
    await holdBearer('app-jwt-0');
    fetchMock.mockImplementation(async () => jsonAnswer(200, { ok: true }));

    await client.apiClient(CLAIM, { method: 'POST', bearer: 'linking-token' });
    await client.apiClient(PRODUCTS);

    expect(headersOf(0).Authorization).toBe('Bearer linking-token');
    expect(headersOf(1).Authorization).toBe('Bearer app-jwt-0');
  });

  it('its 401 is thrown as it is: no renewal, no /auth/refresh, nothing cleared or reported, no navigation', async () => {
    await holdBearer('app-jwt-0');
    const renewer = countingRenewer();
    session.registerEmbeddedRenewer(renewer);
    fetchMock.mockImplementation(async () => jsonAnswer(401, EXCHANGE_REFUSED));

    const error = await rejectionOf(client.apiClient(EXCHANGE, { method: 'POST', bearer: 'raw-shopify-id-token' }));

    expect(error).toBeInstanceOf(client.ApiError);
    expect(error).toMatchObject({
      status: 401,
      code: ErrorCodes.AUTHENTICATION_ERROR,
      message: 'The Shopify session token is not valid.',
      details: EXCHANGE_REFUSED,
    });
    expect(requests()).toEqual([`POST ${API}${EXCHANGE}`]);
    expect(renewer).not.toHaveBeenCalled();
    expect(lost).not.toHaveBeenCalled();
    expect(session.getEmbeddedBearer()).toBe('app-jwt-0');
    expect(navigated()).toBe(false);
  });

  it('its other failures are the usual ApiErrors', async () => {
    const body = { detail: { message: 'This shop is not linked.', error_code: 'SHOP_NOT_LINKED', claim_integration_id: null } };
    fetchMock.mockImplementation(async () => jsonAnswer(409, body));

    const error = await rejectionOf(client.apiClient(EXCHANGE, { method: 'POST', bearer: 'raw-shopify-id-token' }));

    expect(error).toMatchObject({ status: 409, message: 'This shop is not linked.', details: body });
  });
});

describe('the per-request bearer option in standalone mode', () => {
  beforeEach(async () => {
    vi.resetModules();
    session = await import('@/lib/auth/embedded-session');
    token = await import('@/lib/auth/token');
    client = await import('@/lib/api/client');
    ({ ErrorCodes } = await import('@/lib/api/errors'));
  });

  it('is sent with the cookies, and its 401 neither refreshes nor signs out', async () => {
    token.setToken('standalone-access-token');
    fetchMock.mockImplementation(async () => jsonAnswer(401, { detail: 'Could not validate credentials' }));

    const error = await rejectionOf(client.apiClient(CLAIM, { bearer: 'linking-token' }));

    expect(error).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(requests()).toEqual([`GET ${API}${CLAIM}`]);
    expect(headersOf(0).Authorization).toBe('Bearer linking-token');
    expect(initOf(0).credentials).toBe('include');
    expect(token.getBearerToken()).toBe('standalone-access-token');
    expect(navigated()).toBe(false);
  });

  it('standalone requests send the cookies and never call a renewer', async () => {
    const renewer = countingRenewer();
    session.registerEmbeddedRenewer(renewer);
    fetchMock.mockImplementation(async () => jsonAnswer(200, { ok: true }));

    await client.apiClient(PRODUCTS);
    await client.openStream(GET_STREAM).catch(() => undefined);

    expect(initOf(0).credentials).toBe('include');
    expect(initOf(1).credentials).toBe('include');
    expect(renewer).not.toHaveBeenCalled();
  });
});

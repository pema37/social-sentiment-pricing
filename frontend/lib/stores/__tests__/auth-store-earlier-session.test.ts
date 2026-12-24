// frontend/lib/stores/__tests__/auth-store-earlier-session.test.ts

/**
 * What was sent in a session that is over (2026-12-23). The API client applied an answer
 * whenever it came. After a Sign Out and a sign-in as somebody else:
 * - a refresh (POST /auth/refresh) of the earlier session signed the new account out when it was
 *   refused, and gave the new account's requests the old account's token when it was not;
 * - a request of the earlier session that was answered 401 was sent again as the new account,
 *   and signed it out when it had been sent again before.
 *
 * The real auth store and the real API client; only fetch is replaced. Requests to the products
 * route stand for the pages' requests: each test says what they are answered, and when.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient, openStream, postBlob } from '@/lib/api/client';
import { getBearerToken, isAuthenticated, removeAllTokens, setToken } from '@/lib/auth/token';
import { useAuthStore } from '@/lib/stores/auth-store';

const PRODUCTS = '/api/v1/products/';
const OTHER = { id: 'u-2', email: 'other@example.com', full_name: 'Other', role: 'USER', is_active: true };

interface Refresh {
  answer: (response: Response) => void;
  signal: AbortSignal | null | undefined;
}

/** The refreshes sent, in order; each waits for its test to answer it. */
let refreshes: Refresh[];
/** "path token" of every other request, in order. */
let sent: string[];
/** The access tokens the products route accepts. */
let accepted: string[];
/** When not null, the products route's answers wait here for their test to give them. */
let held: ((response: Response) => void)[] | null;

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

const REFUSED = () => json(401, { detail: 'Could not validate credentials' });
const RENEWED = (token: string) => () => json(200, { access_token: token, refresh_token: 'unused' });

function answerRequest(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const path = new URL(String(input), 'https://api.example.test').pathname;
  if (path === '/api/v1/auth/refresh') {
    // Like the network when an answer has just come in: it arrives although the request was aborted.
    return new Promise((answer) => refreshes.push({ answer, signal: init?.signal }));
  }
  const token = new Headers(init?.headers).get('Authorization')?.replace('Bearer ', '') ?? 'none';
  sent.push(`${path} ${token}`);
  if (path === '/api/v1/auth/logout') return Promise.resolve(json(200, { message: 'ok' }));
  if (path === '/api/v1/auth/login') return Promise.resolve(json(200, { access_token: 'other-1', refresh_token: 'x' }));
  if (path === '/api/v1/auth/me') return Promise.resolve(json(200, OTHER));
  const waiting = held;
  if (waiting) return new Promise((answer) => waiting.push(answer));
  return Promise.resolve(accepted.includes(token) ? json(200, { items: [], as: token }) : REFUSED());
}

/** "path token" of the requests to the products route, in order. */
const sentToProducts = () => sent.filter((request) => request.startsWith(PRODUCTS));

/** The number of requests to the products route that wait for their answer. */
const heldCount = () => held?.length;

/** Each way the app sends a request; the error it ends with, or what it answers. */
const CLIENTS: [string, () => Promise<unknown>][] = [
  ['apiClient', () => apiClient(PRODUCTS, { method: 'POST', body: { title: 'Mug' } })],
  ['postBlob', () => postBlob(PRODUCTS, { days: 30 })],
  ['openStream', () => openStream(PRODUCTS)],
];

/** A page's request of the first account that has to wait for a refresh, which is running when this returns. */
async function aWaitingRequest(): Promise<{ request: Promise<unknown> }> {
  const request = apiClient(PRODUCTS).catch((error: unknown) => error);
  await vi.waitFor(() => expect(refreshes).toHaveLength(1));
  return { request };
}

const signInAsTheOther = () => useAuthStore.getState().login(OTHER.email, 'correct horse');

beforeEach(() => {
  [refreshes, sent, accepted, held] = [[], [], ['other-1'], null];
  vi.stubGlobal('fetch', vi.fn(answerRequest));
  window.history.replaceState({}, '', '/login');
  useAuthStore.setState({ user: null, isAuthenticated: false, signedOut: false, sessionCheckFailed: false });
  setToken('first-1');
});

afterEach(async () => {
  // None stays running for the next test.
  refreshes.forEach(({ answer }) => answer(REFUSED()));
  await new Promise((done) => setTimeout(done));
  removeAllTokens();
  vi.unstubAllGlobals();
});

describe('an earlier session\'s refresh, answered after a Sign Out and another sign-in', () => {
  it.each([
    ['refused', REFUSED],
    ['done', RENEWED('first-2')],
    ['cannot be read', () => new Response('<html>', { status: 200 })],
  ])('changes nothing for the new account when it was %s', async (_what, answer) => {
    const waiting = await aWaitingRequest();
    await useAuthStore.getState().logout();
    expect(await signInAsTheOther()).toEqual({ success: true });

    refreshes[0].answer(answer());

    // The old page's request ends as one that could not be sent now; it never goes as the other account.
    expect(await waiting.request).toMatchObject({ status: 503 });
    expect(getBearerToken()).toBe('other-1');
    expect(isAuthenticated()).toBe(true);
    expect(useAuthStore.getState()).toMatchObject({ user: OTHER, isAuthenticated: true });
    expect(await apiClient(PRODUCTS)).toMatchObject({ as: 'other-1' });
    expect(sentToProducts()).toEqual([`${PRODUCTS} first-1`, `${PRODUCTS} other-1`]);
  });

  it('is aborted at the Sign Out, so that its cookies are not set over the new ones', async () => {
    await aWaitingRequest();
    expect(refreshes[0].signal?.aborted).toBe(false);

    void useAuthStore.getState().logout();

    expect(refreshes[0].signal?.aborted).toBe(true);
  });

  it('is not what a request of the new account waits for', async () => {
    await aWaitingRequest();
    await useAuthStore.getState().logout();
    await signInAsTheOther();
    accepted = ['other-2']; // the new account's token has expired

    const both = Promise.all([apiClient(PRODUCTS), apiClient(PRODUCTS)]);
    await vi.waitFor(() => expect(refreshes).toHaveLength(2));
    // The old one ends while the new account's is running: that stays the one refresh of both.
    refreshes[0].answer(REFUSED());
    const third = apiClient(PRODUCTS);
    await vi.waitFor(() => expect(sentToProducts()).toHaveLength(4));
    refreshes[1].answer(RENEWED('other-2')());

    expect(await Promise.all([both, third])).toMatchObject([[{ as: 'other-2' }, { as: 'other-2' }], { as: 'other-2' }]);
    expect(refreshes).toHaveLength(2);
    expect(refreshes[1].signal?.aborted).toBe(false);
  });
});

describe('an earlier session\'s request, answered 401 after a Sign Out and another sign-in', () => {
  it.each(CLIENTS)('is not sent again as the new account (%s)', async (_client, send) => {
    held = [];
    const request = send().catch((error: unknown) => error);
    await vi.waitFor(() => expect(heldCount()).toBe(1));
    await useAuthStore.getState().logout();
    await signInAsTheOther();

    held[0](REFUSED());

    expect(await request).toMatchObject({ status: 503 });
    expect(sentToProducts()).toEqual([`${PRODUCTS} first-1`]);
    expect(refreshes).toHaveLength(0);
    expect(getBearerToken()).toBe('other-1');
  });

  it.each(CLIENTS)('does not sign the new account out when it had been sent again (%s)', async (_client, send) => {
    const request = send().catch((error: unknown) => error);
    await vi.waitFor(() => expect(refreshes).toHaveLength(1));
    held = [];
    refreshes[0].answer(RENEWED('first-2')());
    await vi.waitFor(() => expect(heldCount()).toBe(1));
    await useAuthStore.getState().logout();
    await signInAsTheOther();

    held[0](REFUSED());

    expect(await request).toMatchObject({ status: 503 });
    expect(sentToProducts()).toEqual([`${PRODUCTS} first-1`, `${PRODUCTS} first-2`]);
    expect(getBearerToken()).toBe('other-1');
    expect(isAuthenticated()).toBe(true);
  });

  it('asks for no new session after a Sign Out alone', async () => {
    held = [];
    const request = apiClient(PRODUCTS).catch((error: unknown) => error);
    await vi.waitFor(() => expect(heldCount()).toBe(1));
    await useAuthStore.getState().logout();

    held[0](REFUSED());

    expect(await request).toMatchObject({ status: 503 });
    expect(refreshes).toHaveLength(0);
    expect(isAuthenticated()).toBe(false);
  });
});

describe('a refresh that is running', () => {
  it('does not sign the tab in again after a Sign Out', async () => {
    const waiting = await aWaitingRequest();
    await useAuthStore.getState().logout();

    refreshes[0].answer(RENEWED('first-2')());

    expect(await waiting.request).toMatchObject({ status: 503 });
    expect(getBearerToken()).toBeNull();
    expect(isAuthenticated()).toBe(false);
  });

  it('is dropped by a sign-in without a Sign Out too', async () => {
    const waiting = await aWaitingRequest();
    expect(await signInAsTheOther()).toEqual({ success: true });
    expect(refreshes[0].signal?.aborted).toBe(true);

    refreshes[0].answer(REFUSED());

    expect(await waiting.request).toMatchObject({ status: 503 });
    expect(getBearerToken()).toBe('other-1');
  });

  it('goes on when a sign-in fails: the session is still the first one', async () => {
    const waiting = await aWaitingRequest();
    vi.mocked(fetch).mockResolvedValueOnce(json(401, { detail: 'Incorrect email or password' }));
    expect(await signInAsTheOther()).toMatchObject({ success: false });
    accepted = ['first-2'];

    refreshes[0].answer(RENEWED('first-2')());

    expect(await waiting.request).toMatchObject({ as: 'first-2' });
    expect(getBearerToken()).toBe('first-2');
  });
});

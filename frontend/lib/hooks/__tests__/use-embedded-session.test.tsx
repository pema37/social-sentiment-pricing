// frontend/lib/hooks/__tests__/use-embedded-session.test.tsx

/**
 * useEmbeddedSession (lib/hooks/use-embedded-session.ts): the sign-in of the app inside the
 * Shopify admin (BUG-902's frontend half, design R9 4.4 to 4.6), with the real session module
 * (lib/auth/embedded-session.ts), API client, token module and auth store. Only fetch, App
 * Bridge's global and window.open are stand-ins. Each test is one framed document: fresh modules,
 * the session mode set to embedded (as the provider does before anything renders).
 *
 * The sequences of design 6.1: 200; 401 then 200; 401 twice; 409 without a claim id -> install
 * start -> open(url, '_top'); the start answering SHOPIFY_CONNECT_JUST_FAILED -> no open; App
 * Bridge never loading -> bridge_unavailable. Also every other row of table 4.4, the renewal the
 * API client asks for, "session lost", and unmounting. Also the 30 s limits of the install start and
 * of the account read (2026-12-23), and refresh()'s onAnswered.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook } from '@testing-library/react';

type HookModule = typeof import('@/lib/hooks/use-embedded-session');
type SessionModule = typeof import('@/lib/auth/embedded-session');
type TokenModule = typeof import('@/lib/auth/token');
type ClientModule = typeof import('@/lib/api/client');
type StoreModule = typeof import('@/lib/stores/auth-store');
type DomainModule = typeof import('@/lib/domain/embedded-session');
type Options = import('@/lib/hooks/use-embedded-session').UseEmbeddedSessionOptions;

const API = 'https://api.example.test';
const EXCHANGE = `${API}/api/v1/auth/shopify/session`;
const INSTALL = `${API}/api/v1/integrations/shopify/install/session`;
const ME = `${API}/api/v1/auth/me`;
const PRODUCTS = '/api/v1/products/';
const SHOP = 'cool-store.myshopify.com';
const INTEGRATION_ID = '0b9f3c1e-5d2a-4f6b-9c8d-7e6f5a4b3c2d';
const CLAIM_ID = '11111111-2222-4333-8444-555555555555';
const AUTHORIZE = 'https://admin.shopify.com/store/cool-store/oauth/authorize?client_id=abc&state=s.xyz';
const PAGE = { pathname: '/dashboard', search: '?embedded=1&shop=cool-store.myshopify.com', href: 'https://app.example.test/dashboard?embedded=1&shop=cool-store.myshopify.com' };

const USER = {
  id: 'user-1',
  email: 'merchant@example.test',
  full_name: 'Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: null,
};

interface Answer {
  status: number;
  body: unknown;
}

type Scripted = Answer | 'network' | 'never';

function sessionAnswer(n: number, extra: Record<string, unknown> = {}): Answer {
  return {
    status: 200,
    body: {
      access_token: `app-jwt-${n}`,
      token_type: 'bearer',
      expires_in: 300,
      shop: SHOP,
      integration_id: INTEGRATION_ID,
      integration_status: 'active',
      needs_reconnect: false,
      claim_integration_id: null,
      ...extra,
    },
  };
}

function refusal(status: number, detail: Record<string, unknown> | string): Answer {
  return { status, body: { detail, error: detail, status_code: status, correlation_id: 'corr' } };
}

const INVALID = refusal(401, { message: 'The Shopify session could not be verified.', error_code: 'SHOPIFY_SESSION_INVALID' });
const NOT_LINKED = refusal(409, { message: 'Not linked.', error_code: 'SHOP_NOT_LINKED', claim_integration_id: null });
const CLAIMABLE = refusal(409, { message: 'Not linked.', error_code: 'SHOP_NOT_LINKED', claim_integration_id: CLAIM_ID });
const JUST_FAILED = refusal(409, { message: 'The last attempt did not finish.', error_code: 'SHOPIFY_CONNECT_JUST_FAILED' });

// ── fetch ────────────────────────────────────────────────────────────────────

const fetchMock = vi.fn<typeof fetch>();
let exchangeAnswers: Scripted[];
let installAnswers: Scripted[];
let meAnswer: Answer;
/** The answer to any other API request: 200 for the bearer `good`, 401 otherwise. */
let goodBearer: string;

/** A stand-in for Response with what the client reads: ok, status, json(). */
function fakeResponse({ status, body }: Answer): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => body } as unknown as Response;
}

function headersOf(init: RequestInit | undefined): Record<string, string> {
  return (init?.headers ?? {}) as Record<string, string>;
}

function answerScripted(next: Scripted | undefined, signal: AbortSignal | null | undefined): Promise<Response> {
  if (next === undefined) return Promise.resolve(fakeResponse({ status: 500, body: { detail: 'not scripted' } }));
  if (next === 'network') return Promise.reject(new TypeError('Failed to fetch'));
  if (next === 'never') {
    return new Promise((_, reject) => {
      signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
    });
  }
  return Promise.resolve(fakeResponse(next));
}

function routeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  if (init?.signal?.aborted) return Promise.reject(new DOMException('Aborted', 'AbortError'));
  if (url.startsWith(EXCHANGE)) return answerScripted(exchangeAnswers.shift(), init?.signal);
  if (url.startsWith(INSTALL)) return answerScripted(installAnswers.shift(), init?.signal);
  if (url === ME) return Promise.resolve(fakeResponse(meAnswer));
  if (headersOf(init).Authorization === `Bearer ${goodBearer}`) {
    return Promise.resolve(fakeResponse({ status: 200, body: { items: [] } }));
  }
  return Promise.resolve(fakeResponse({ status: 401, body: { detail: 'Could not validate credentials' } }));
}

/** "METHOD url" of every request. */
function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

function callsTo(prefix: string) {
  return fetchMock.mock.calls.filter(([input]) => String(input).startsWith(prefix));
}

// ── App Bridge, window.open, location ────────────────────────────────────────

let idTokenCount = 0;
function loadAppBridge(idToken: () => Promise<string> = async () => `id-token-${++idTokenCount}`) {
  const spy = vi.fn(idToken);
  window.shopify = { idToken: spy, config: { shop: SHOP } };
  return spy;
}

let openSpy: ReturnType<typeof vi.fn>;
const realLocation = window.location;
let fakeLocation: { pathname: string; search: string; href: string };

// ── modules ──────────────────────────────────────────────────────────────────

let hooks: HookModule;
let session: SessionModule;
let token: TokenModule;
let client: ClientModule;
let store: StoreModule;
let domain: DomainModule;
let now = 1_000_000;

beforeEach(async () => {
  vi.resetModules();
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  fetchMock.mockReset().mockImplementation(routeFetch);
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  now = 1_000_000;
  vi.spyOn(performance, 'now').mockImplementation(() => now);
  exchangeAnswers = [];
  installAnswers = [];
  meAnswer = { status: 200, body: USER };
  goodBearer = 'app-jwt-1';
  idTokenCount = 0;
  delete window.shopify;
  openSpy = vi.fn(() => null);
  vi.spyOn(window, 'open').mockImplementation(openSpy as unknown as typeof window.open);
  fakeLocation = { ...PAGE };
  Object.defineProperty(window, 'location', { configurable: true, value: fakeLocation });

  session = await import('@/lib/auth/embedded-session');
  token = await import('@/lib/auth/token');
  client = await import('@/lib/api/client');
  store = await import('@/lib/stores/auth-store');
  domain = await import('@/lib/domain/embedded-session');
  hooks = await import('@/lib/hooks/use-embedded-session');
  session.setSessionMode('embedded');
});

afterEach(() => {
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  delete window.shopify;
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

function renderSession(options: Options = { enabled: true }, { strict = false } = {}) {
  return renderHook((props: Options) => hooks.useEmbeddedSession(props), { initialProps: options, reactStrictMode: strict });
}

/** Lets pending promises, and timers due within `ms`, run. */
async function settle(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
    for (let i = 0; i < 20; i += 1) await Promise.resolve();
    await vi.advanceTimersByTimeAsync(0);
  });
}

function navigated(): boolean {
  return fakeLocation.href !== PAGE.href;
}

// ─────────────────────────────────────────────────────────────────────────────
// The sign-in
// ─────────────────────────────────────────────────────────────────────────────

describe('signing in (design 6.1)', () => {
  it('200: exchanges the ID token, holds the app JWT, reads the account with it, then is ready', async () => {
    loadAppBridge();
    exchangeAnswers = [sessionAnswer(1)];
    const { result } = renderSession();
    expect(result.current.status).toBe('connecting');

    await settle();

    expect(result.current.status).toBe('ready');
    expect(result.current.shop).toBe(SHOP);
    expect(result.current.session).toEqual({
      shop: SHOP,
      integrationId: INTEGRATION_ID,
      integrationStatus: 'active',
      needsReconnect: false,
      claimIntegrationId: null,
    });
    expect(result.current.banner).toBeNull();
    expect(result.current.message).toBeNull();

    expect(requests()).toEqual([`POST ${EXCHANGE}`, `GET ${ME}`]);
    const [, exchangeInit] = fetchMock.mock.calls[0];
    expect(headersOf(exchangeInit).Authorization).toBe('Bearer id-token-1');
    expect(exchangeInit?.credentials).toBe('omit');
    const [, meInit] = fetchMock.mock.calls[1];
    expect(headersOf(meInit).Authorization).toBe('Bearer app-jwt-1');
    expect(meInit?.credentials).toBe('omit');

    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
    expect(token.getBearerToken()).toBe('app-jwt-1');
    expect(store.useAuthStore.getState()).toMatchObject({ isAuthenticated: true, user: USER });
    expect(navigated()).toBe(false);
  });

  it('keeps neither token in React state', async () => {
    loadAppBridge();
    exchangeAnswers = [sessionAnswer(1)];
    const { result } = renderSession();
    await settle();

    const visible = JSON.stringify(result.current);
    expect(visible).not.toContain('app-jwt');
    expect(visible).not.toContain('id-token');
  });

  it('gives the raw ID token to nothing that keeps a token', async () => {
    const keepers = [
      vi.spyOn(token, 'setToken'),
      vi.spyOn(token, 'setTokens'),
      vi.spyOn(token, 'setRefreshToken'),
      vi.spyOn(Storage.prototype, 'setItem'),
    ];
    loadAppBridge();
    exchangeAnswers = [INVALID, sessionAnswer(1)];
    renderSession();

    await settle();

    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
    expect(token.getBearerToken()).toBe('app-jwt-1');
    for (const keeper of keepers) expect(keeper).not.toHaveBeenCalled();
    expect(document.cookie).not.toContain('id-token');
    expect(document.cookie).not.toContain('app-jwt');
  });

  it('401 then 200: one more try with a new ID token', async () => {
    const idToken = loadAppBridge();
    exchangeAnswers = [INVALID, sessionAnswer(1)];
    const { result } = renderSession();

    await settle();

    expect(result.current.status).toBe('ready');
    expect(idToken).toHaveBeenCalledTimes(2);
    const exchanges = callsTo(EXCHANGE);
    expect(exchanges).toHaveLength(2);
    expect(headersOf(exchanges[0][1]).Authorization).toBe('Bearer id-token-1');
    expect(headersOf(exchanges[1][1]).Authorization).toBe('Bearer id-token-2');
  });

  it('401 twice: session_refused, with "Try again"; no account read, nothing held', async () => {
    const idToken = loadAppBridge();
    exchangeAnswers = [INVALID, INVALID];
    const { result } = renderSession();

    await settle();

    expect(result.current.status).toBe('session_refused');
    expect(result.current.retryAction).toBe('sign_in');
    expect(result.current.message).toBe(domain.embeddedSessionMessage('session_refused'));
    expect(idToken).toHaveBeenCalledTimes(2);
    expect(requests()).toEqual([`POST ${EXCHANGE}`, `POST ${EXCHANGE}`]);
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(navigated()).toBe(false);
  });

  it('"Try again" signs in again in place, without a reload', async () => {
    loadAppBridge();
    exchangeAnswers = [INVALID, INVALID];
    const { result } = renderSession();
    await settle();
    expect(result.current.status).toBe('session_refused');

    exchangeAnswers = [sessionAnswer(1)];
    act(() => result.current.retry());
    expect(result.current.status).toBe('connecting');
    await settle();

    expect(result.current.status).toBe('ready');
    expect(navigated()).toBe(false);
  });

  it('shows the shop of the URL, then of App Bridge, until the exchange names it', async () => {
    const { result, rerender } = renderSession({ enabled: true, shopHint: 'hint-store.myshopify.com' });
    await settle();
    expect(result.current.shop).toBe('hint-store.myshopify.com');

    rerender({ enabled: true, shopHint: 'other.myshopify.com' });
    expect(result.current.shop).toBe('hint-store.myshopify.com');
  });

  it('takes the shop from App Bridge when the URL has none', async () => {
    loadAppBridge(() => new Promise<string>(() => {}));
    const { result } = renderSession();
    await settle();
    expect(result.current.shop).toBe(SHOP);
  });

  it('is an error when the account cannot be read with the new app JWT', async () => {
    loadAppBridge();
    exchangeAnswers = [sessionAnswer(1)];
    meAnswer = { status: 500, body: { detail: 'Internal Server Error' } };
    const { result } = renderSession();

    await settle();

    expect(result.current.status).toBe('error');
    expect(result.current.retryAction).toBe('sign_in');
    expect(store.useAuthStore.getState().isAuthenticated).toBe(false);
  });

  it('is an error too when an account read before is still held: it may be another one', async () => {
    loadAppBridge();
    exchangeAnswers = [sessionAnswer(1), sessionAnswer(2)];
    const { result } = renderSession();
    await settle();
    expect(result.current.status).toBe('ready');

    meAnswer = { status: 503, body: { detail: 'Service temporarily unavailable' } };
    act(() => result.current.retry());
    await settle();

    // The store keeps the account when nothing answers; the app does not open on it.
    expect(store.useAuthStore.getState()).toMatchObject({ user: USER, isAuthenticated: true, sessionCheckFailed: true });
    expect(result.current.status).toBe('error');
  });
});

describe('the other answers of the exchange (table 4.4)', () => {
  const rows: Array<[string, Scripted, string]> = [
    ['409 SHOP_LINK_AMBIGUOUS', refusal(409, { message: 'm', error_code: 'SHOP_LINK_AMBIGUOUS' }), 'ambiguous'],
    ['403 ACCOUNT_INACTIVE', refusal(403, { message: 'm', error_code: 'ACCOUNT_INACTIVE' }), 'inactive'],
    ['403 ADMIN_ACCOUNT', refusal(403, { message: 'm', error_code: 'ADMIN_ACCOUNT' }), 'admin_account'],
    ['503 SHOPIFY_SESSION_UNAVAILABLE', refusal(503, { message: 'm', error_code: 'SHOPIFY_SESSION_UNAVAILABLE' }), 'unavailable'],
    ['429', refusal(429, 'Rate limit exceeded: 60 per 1 minute'), 'rate_limited'],
    ['500', refusal(500, 'Internal Server Error'), 'error'],
    ['a network error', 'network', 'error'],
    ['a 200 without a token', { status: 200, body: { shop: SHOP } }, 'error'],
  ];

  for (const [name, answer, status] of rows) {
    it(`${name}: ${status}, and no account read`, async () => {
      loadAppBridge();
      exchangeAnswers = [answer];
      const { result } = renderSession();

      await settle();

      expect(result.current.status).toBe(status);
      expect(result.current.message).toBe(domain.embeddedSessionMessage(status as never));
      expect(requests()).toEqual([`POST ${EXCHANGE}`]);
      expect(openSpy).not.toHaveBeenCalled();
      expect(navigated()).toBe(false);
    });
  }

  it('429 asks to wait a minute (Retry-After cannot be read)', async () => {
    loadAppBridge();
    exchangeAnswers = [refusal(429, 'Rate limit exceeded')];
    const { result } = renderSession();
    await settle();

    expect(result.current.message).toBe('Too many attempts. Wait a minute, then try again.');
    expect(result.current.retryAction).toBe('sign_in');
  });

  it('409 SHOP_NOT_LINKED with a claim id: needs_account, the id, and no install', async () => {
    loadAppBridge();
    exchangeAnswers = [CLAIMABLE];
    const { result } = renderSession();

    await settle();

    expect(result.current.status).toBe('needs_account');
    expect(result.current.claimIntegrationId).toBe(CLAIM_ID);
    expect(callsTo(INSTALL)).toHaveLength(0);
    expect(openSpy).not.toHaveBeenCalled();
  });
});

describe('App Bridge', () => {
  it('never loading: bridge_unavailable after 10 s, and nothing sent', async () => {
    const { result } = renderSession();
    await settle(9_000);
    expect(result.current.status).toBe('connecting');

    await settle(1_500);

    expect(result.current.status).toBe('bridge_unavailable');
    expect(result.current.retryAction).toBe('sign_in');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('loading late: "Try again" connects in place', async () => {
    const { result } = renderSession();
    await settle(11_000);
    expect(result.current.status).toBe('bridge_unavailable');

    loadAppBridge();
    exchangeAnswers = [sessionAnswer(1)];
    act(() => result.current.retry());
    await settle();

    expect(result.current.status).toBe('ready');
  });

  it('loading within the 10 s: connects', async () => {
    const { result } = renderSession();
    await settle(3_000);
    loadAppBridge();
    exchangeAnswers = [sessionAnswer(1)];

    await settle(600);

    expect(result.current.status).toBe('ready');
  });

  it('an ID token that does not come within 10 s: bridge_unavailable, nothing sent', async () => {
    loadAppBridge(() => new Promise<string>(() => {}));
    const { result } = renderSession();
    await settle(9_900);
    expect(result.current.status).toBe('connecting');

    await settle(200);

    expect(result.current.status).toBe('bridge_unavailable');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('an ID token request that fails, or answers nothing: bridge_unavailable', async () => {
    loadAppBridge(async () => {
      throw new Error('App Bridge refused');
    });
    const first = renderSession();
    await settle();
    expect(first.result.current.status).toBe('bridge_unavailable');
    first.unmount();

    loadAppBridge(async () => '');
    const second = renderSession();
    await settle();
    expect(second.result.current.status).toBe('bridge_unavailable');
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// Connecting the store (4.4.1)
// ─────────────────────────────────────────────────────────────────────────────

describe('a shop that is not linked, with nothing to claim (4.4.1)', () => {
  it('starts connecting at once: a new ID token to the install start, then the authorize page at top level', async () => {
    const idToken = loadAppBridge();
    exchangeAnswers = [NOT_LINKED];
    installAnswers = [{ status: 200, body: { authorization_url: AUTHORIZE } }];
    const { result } = renderSession();

    await settle();

    expect(requests()).toEqual([`POST ${EXCHANGE}`, `POST ${INSTALL}`]);
    const [, installInit] = callsTo(INSTALL)[0];
    expect(headersOf(installInit).Authorization).toBe('Bearer id-token-2');
    expect(installInit?.credentials).toBe('omit');
    expect(idToken).toHaveBeenCalledTimes(2);
    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(openSpy).toHaveBeenCalledWith(AUTHORIZE, '_top');
    expect(result.current.status).toBe('needs_install');
    expect(result.current.install).toEqual({ phase: 'opened', failure: null });
    expect(result.current.message).toBe('Connecting your store...');
    expect(navigated()).toBe(false);
  });

  it('SHOPIFY_CONNECT_JUST_FAILED: opens nothing, offers "Try again", which sends retry=1', async () => {
    loadAppBridge();
    exchangeAnswers = [NOT_LINKED];
    installAnswers = [JUST_FAILED];
    const { result } = renderSession();

    await settle();

    expect(openSpy).not.toHaveBeenCalled();
    expect(result.current.status).toBe('connect_failed');
    expect(result.current.retryAction).toBe('connect_store');
    expect(String(callsTo(INSTALL)[0][0])).toBe(INSTALL);

    installAnswers = [{ status: 200, body: { authorization_url: AUTHORIZE } }];
    act(() => result.current.connectStore());
    await settle();

    expect(String(callsTo(INSTALL)[1][0])).toBe(`${INSTALL}?retry=1`);
    expect(openSpy).toHaveBeenCalledWith(AUTHORIZE, '_top');
    expect(result.current.status).toBe('needs_install');
  });

  it('opens nothing that is not the authorize page of the Shopify admin', async () => {
    loadAppBridge();
    exchangeAnswers = [NOT_LINKED];
    installAnswers = [{ status: 200, body: { authorization_url: 'https://evil.example.com/store/cool-store/oauth/authorize' } }];
    const { result } = renderSession();

    await settle();

    expect(openSpy).not.toHaveBeenCalled();
    expect(result.current.status).toBe('error');
  });

  it('a 429 from the install start: rate_limited, nothing opened', async () => {
    loadAppBridge();
    exchangeAnswers = [NOT_LINKED];
    installAnswers = [refusal(429, 'Rate limit exceeded')];
    const { result } = renderSession();

    await settle();

    expect(openSpy).not.toHaveBeenCalled();
    expect(result.current.status).toBe('rate_limited');
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// With the API client: renewals, "session lost"
// ─────────────────────────────────────────────────────────────────────────────

async function signedIn() {
  loadAppBridge();
  exchangeAnswers = [sessionAnswer(1)];
  const rendered = renderSession();
  await settle();
  expect(rendered.result.current.status).toBe('ready');
  fetchMock.mockClear();
  return rendered;
}

describe('with the API client', () => {
  it('registers the renewer: a request near the deadline gets a new app JWT first, and the app stays ready', async () => {
    const { result } = await signedIn();
    exchangeAnswers = [sessionAnswer(2)];
    goodBearer = 'app-jwt-2';
    now += 280_000; // 20 s left: within the 30 s margin

    let answer: unknown;
    await act(async () => {
      answer = await client.api.get(PRODUCTS);
    });

    expect(answer).toEqual({ items: [] });
    expect(requests()).toEqual([`POST ${EXCHANGE}`, `GET ${API}${PRODUCTS}`]);
    expect(headersOf(fetchMock.mock.calls[1][1]).Authorization).toBe('Bearer app-jwt-2');
    expect(result.current.status).toBe('ready');
  });

  it('a renewal that is only "not now" keeps the app (the bearer is used until its deadline)', async () => {
    const { result } = await signedIn();
    exchangeAnswers = [refusal(503, { message: 'm', error_code: 'SHOPIFY_SESSION_UNAVAILABLE' })];
    now += 280_000;

    await act(async () => {
      await client.api.get(PRODUCTS);
    });

    expect(result.current.status).toBe('ready');
    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
  });

  it('a refused renewal ends the app with its state, and the auth store forgets the account; nothing navigates', async () => {
    const { result } = await signedIn();
    exchangeAnswers = [CLAIMABLE];
    goodBearer = 'none';

    await act(async () => {
      await client.api.get(PRODUCTS).catch(() => undefined);
    });
    await settle();

    expect(result.current.status).toBe('needs_account');
    expect(result.current.claimIntegrationId).toBe(CLAIM_ID);
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(store.useAuthStore.getState().isAuthenticated).toBe(false);
    expect(navigated()).toBe(false);
  });

  it('a renewal refused because the account is an administrator takes the app down with that card', async () => {
    const { result } = await signedIn();
    exchangeAnswers = [refusal(403, { message: 'm', error_code: 'ADMIN_ACCOUNT' })];
    goodBearer = 'none';

    await act(async () => {
      await client.api.get(PRODUCTS).catch(() => undefined);
    });
    await settle();

    expect(result.current).toMatchObject({ status: 'admin_account', session: null });
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(store.useAuthStore.getState().isAuthenticated).toBe(false);
    expect(navigated()).toBe(false);
  });

  it('a background renewal answering SHOP_NOT_LINKED (no claim id) opens nothing: needs_connect, and Connect sends retry=1', async () => {
    // E.g. the merchant pressed Disconnect on the integrations page; a request near the deadline renews.
    const { result } = await signedIn();
    exchangeAnswers = [NOT_LINKED];
    installAnswers = [{ status: 200, body: { authorization_url: AUTHORIZE } }];
    goodBearer = 'none';
    now += 280_000;

    await act(async () => {
      await client.api.get(PRODUCTS).catch(() => undefined);
    });
    await settle(120_000); // past the install start's 60 s guard: still nothing

    expect(callsTo(INSTALL)).toHaveLength(0);
    expect(openSpy).not.toHaveBeenCalled();
    expect(result.current.status).toBe('needs_connect');
    expect(result.current.retryAction).toBe('connect_store');
    expect(result.current.message).toBe(domain.embeddedSessionMessage('needs_connect'));
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(store.useAuthStore.getState().isAuthenticated).toBe(false);
    expect(navigated()).toBe(false);

    act(() => result.current.connectStore());
    await settle();

    expect(callsTo(INSTALL)).toHaveLength(1);
    expect(String(callsTo(INSTALL)[0][0])).toBe(`${INSTALL}?retry=1`);
    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(openSpy).toHaveBeenCalledWith(AUTHORIZE, '_top');
    expect(result.current.status).toBe('needs_install');
    expect(result.current.install.phase).toBe('opened');
  });

  it('refresh() of a ready app answered SHOP_NOT_LINKED (no claim id): needs_connect, nothing opened', async () => {
    const { result } = await signedIn();
    exchangeAnswers = [NOT_LINKED];
    installAnswers = [{ status: 200, body: { authorization_url: AUTHORIZE } }];

    act(() => result.current.refresh());
    await settle();

    expect(result.current.status).toBe('needs_connect');
    expect(store.useAuthStore.getState().isAuthenticated).toBe(false); // the auth store forgets it too
    expect(callsTo(INSTALL)).toHaveLength(0);
    expect(openSpy).not.toHaveBeenCalled();
  });

  it('a request refused again after a renewal: session_refused, nothing navigates', async () => {
    const { result } = await signedIn();
    exchangeAnswers = [sessionAnswer(2)];
    goodBearer = 'none'; // the API refuses app-jwt-1 and app-jwt-2

    await act(async () => {
      await client.api.get(PRODUCTS).catch(() => undefined);
    });
    await settle();

    expect(result.current.status).toBe('session_refused');
    expect(store.useAuthStore.getState().isAuthenticated).toBe(false);
    expect(navigated()).toBe(false);
  });

  it('refresh() keeps the app while it runs, and shows what the new answer says (a claim banner)', async () => {
    const { result } = await signedIn();
    let answer: (value: Answer) => void = () => {};
    exchangeAnswers = [];
    fetchMock.mockImplementation((input, init) => {
      if (String(input).startsWith(EXCHANGE)) return new Promise((resolve) => (answer = (value) => resolve(fakeResponse(value))));
      return routeFetch(input, init);
    });

    act(() => result.current.refresh());
    await settle();
    expect(result.current.status).toBe('ready');

    await act(async () => answer(sessionAnswer(2, { claim_integration_id: CLAIM_ID })));
    await settle();

    expect(result.current.status).toBe('ready');
    expect(result.current.banner).toBe('claim');
    expect(result.current.session?.claimIntegrationId).toBe(CLAIM_ID);
    expect(session.getEmbeddedBearer()).toBe('app-jwt-2');
  });

  describe('a renewal that names another integration (the store was connected again, or claimed)', () => {
    const OTHER_INTEGRATION = '5f0c2a77-1b3d-4e5f-8a9b-0c1d2e3f4a5b';
    const OTHER_USER = { ...USER, id: 'user-2', email: 'other@example.test', full_name: 'Other' };

    it('takes the app down at once, and shows it again with the account of the new app JWT', async () => {
      const { result } = await signedIn();
      exchangeAnswers = [
        sessionAnswer(2, { integration_id: OTHER_INTEGRATION }),
        sessionAnswer(3, { integration_id: OTHER_INTEGRATION }),
      ];
      goodBearer = 'app-jwt-2';
      now += 280_000;
      // Every state the gate rendered, and the account the store held then.
      const seen: string[] = [];
      let answerMe: () => void = () => {};
      fetchMock.mockImplementation((input, init) => {
        if (String(input) !== ME) return routeFetch(input, init);
        seen.push(`account asked while ${result.current.status}`);
        return new Promise((resolve) => (answerMe = () => resolve(fakeResponse({ status: 200, body: OTHER_USER }))));
      });

      await act(async () => {
        await client.api.get(PRODUCTS);
      });
      await settle();

      expect(result.current.status).toBe('connecting'); // the app is gone until the account is read
      expect(seen).toEqual(['account asked while connecting']);
      await act(async () => answerMe());
      await settle();

      expect(result.current.status).toBe('ready');
      expect(result.current.session?.integrationId).toBe(OTHER_INTEGRATION);
      expect(store.useAuthStore.getState()).toMatchObject({ user: OTHER_USER, isAuthenticated: true });
      expect(headersOf(callsTo(ME)[0][1]).Authorization).toBe('Bearer app-jwt-3');
      expect(callsTo(EXCHANGE)).toHaveLength(2); // the renewal, and one sign-in: no loop
      expect(callsTo(ME)).toHaveLength(1);
      expect(openSpy).not.toHaveBeenCalled();
      expect(navigated()).toBe(false);
    });

    it('after a claim (refresh): the same, once', async () => {
      const { result } = await signedIn();
      exchangeAnswers = [
        sessionAnswer(2, { integration_id: OTHER_INTEGRATION }),
        sessionAnswer(3, { integration_id: OTHER_INTEGRATION }),
      ];

      act(() => result.current.refresh());
      await settle();

      expect(result.current.status).toBe('ready');
      expect(result.current.session?.integrationId).toBe(OTHER_INTEGRATION);
      expect(requests()).toEqual([`POST ${EXCHANGE}`, `POST ${EXCHANGE}`, `GET ${ME}`]);
      expect(session.getEmbeddedBearer()).toBe('app-jwt-3');
    });

    it('stays down when the account cannot be read: an error card with "Try again"', async () => {
      const { result } = await signedIn();
      exchangeAnswers = [
        sessionAnswer(2, { integration_id: OTHER_INTEGRATION }),
        sessionAnswer(3, { integration_id: OTHER_INTEGRATION }),
      ];
      meAnswer = { status: 500, body: { detail: 'Internal Server Error' } };

      act(() => result.current.refresh());
      await settle();

      expect(result.current.status).toBe('error');
      expect(result.current.retryAction).toBe('sign_in');
    });

    it('the same integration again keeps the app up, and asks for no account', async () => {
      const { result } = await signedIn();
      exchangeAnswers = [sessionAnswer(2)];

      act(() => result.current.refresh());
      await settle();

      expect(result.current.status).toBe('ready');
      expect(requests()).toEqual([`POST ${EXCHANGE}`]);
    });
  });

  it('the Reconnect banner: connectStore() from a ready app keeps the app until the top window goes', async () => {
    loadAppBridge();
    exchangeAnswers = [sessionAnswer(1, { needs_reconnect: true, integration_status: 'error' })];
    const { result } = renderSession();
    await settle();
    expect(result.current.banner).toBe('reconnect');

    installAnswers = [{ status: 200, body: { authorization_url: AUTHORIZE } }];
    act(() => result.current.connectStore());
    expect(result.current.status).toBe('ready');
    expect(result.current.install.phase).toBe('starting');
    await settle();

    expect(String(callsTo(INSTALL)[0][0])).toBe(`${INSTALL}?retry=1`);
    expect(openSpy).toHaveBeenCalledWith(AUTHORIZE, '_top');
    expect(result.current.status).toBe('ready');
    expect(result.current.install.phase).toBe('opened');
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// The limits of the calls whose card has no button (2026-12-23)
// ─────────────────────────────────────────────────────────────────────────────

describe('a call that does not answer within 30 s', () => {
  /** Requests to `url` wait for `answer(n)`, also after an abort, as a browser's late answer might. */
  function hold(url: string) {
    const held: Array<(response: Response) => void> = [];
    fetchMock.mockImplementation((input, init) => {
      if (!String(input).startsWith(url)) return routeFetch(input, init);
      return new Promise<Response>((resolve) => held.push(resolve));
    });
    return async (n: number, value: Answer) => {
      await act(async () => held[n](fakeResponse(value)));
      await settle();
    };
  }

  describe('the install start', () => {
    it('fails as a call that failed: the card gets "Try again", and the request is aborted', async () => {
      loadAppBridge();
      exchangeAnswers = [NOT_LINKED];
      installAnswers = ['never'];
      const { result } = renderSession();
      await settle(); // the start is sent once the state that asks for it has rendered
      await settle(29_900);
      expect(result.current).toMatchObject({ status: 'needs_install', install: { phase: 'starting' }, retryAction: null });

      await settle(200);

      expect(result.current).toMatchObject({ status: 'error', install: { phase: 'failed', failure: 'error' }, retryAction: 'sign_in' });
      expect(callsTo(INSTALL)[0][1]?.signal?.aborted).toBe(true);
      expect(callsTo(INSTALL)).toHaveLength(1);
      expect(openSpy).not.toHaveBeenCalled();
      expect(vi.getTimerCount()).toBe(0);
    });

    it('its answer opens nothing afterwards, and changes nothing', async () => {
      loadAppBridge();
      exchangeAnswers = [NOT_LINKED];
      const answer = hold(INSTALL);
      const { result } = renderSession();
      await settle();
      await settle(30_100);
      expect(result.current.status).toBe('error');
      const before = result.current;

      await answer(0, { status: 200, body: { authorization_url: AUTHORIZE } });

      expect(openSpy).not.toHaveBeenCalled();
      expect(result.current).toBe(before);
    });

    it('"Try again" after it works, and the first answer does not get in its way', async () => {
      loadAppBridge();
      exchangeAnswers = [NOT_LINKED, NOT_LINKED];
      const answer = hold(INSTALL);
      const { result } = renderSession();
      await settle();
      await settle(30_100);

      act(() => result.current.retry());
      await settle();
      expect(callsTo(INSTALL)).toHaveLength(2);
      await answer(0, { status: 200, body: { authorization_url: `${AUTHORIZE}&late=1` } });
      expect(openSpy).not.toHaveBeenCalled();
      expect(result.current.install.phase).toBe('starting');

      await answer(1, { status: 200, body: { authorization_url: AUTHORIZE } });
      expect(openSpy).toHaveBeenCalledTimes(1);
      expect(openSpy).toHaveBeenCalledWith(AUTHORIZE, '_top');
      expect(result.current).toMatchObject({ status: 'needs_install', install: { phase: 'opened' } });
      expect(vi.getTimerCount()).toBe(0);
    });

    it('a Reconnect from a ready app keeps the app, and can be tried again', async () => {
      const { result } = await signedIn();
      installAnswers = ['never', { status: 200, body: { authorization_url: AUTHORIZE } }];
      act(() => result.current.connectStore());
      await settle(30_100);
      expect(result.current).toMatchObject({ status: 'ready', install: { phase: 'failed', failure: 'error' } });

      act(() => result.current.connectStore());
      await settle();

      expect(openSpy).toHaveBeenCalledWith(AUTHORIZE, '_top');
      expect(result.current).toMatchObject({ status: 'ready', install: { phase: 'opened' } });
    });

    it('leaves no timer when it answers in time, nor after an unmount', async () => {
      loadAppBridge();
      exchangeAnswers = [NOT_LINKED];
      installAnswers = [{ status: 200, body: { authorization_url: AUTHORIZE } }];
      const first = renderSession();
      await settle();
      expect(first.result.current.install.phase).toBe('opened');
      expect(vi.getTimerCount()).toBe(0);
      first.unmount();

      exchangeAnswers = [NOT_LINKED];
      installAnswers = ['never'];
      const second = renderSession();
      await settle();
      expect(vi.getTimerCount()).toBe(1);
      second.unmount();
      expect(vi.getTimerCount()).toBe(0);
      await settle();
      expect(callsTo(INSTALL)[1][1]?.signal?.aborted).toBe(true);
    });
  });

  describe('reading the account after the exchange', () => {
    it('fails the sign-in: an error card with "Try again"', async () => {
      loadAppBridge();
      exchangeAnswers = [sessionAnswer(1)];
      hold(ME);
      const { result } = renderSession();
      await settle(29_900);
      expect(result.current).toMatchObject({ status: 'connecting', retryAction: null });

      await settle(200);

      expect(result.current).toMatchObject({ status: 'error', session: null, retryAction: 'sign_in' });
      expect(vi.getTimerCount()).toBe(0);
    });

    it('its answer afterwards does not open the app', async () => {
      loadAppBridge();
      exchangeAnswers = [sessionAnswer(1)];
      const answer = hold(ME);
      const { result } = renderSession();
      await settle(30_100);
      const before = result.current;

      await answer(0, { status: 200, body: USER });

      expect(before.status).toBe('error');
      expect(result.current).toBe(before);
    });

    it('"Try again" after it works; the first answer neither opens the app nor names the account', async () => {
      loadAppBridge();
      exchangeAnswers = [sessionAnswer(1), sessionAnswer(2)];
      const answer = hold(ME);
      const { result } = renderSession();
      await settle(30_100);

      act(() => result.current.retry());
      await settle();
      expect(callsTo(ME)).toHaveLength(2);
      await answer(0, { status: 200, body: { ...USER, id: 'user-0', email: 'late@example.test' } });
      expect(result.current.status).toBe('connecting');
      expect(store.useAuthStore.getState().user).toBeNull();

      await answer(1, { status: 200, body: USER });
      expect(result.current.status).toBe('ready');
      expect(store.useAuthStore.getState().user).toEqual(USER);
      expect(vi.getTimerCount()).toBe(0);
    });

    it('leaves no timer when it answers in time, nor after an unmount', async () => {
      const first = await signedIn();
      expect(vi.getTimerCount()).toBe(0);
      first.unmount();

      exchangeAnswers = [sessionAnswer(2)];
      hold(ME);
      const second = renderSession();
      await settle();
      expect(callsTo(ME)).toHaveLength(1);
      expect(vi.getTimerCount()).toBe(1);
      second.unmount();
      expect(vi.getTimerCount()).toBe(0);
    });

    it('two sign-ins at once: the first one\'s limit does not fail the second', async () => {
      loadAppBridge();
      exchangeAnswers = [sessionAnswer(1), sessionAnswer(2)];
      const answer = hold(ME);
      const { result } = renderSession();
      await settle(20_000);
      act(() => result.current.retry());
      await settle(10_200); // the first read has had 30 s, the second 10 s
      expect(result.current.status).toBe('connecting');

      await answer(1, { status: 200, body: USER });
      expect(result.current.status).toBe('ready');
    });
  });

  it('two account reads at once: the sign-in waits for the later one instead of failing', async () => {
    loadAppBridge();
    exchangeAnswers = [sessionAnswer(1)];
    const answer = hold(ME);
    const { result } = renderSession();
    await settle();
    void store.useAuthStore.getState().checkAuth(); // e.g. a page that reads the account again
    await answer(0, { status: 200, body: USER });
    expect(result.current.status).toBe('connecting');

    await answer(1, { status: 200, body: USER });
    expect(result.current.status).toBe('ready');
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// refresh(onAnswered), for the claim banner
// ─────────────────────────────────────────────────────────────────────────────

describe("refresh()'s onAnswered", () => {
  it('is called once the exchange has answered, with the answer in the state', async () => {
    const { result } = await signedIn();
    exchangeAnswers = [sessionAnswer(2, { claim_integration_id: CLAIM_ID })];
    const onAnswered = vi.fn();

    act(() => result.current.refresh(onAnswered));
    expect(onAnswered).not.toHaveBeenCalled();
    await settle();

    expect(onAnswered).toHaveBeenCalledTimes(1);
    expect(result.current.session?.claimIntegrationId).toBe(CLAIM_ID);
  });

  it('is called when the exchange could not be done, and the app stays as it was', async () => {
    const { result } = await signedIn();
    exchangeAnswers = ['network'];
    const onAnswered = vi.fn();

    act(() => result.current.refresh(onAnswered));
    await settle();

    expect(onAnswered).toHaveBeenCalledTimes(1);
    expect(result.current.status).toBe('ready');
  });

  it('is not called after an unmount', async () => {
    const { result, unmount } = await signedIn();
    exchangeAnswers = ['never'];
    const onAnswered = vi.fn();
    act(() => result.current.refresh(onAnswered));
    await settle();

    unmount();
    await settle();

    expect(onAnswered).not.toHaveBeenCalled();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// Mounting and unmounting
// ─────────────────────────────────────────────────────────────────────────────

describe('mounting and unmounting', () => {
  it('does nothing when not enabled (standalone mode)', async () => {
    loadAppBridge();
    const { result } = renderSession({ enabled: false });
    await settle(11_000);

    expect(fetchMock).not.toHaveBeenCalled();
    expect(window.shopify?.idToken).not.toHaveBeenCalled();
    expect(session.hasEmbeddedRenewer()).toBe(false);
    expect(vi.getTimerCount()).toBe(0);

    act(() => result.current.retry());
    act(() => result.current.connectStore());
    await settle();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('registers its renewer while mounted, and unregisters it on unmount', async () => {
    const { unmount } = await signedIn();
    expect(session.hasEmbeddedRenewer()).toBe(true);

    unmount();

    expect(session.hasEmbeddedRenewer()).toBe(false);
  });

  it('after the unmount: an exchange in flight is aborted, and nothing it answers is held or shown', async () => {
    loadAppBridge();
    exchangeAnswers = ['never'];
    const { unmount } = renderSession();
    await settle();
    expect(callsTo(EXCHANGE)).toHaveLength(1);
    const signal = callsTo(EXCHANGE)[0][1]?.signal;

    unmount();
    await settle();

    expect(signal?.aborted).toBe(true);
    expect(requests()).toEqual([`POST ${EXCHANGE}`]); // no second try, no account read
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(vi.getTimerCount()).toBe(0); // the ID-token limit and the renewal's limit are gone
  });

  it('after the unmount: "session lost" is no longer heard (the auth store is left alone)', async () => {
    const { unmount } = await signedIn();
    expect(store.useAuthStore.getState().isAuthenticated).toBe(true);
    unmount();

    session.endEmbeddedSession('request_refused');
    await settle();

    expect(store.useAuthStore.getState().isAuthenticated).toBe(true);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('under React Strict Mode: one App Bridge wait, one exchange, one account read', async () => {
    const { result } = renderSession({ enabled: true }, { strict: true });
    await settle(120);
    const idToken = loadAppBridge();
    exchangeAnswers = [sessionAnswer(1)];

    await settle(600);

    expect(result.current.status).toBe('ready');
    expect(idToken).toHaveBeenCalledTimes(1);
    expect(requests()).toEqual([`POST ${EXCHANGE}`, `GET ${ME}`]);
  });

  it('under React Strict Mode, a shop that is not linked: one exchange, one install start, one open', async () => {
    loadAppBridge();
    exchangeAnswers = [NOT_LINKED];
    installAnswers = [
      { status: 200, body: { authorization_url: AUTHORIZE } },
      { status: 200, body: { authorization_url: AUTHORIZE } },
    ];
    const { result } = renderSession({ enabled: true }, { strict: true });

    await settle();

    expect(requests()).toEqual([`POST ${EXCHANGE}`, `POST ${INSTALL}`]);
    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(result.current.status).toBe('needs_install');
  });

  it('under React Strict Mode with App Bridge already loaded: one ID token', async () => {
    const idToken = loadAppBridge();
    exchangeAnswers = [sessionAnswer(1)];
    const { result } = renderSession({ enabled: true }, { strict: true });

    await settle();

    expect(result.current.status).toBe('ready');
    expect(idToken).toHaveBeenCalledTimes(1);
    expect(callsTo(EXCHANGE)).toHaveLength(1);
  });
});

describe('the limit of a renewal', () => {
  it('is longer than its own waits together: App Bridge, then two ID tokens', () => {
    const waits = domain.APP_BRIDGE_WAIT_MS + domain.MAX_EXCHANGE_ATTEMPTS * domain.ID_TOKEN_TIMEOUT_MS;
    expect(session.EMBEDDED_RENEWAL_TIMEOUT_MS).toBeGreaterThan(waits);
  });
});

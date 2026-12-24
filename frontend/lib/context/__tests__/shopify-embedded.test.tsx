// frontend/lib/context/__tests__/shopify-embedded.test.tsx
//
// BUG-103: inside Shopify Admin, ShopifyEmbeddedProvider waits up to 10 s for App Bridge
// (window.shopify) with a chain of setTimeout polls (a setInterval until 2026-03-21). Nothing
// stopped the chain when the provider unmounted: it kept polling, then set state on the unmounted
// provider and logged an error, and if App Bridge loaded late it stored the session token and ran
// checkAuth() from the dead provider (after a Sign Out had navigated away, for example). Unmounting
// now clears the pending poll, settles the wait, and drops whatever App Bridge answers later.
// React Strict Mode unmounts and remounts once in development: the remount must still connect.
//
// R10-D1 (2026-12-21, BUG-902's frontend half): the waiting moved into useEmbeddedSession
// (lib/hooks/use-embedded-session.ts), which the provider runs in embedded mode. What it does with
// a token changed: it no longer stores the raw ID token as the bearer (setTokens(token, token)); it
// exchanges it (POST /api/v1/auth/shopify/session) and lib/auth/embedded-session.ts holds the app
// JWT. So "stores no token" reads "sends no exchange and holds no app JWT" below, and the
// refreshSessionToken cases became the renewal the API client asks for. The mode is "framed" now,
// not the URL's parameters. Changed assertions, each on purpose:
// - the timer counts include the renewal's time limit of lib/auth/embedded-session.ts while a
//   renewal runs (it is cleared when the renewal ends: one promise turn after the unmount);
// - `sessionError` after 10 s without App Bridge is the bridge_unavailable text of
//   lib/domain/embedded-session.ts, not 'Could not acquire Shopify session token';
// - setTokens is never called (it was called with the raw ID token).

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, renderHook, screen } from '@testing-library/react';
import { useEffect, type ReactNode } from 'react';
import type { DocumentMode } from '@/lib/domain/embedded';

const mocks = vi.hoisted(() => ({
  mode: 'embedded' as 'embedded' | 'standalone',
  checkAuth: vi.fn(),
  auth: { isAuthenticated: true },
}));

// The mode: embedded means framed. A happy-dom window is a top-level one, so the frame check is
// the one thing replaced here; every other rule of lib/domain/embedded.ts is the real one.
vi.mock('@/lib/domain/embedded', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/domain/embedded')>();
  return { ...actual, documentMode: (win: unknown): DocumentMode => (win ? mocks.mode : 'unknown') };
});

// The auth store: checkAuth (GET /auth/me) is the hook's last step, and whether it found the account.
vi.mock('@/lib/stores/auth-store', () => {
  const state = {
    get checkAuth() {
      return mocks.checkAuth;
    },
    get isAuthenticated() {
      return mocks.auth.isAuthenticated;
    },
  };
  return {
    useAuthStore: Object.assign((selector?: (store: typeof state) => unknown) => (selector ? selector(state) : state), {
      getState: () => state,
    }),
  };
});

type ProviderModule = typeof import('../shopify-embedded');
type SessionModule = typeof import('@/lib/auth/embedded-session');
type TokenModule = typeof import('@/lib/auth/token');

const API = 'https://api.example.test';
const EXCHANGE = `${API}/api/v1/auth/shopify/session`;
const SHOP = 'cool-store.myshopify.com';
const EMBEDDED_URL = '?shop=cool-store.myshopify.com&host=YWRtaW4uc2hvcGlmeS5jb20&embedded=1';

const fetchMock = vi.fn<typeof fetch>();
let provider: ProviderModule;
let session: SessionModule;
let token: TokenModule;
const realLocation = window.location;

/** The exchange answers 200 with app-jwt-<n>, n counting the exchanges. */
function exchangeAnswers() {
  let n = 0;
  fetchMock.mockImplementation(async (input) => {
    if (!String(input).startsWith(EXCHANGE)) throw new Error(`unexpected request ${String(input)}`);
    n += 1;
    const body = {
      access_token: `app-jwt-${n}`,
      token_type: 'bearer',
      expires_in: 300,
      shop: SHOP,
      integration_id: '0b9f3c1e-5d2a-4f6b-9c8d-7e6f5a4b3c2d',
      integration_status: 'active',
      needs_reconnect: false,
      claim_integration_id: null,
    };
    return { ok: true, status: 200, json: async () => body } as unknown as Response;
  });
}

/** Each test is one document: fresh modules, so the session mode can be set for it. */
async function newDocument(mode: 'embedded' | 'standalone', search = EMBEDDED_URL) {
  vi.resetModules();
  mocks.mode = mode;
  Object.defineProperty(window, 'location', {
    configurable: true,
    value: { pathname: '/dashboard', search, href: `https://app.example.test/dashboard${search}` },
  });
  session = await import('@/lib/auth/embedded-session');
  token = await import('@/lib/auth/token');
  provider = await import('../shopify-embedded');
}

/**
 * Renders the provider and reads its context. `strict` puts <StrictMode> at the root, as Next.js
 * does: React 19 replays the effects of a new subtree only when StrictMode is above where that
 * subtree starts, so a <StrictMode> inside the wrapper would never unmount and remount anything.
 */
function renderProvider({ strict = false } = {}) {
  return renderHook(() => provider.useShopifyEmbedded(), {
    wrapper: provider.ShopifyEmbeddedProvider,
    reactStrictMode: strict,
  });
}

/** Moves the fake clock on, running the polls (and the promises they settle) that fall due. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

/** App Bridge loads, answering idToken() with this token. */
function loadAppBridge(idTokenValue = 'shopify-id-token') {
  const idToken = vi.fn(async () => idTokenValue);
  window.shopify = { idToken };
  return idToken;
}

function exchanges(): number {
  return fetchMock.mock.calls.filter(([input]) => String(input).startsWith(EXCHANGE)).length;
}

beforeEach(async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  fetchMock.mockReset();
  exchangeAnswers();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  mocks.checkAuth.mockReset().mockResolvedValue(undefined);
  mocks.auth.isAuthenticated = true;
  delete window.shopify;
  await newDocument('embedded');
});

afterEach(() => {
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  delete window.shopify;
});

describe('ShopifyEmbeddedProvider when it unmounts while waiting for App Bridge (BUG-103)', () => {
  it('clears the pending App Bridge poll', async () => {
    const { unmount } = renderProvider();
    await advance(120);
    expect(vi.getTimerCount()).toBe(2); // the next poll, and the renewal's time limit

    unmount();
    expect(vi.getTimerCount()).toBe(1); // the poll is cleared at once
    await act(async () => {});

    expect(vi.getTimerCount()).toBe(0); // and the renewal it belonged to has ended
  });

  it('sends no exchange, holds no app JWT and runs no auth check when App Bridge loads after the unmount', async () => {
    const { unmount } = renderProvider();
    await advance(120);
    unmount();

    const idToken = loadAppBridge();
    await advance(11_000);

    expect(idToken).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(mocks.checkAuth).not.toHaveBeenCalled();
  });

  it('reports nothing when App Bridge never loads after the unmount', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const { unmount } = renderProvider();
    unmount();

    await advance(11_000);

    expect(consoleError).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(mocks.checkAuth).not.toHaveBeenCalled();
  });

  it('drops an ID token that App Bridge answers after the unmount', async () => {
    let answer: (idToken: string) => void = () => {};
    const idToken = vi.fn(() => new Promise<string>((resolve) => (answer = resolve)));
    window.shopify = { idToken };
    const { unmount } = renderProvider();
    await act(async () => {}); // App Bridge is there: the provider asks it for a token
    expect(idToken).toHaveBeenCalledTimes(1);

    unmount();
    await act(async () => answer('late-token'));

    expect(fetchMock).not.toHaveBeenCalled();
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(mocks.checkAuth).not.toHaveBeenCalled();
  });

  it('a renewal asked for after the unmount (by the API client) starts no wait', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const { unmount } = renderProvider();
    unmount();
    await act(async () => {});
    expect(vi.getTimerCount()).toBe(0); // the provider's own wait is gone

    let renewed: string | undefined;
    void session.renewEmbeddedSession().then((outcome) => (renewed = outcome));

    expect(vi.getTimerCount()).toBe(0); // and the renewal starts no poll that outlives it
    await act(async () => {});
    expect(renewed).toBe('unavailable'); // settled at once: the renewer is unregistered

    const idToken = loadAppBridge(); // App Bridge loading later changes nothing
    await advance(11_000);
    expect(idToken).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();
  });

  it('reports nothing when App Bridge turns down the token request after the unmount', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    let refuse: (error: Error) => void = () => {};
    const idToken = vi.fn(() => new Promise<string>((_, reject) => (refuse = reject)));
    window.shopify = { idToken };
    const { unmount } = renderProvider();
    await act(async () => {}); // App Bridge is there: the provider asks it for a token
    expect(idToken).toHaveBeenCalledTimes(1);

    unmount();
    await act(async () => refuse(new Error('Session token request failed')));

    expect(consoleError).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(mocks.checkAuth).not.toHaveBeenCalled();
  });
});

describe('ShopifyEmbeddedProvider while mounted', () => {
  it('connects when App Bridge loads, and leaves no timer behind', async () => {
    const stores = [vi.spyOn(token, 'setToken'), vi.spyOn(token, 'setTokens'), vi.spyOn(token, 'setRefreshToken')];
    const { result } = renderProvider();
    await advance(120);
    expect(result.current.isSessionReady).toBe(false);

    loadAppBridge();
    await advance(500);

    expect(exchanges()).toBe(1);
    for (const store of stores) expect(store).not.toHaveBeenCalled(); // the raw ID token is stored nowhere
    expect((fetchMock.mock.calls[0][1]?.headers as Record<string, string>).Authorization).toBe('Bearer shopify-id-token');
    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
    expect(mocks.checkAuth).toHaveBeenCalledTimes(1);
    expect(result.current.isSessionReady).toBe(true);
    expect(result.current.sessionError).toBeNull();
    expect(result.current.session.status).toBe('ready');
    expect(vi.getTimerCount()).toBe(0);
  });

  it('stops waiting after 10 s with an error, so the dashboard does not hang', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const { result } = renderProvider();

    await advance(11_000);

    expect(result.current.isSessionReady).toBe(true);
    expect(result.current.session.status).toBe('bridge_unavailable');
    expect(result.current.sessionError).toBe(result.current.session.message);
    expect(result.current.sessionError).toMatch(/blocker/);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('still connects under React Strict Mode, which unmounts and remounts once', async () => {
    const { result, unmount } = renderProvider({ strict: true });
    await advance(120);
    expect(vi.getTimerCount()).toBe(2); // one wait (not one per mount), and one renewal's limit
    expect(result.current.isSessionReady).toBe(false); // the first mount's wait ended silently
    expect(result.current.sessionError).toBeNull();

    loadAppBridge();
    await advance(500);

    expect(result.current.isSessionReady).toBe(true);
    expect(result.current.sessionError).toBeNull();
    expect(exchanges()).toBe(1);
    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
    expect(mocks.checkAuth).toHaveBeenCalledTimes(1);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('asks an already loaded App Bridge for one token under Strict Mode', async () => {
    const idToken = loadAppBridge(); // the CDN script usually loads before React mounts
    const { result } = renderProvider({ strict: true });

    await advance(0);

    expect(idToken).toHaveBeenCalledTimes(1);
    expect(exchanges()).toBe(1);
    expect(mocks.checkAuth).toHaveBeenCalledTimes(1);
    expect(result.current.isSessionReady).toBe(true);
    expect(result.current.sessionError).toBeNull();
  });

  it('neither waits nor polls outside Shopify Admin', async () => {
    await newDocument('standalone', '');
    const idToken = loadAppBridge();
    const { result } = renderProvider();

    expect(result.current.mode).toBe('standalone');
    expect(result.current.isEmbedded).toBe(false);
    expect(result.current.isSessionReady).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
    await advance(11_000);
    expect(idToken).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(session.hasEmbeddedRenewer()).toBe(false);
  });
});

describe('ShopifyEmbeddedProvider: the mode and the token (R10-D1)', () => {
  it('a top-level page stays standalone whatever its URL says (?embedded=1&shop&host)', async () => {
    await newDocument('standalone', EMBEDDED_URL);
    loadAppBridge();
    const { result } = renderProvider();
    await advance(1_000);

    expect(result.current).toMatchObject({ mode: 'standalone', isEmbedded: false, shopDomain: null, isSessionReady: true, sessionError: null });
    expect(session.getSessionMode()).toBe('standalone');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('a framed page is embedded without any parameter, and its shop comes from App Bridge or the exchange', async () => {
    await newDocument('embedded', '');
    window.shopify = { idToken: vi.fn(() => new Promise<string>(() => {})), config: { shop: 'From-Bridge.myshopify.com' } };
    const { result } = renderProvider();
    await advance(0);

    expect(result.current.mode).toBe('embedded');
    expect(result.current.isEmbedded).toBe(true);
    expect(result.current.shopDomain).toBe('from-bridge.myshopify.com');
  });

  it("shows the URL's shop while connecting, then the exchange's", async () => {
    await newDocument('embedded', '?shop=url-store.myshopify.com&embedded=1');
    const { result } = renderProvider();
    await advance(0);
    expect(result.current.shopDomain).toBe('url-store.myshopify.com');

    loadAppBridge();
    await advance(500);
    expect(result.current.shopDomain).toBe(SHOP);
  });

  it('ignores a URL shop that is not a shop host', async () => {
    await newDocument('embedded', '?shop=evil.example.com&embedded=1');
    const { result } = renderProvider();
    await advance(0);
    expect(result.current.shopDomain).toBeNull();
  });

  it('sets the session mode before any child effect can call the API', async () => {
    const seen: boolean[] = [];
    function Child() {
      useEffect(() => {
        seen.push(session.isEmbeddedSession());
      }, []);
      return null;
    }
    render(
      <provider.ShopifyEmbeddedProvider>
        <Child />
      </provider.ShopifyEmbeddedProvider>
    );

    expect(seen).toEqual([true]);
  });

  it('never puts the raw ID token into the bearer slot; the bearer is the app JWT', async () => {
    let bearerWhileExchanging: string | null = 'not read';
    fetchMock.mockImplementationOnce(async () => {
      bearerWhileExchanging = token.getBearerToken();
      return { ok: false, status: 503, json: async () => ({}) } as unknown as Response;
    });
    const idToken = loadAppBridge('raw-shopify-id-token');
    const { result } = renderProvider();
    await advance(0);
    expect(result.current.session.status).toBe('error');
    expect(bearerWhileExchanging).toBeNull(); // the ID token was the exchange's own bearer only
    expect(token.getBearerToken()).toBeNull();

    exchangeAnswers();
    act(() => result.current.session.retry());
    await advance(0);

    expect(idToken).toHaveBeenCalledTimes(2);
    expect(token.getBearerToken()).toBe('app-jwt-1');
  });

  it('no longer offers refreshSessionToken (the API client renews the app JWT itself)', () => {
    const { result } = renderProvider();
    expect('refreshSessionToken' in result.current).toBe(false);
    expect('hostParam' in result.current).toBe(false);
    expect(session.hasEmbeddedRenewer()).toBe(true);
  });

  it('gives the gate the session state and its actions: "Try again" signs in again in place', async () => {
    function Gate() {
      const { session: embedded } = provider.useShopifyEmbedded();
      return (
        <div>
          <p data-testid="status">{embedded.status}</p>
          <button onClick={embedded.retry}>Try again</button>
        </div>
      );
    }
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <provider.ShopifyEmbeddedProvider>{children}</provider.ShopifyEmbeddedProvider>
    );
    render(<Gate />, { wrapper: Wrapper });
    await advance(11_000);
    expect(screen.getByTestId('status').textContent).toBe('bridge_unavailable');

    loadAppBridge();
    act(() => screen.getByRole('button', { name: 'Try again' }).click());
    await advance(0);

    expect(screen.getByTestId('status').textContent).toBe('ready');
    expect(exchanges()).toBe(1);
  });

  it('outside a provider: the mode is unknown and nothing is ready', () => {
    const { result } = renderHook(() => provider.useShopifyEmbedded());
    expect(result.current).toMatchObject({ mode: 'unknown', isEmbedded: false, isSessionReady: false, shopDomain: null, sessionError: null });
    expect(result.current.session.status).toBe('connecting');
    expect(() => result.current.session.retry()).not.toThrow();
  });
});

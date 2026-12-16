// frontend/lib/context/__tests__/shopify-embedded.test.tsx
//
// BUG-103: inside Shopify Admin, ShopifyEmbeddedProvider waits up to 10 s for App Bridge
// (window.shopify) with a chain of setTimeout polls (a setInterval until 2026-03-21). Nothing
// stopped the chain when the provider unmounted: it kept polling, then set state on the unmounted
// provider and logged an error, and if App Bridge loaded late it stored the session token and ran
// checkAuth() from the dead provider (after a Sign Out had navigated away, for example). Unmounting
// now clears the pending poll, settles the wait, and drops whatever App Bridge answers later.
// React Strict Mode unmounts and remounts once in development: the remount must still connect.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  params: new URLSearchParams(),
  setTokens: vi.fn(),
  checkAuth: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useSearchParams: () => mocks.params,
}));

vi.mock('@/lib/auth/token', () => ({
  setTokens: mocks.setTokens,
}));

vi.mock('@/lib/stores/auth-store', () => ({
  useAuthStore: () => ({ checkAuth: mocks.checkAuth }),
}));

import { ShopifyEmbeddedProvider, useShopifyEmbedded } from '../shopify-embedded';

const EMBEDDED_PARAMS = {
  shop: 'cool-store.myshopify.com',
  host: 'YWRtaW4uc2hvcGlmeS5jb20',
  embedded: '1',
};

/**
 * Renders the provider and reads its context. `strict` puts <StrictMode> at the root, as Next.js
 * does: React 19 replays the effects of a new subtree only when StrictMode is above where that
 * subtree starts, so a <StrictMode> inside the wrapper would never unmount and remount anything.
 */
function renderProvider({ strict = false } = {}) {
  return renderHook(() => useShopifyEmbedded(), {
    wrapper: ShopifyEmbeddedProvider,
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
function loadAppBridge(token = 'session-token') {
  const idToken = vi.fn(async () => token);
  window.shopify = { idToken };
  return idToken;
}

describe('ShopifyEmbeddedProvider when it unmounts while waiting for App Bridge (BUG-103)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    mocks.params = new URLSearchParams(EMBEDDED_PARAMS);
    mocks.setTokens.mockReset();
    mocks.checkAuth.mockReset().mockResolvedValue(undefined);
    delete window.shopify;
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    delete window.shopify;
  });

  it('clears the pending App Bridge poll', async () => {
    const { unmount } = renderProvider();
    await advance(120);
    expect(vi.getTimerCount()).toBe(1); // the next poll

    unmount();

    expect(vi.getTimerCount()).toBe(0);
  });

  it('stores no token and runs no auth check when App Bridge loads after the unmount', async () => {
    const { unmount } = renderProvider();
    await advance(120);
    unmount();

    const idToken = loadAppBridge();
    await advance(11_000);

    expect(idToken).not.toHaveBeenCalled();
    expect(mocks.setTokens).not.toHaveBeenCalled();
    expect(mocks.checkAuth).not.toHaveBeenCalled();
  });

  it('reports nothing when App Bridge never loads after the unmount', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const { unmount } = renderProvider();
    unmount();

    await advance(11_000);

    expect(consoleError).not.toHaveBeenCalled();
    expect(mocks.setTokens).not.toHaveBeenCalled();
    expect(mocks.checkAuth).not.toHaveBeenCalled();
  });

  it('drops a session token that App Bridge answers after the unmount', async () => {
    let answer: (token: string) => void = () => {};
    const idToken = vi.fn(() => new Promise<string>((resolve) => (answer = resolve)));
    window.shopify = { idToken };
    const { unmount } = renderProvider();
    await act(async () => {}); // App Bridge is there: the provider asks it for a token
    expect(idToken).toHaveBeenCalledTimes(1);

    unmount();
    await act(async () => answer('late-token'));

    expect(mocks.setTokens).not.toHaveBeenCalled();
    expect(mocks.checkAuth).not.toHaveBeenCalled();
  });

  it('settles a token refresh that is still waiting for App Bridge, with null', async () => {
    const { result, unmount } = renderProvider();
    let refreshed: string | null | undefined;
    void result.current.refreshSessionToken().then((token) => (refreshed = token));
    expect(vi.getTimerCount()).toBe(2); // the provider's own wait and the refresh's

    unmount();
    expect(vi.getTimerCount()).toBe(0);
    await act(async () => {});

    expect(refreshed).toBeNull();
    expect(mocks.setTokens).not.toHaveBeenCalled();
  });

  it('starts no wait for a token refresh asked for after the unmount', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const { result, unmount } = renderProvider();
    const { refreshSessionToken } = result.current; // a child can keep the function it was given
    unmount();
    expect(vi.getTimerCount()).toBe(0); // the provider's own wait is gone

    let refreshed: string | null | undefined;
    void refreshSessionToken().then((token) => (refreshed = token));

    expect(vi.getTimerCount()).toBe(0); // and the refresh starts no poll that outlives it
    await act(async () => {});
    expect(refreshed).toBeNull(); // settled at once, without waiting for the clock

    const idToken = loadAppBridge(); // App Bridge loading later changes nothing
    await advance(11_000);
    expect(idToken).not.toHaveBeenCalled();
    expect(mocks.setTokens).not.toHaveBeenCalled();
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
    expect(mocks.setTokens).not.toHaveBeenCalled();
    expect(mocks.checkAuth).not.toHaveBeenCalled();
  });
});

describe('ShopifyEmbeddedProvider while mounted', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    mocks.params = new URLSearchParams(EMBEDDED_PARAMS);
    mocks.setTokens.mockReset();
    mocks.checkAuth.mockReset().mockResolvedValue(undefined);
    delete window.shopify;
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    delete window.shopify;
  });

  it('connects when App Bridge loads, and leaves no timer behind', async () => {
    const { result } = renderProvider();
    await advance(120);
    expect(result.current.isSessionReady).toBe(false);

    loadAppBridge();
    await advance(500);

    expect(mocks.setTokens).toHaveBeenCalledWith('session-token', 'session-token');
    expect(mocks.checkAuth).toHaveBeenCalledTimes(1);
    expect(result.current.isSessionReady).toBe(true);
    expect(result.current.sessionError).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('stops waiting after 10 s with an error, so the dashboard does not hang', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const { result } = renderProvider();

    await advance(11_000);

    expect(result.current.isSessionReady).toBe(true);
    expect(result.current.sessionError).toBe('Could not acquire Shopify session token');
    expect(mocks.setTokens).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('still connects under React Strict Mode, which unmounts and remounts once', async () => {
    const { result, unmount } = renderProvider({ strict: true });
    await advance(120);
    expect(vi.getTimerCount()).toBe(1); // one wait, not one per mount
    expect(result.current.isSessionReady).toBe(false); // the first mount's wait ended silently
    expect(result.current.sessionError).toBeNull();

    loadAppBridge();
    await advance(500);

    expect(result.current.isSessionReady).toBe(true);
    expect(result.current.sessionError).toBeNull();
    expect(mocks.setTokens).toHaveBeenCalledWith('session-token', 'session-token');
    expect(mocks.checkAuth).toHaveBeenCalledTimes(1);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('asks an already loaded App Bridge for one token under Strict Mode', async () => {
    const idToken = loadAppBridge(); // the CDN script usually loads before React mounts
    const { result } = renderProvider({ strict: true });

    await act(async () => {});

    expect(idToken).toHaveBeenCalledTimes(1);
    expect(mocks.setTokens).toHaveBeenCalledTimes(1);
    expect(mocks.checkAuth).toHaveBeenCalledTimes(1);
    expect(result.current.isSessionReady).toBe(true);
    expect(result.current.sessionError).toBeNull();
  });

  it('neither waits nor polls outside Shopify Admin', () => {
    mocks.params = new URLSearchParams();
    const { result } = renderProvider();

    expect(result.current.isEmbedded).toBe(false);
    expect(result.current.isSessionReady).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });
});

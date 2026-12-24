// frontend/lib/auth/__tests__/token.test.ts

/**
 * lib/auth/token.ts by session mode (design R9 4.5, 4.6; BUG-902's frontend half).
 *
 * Standalone (a top-level document, and any document before its mode is set): what it always
 * did. The `ssp_auth` hint cookie, and the access token of the last sign-in or refresh in memory.
 *
 * Embedded (a document framed in the Shopify admin): two variables, not one shared slot. The
 * bearer is the app JWT of the embedded session (lib/auth/embedded-session.ts); the standalone
 * slot and the hint cookie are neither read nor written, because they belong to the browser's
 * standalone session. removeAllTokens() clears only the embedded bearer.
 *
 * Each test starts from fresh modules: the mode is set once per document.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

type TokenModule = typeof import('@/lib/auth/token');
type SessionModule = typeof import('@/lib/auth/embedded-session');

let token: TokenModule;
let session: SessionModule;

function hasHintCookie(): boolean {
  return document.cookie.split(';').some((c) => c.trim().startsWith('ssp_auth=1'));
}

/** The hint cookie a standalone sign-in in this browser left (set as other tests set it). */
function setStandaloneHintCookie() {
  document.cookie = 'ssp_auth=1; path=/';
}

function clearHintCookie() {
  document.cookie = 'ssp_auth=; path=/; max-age=0';
}

/** Puts `jwt` in the embedded bearer the way the app does: through a renewal. */
async function holdEmbeddedBearer(jwt: string) {
  session.registerEmbeddedRenewer(async () => ({ outcome: 'renewed', accessToken: jwt, expiresIn: 300 }));
  await expect(session.renewEmbeddedSession()).resolves.toBe('renewed');
}

beforeEach(async () => {
  vi.resetModules();
  clearHintCookie();
  session = await import('@/lib/auth/embedded-session');
  token = await import('@/lib/auth/token');
});

afterEach(() => {
  clearHintCookie();
});

describe('standalone mode: unchanged', () => {
  it('setToken holds the access token in memory for the bearer header and sets the hint cookie', () => {
    token.setToken('standalone-access-token');

    expect(token.getBearerToken()).toBe('standalone-access-token');
    expect(token.getToken()).toBe('standalone-access-token');
    expect(token.isAuthenticated()).toBe(true);
    expect(hasHintCookie()).toBe(true);
  });

  it('counts the hint cookie alone as a session (the cookie flow)', () => {
    setStandaloneHintCookie();

    expect(token.getBearerToken()).toBeNull();
    expect(token.getToken()).toBe('httponly');
    expect(token.isAuthenticated()).toBe(true);
    expect(token.canRefresh()).toBe(true);
  });

  it('removeAllTokens clears the bearer and the hint cookie', () => {
    token.setToken('standalone-access-token');
    setStandaloneHintCookie();

    token.removeAllTokens();

    expect(token.getBearerToken()).toBeNull();
    expect(hasHintCookie()).toBe(false);
    expect(token.isAuthenticated()).toBe(false);
  });

  it('never reads the embedded bearer', async () => {
    await holdEmbeddedBearer('app-jwt');

    expect(token.getBearerToken()).toBeNull();
    expect(token.isAuthenticated()).toBe(false);
  });
});

describe('embedded mode', () => {
  beforeEach(() => {
    session.setSessionMode('embedded');
  });

  it('getBearerToken is the embedded bearer, never the standalone slot', async () => {
    expect(token.getBearerToken()).toBeNull();

    await holdEmbeddedBearer('app-jwt');

    expect(token.getBearerToken()).toBe('app-jwt');
    expect(token.getToken()).toBe('app-jwt');
  });

  it('isAuthenticated counts the embedded bearer, and not the hint cookie of the standalone session', async () => {
    setStandaloneHintCookie();
    expect(token.isAuthenticated()).toBe(false);
    expect(token.getToken()).toBeNull();
    expect(token.canRefresh()).toBe(false);

    await holdEmbeddedBearer('app-jwt');

    expect(token.isAuthenticated()).toBe(true);
    expect(token.canRefresh()).toBe(true); // a renewer is registered
  });

  it('removeAllTokens clears only the embedded bearer and leaves the hint cookie alone', async () => {
    setStandaloneHintCookie();
    await holdEmbeddedBearer('app-jwt');

    token.removeAllTokens();

    expect(session.getEmbeddedBearer()).toBeNull();
    expect(token.getBearerToken()).toBeNull();
    expect(token.isAuthenticated()).toBe(false);
    expect(hasHintCookie()).toBe(true);
  });

  it('removeToken does the same', async () => {
    setStandaloneHintCookie();
    await holdEmbeddedBearer('app-jwt');

    token.removeToken();

    expect(session.getEmbeddedBearer()).toBeNull();
    expect(hasHintCookie()).toBe(true);
  });

  it('setToken and setTokens write nothing: no bearer slot, no hint cookie', async () => {
    token.setToken('a-shopify-id-token-or-a-login-token');
    token.setTokens('another-token', 'a-refresh-token');

    expect(token.getBearerToken()).toBeNull();
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(hasHintCookie()).toBe(false);
    expect(document.cookie).not.toContain('token');
  });

  it('a token set before the mode was set is not sent in embedded mode', async () => {
    vi.resetModules();
    session = await import('@/lib/auth/embedded-session');
    token = await import('@/lib/auth/token');
    token.setToken('standalone-access-token'); // still standalone here

    session.setSessionMode('embedded');

    expect(token.getBearerToken()).toBeNull();
    expect(token.isAuthenticated()).toBe(false);
  });
});

// frontend/lib/stores/__tests__/auth-store.test.ts

/**
 * Sign Out ends the session on the server too.
 *
 * The session lives in httpOnly cookies that only POST /api/v1/auth/logout clears. Until
 * 2026-12-10 logout() cleared only the hint cookie, the in-memory token and the store, so
 * the browser stayed signed in to the API until the cookies expired.
 *
 * Sign Out no longer waits for that call (see useSignOut), so the next sign-in waits for it
 * instead: its answer clears the session cookies, and must not land after the new session's.
 * onSignedInUserChange tells the app when a different account signs in, to forget the cached
 * data of the previous one.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';

const mocks = vi.hoisted(() => ({
  logout: vi.fn(),
  login: vi.fn(),
  me: vi.fn(),
  removeAllTokens: vi.fn(),
  // Whether the hint cookie of a sign-in is present.
  hasAuth: true,
}));

vi.mock('@/lib/api', () => ({
  authApi: { logout: mocks.logout, login: mocks.login, me: mocks.me },
  ApiError: class ApiError extends Error {},
}));

vi.mock('@/lib/auth/token', () => ({
  isAuthenticated: () => mocks.hasAuth,
  setTokens: vi.fn(),
  removeAllTokens: mocks.removeAllTokens,
}));

import { onSignedInUserChange, useAuthStore } from '@/lib/stores/auth-store';
import type { User } from '@/types';

const MERCHANT: User = {
  id: 'u-1',
  email: 'merchant@example.com',
  full_name: 'Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: null,
};

describe('useAuthStore.logout', () => {
  beforeEach(() => {
    mocks.logout.mockReset();
    mocks.removeAllTokens.mockReset();
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true, isLoading: false });
  });

  it('asks the backend to clear the session cookies, and signs out here', async () => {
    mocks.logout.mockResolvedValue({ message: 'Logged out' });

    await useAuthStore.getState().logout();

    expect(mocks.logout).toHaveBeenCalledTimes(1);
    expect(mocks.removeAllTokens).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState()).toMatchObject({ user: null, isAuthenticated: false });
  });

  it('signs out here at once, before the backend answers', async () => {
    let answer: (value: unknown) => void = () => {};
    mocks.logout.mockReturnValue(new Promise((resolve) => (answer = resolve)));

    const pending = useAuthStore.getState().logout();

    expect(mocks.removeAllTokens).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState()).toMatchObject({ user: null, isAuthenticated: false });
    answer({ message: 'Logged out' });
    await pending;
  });

  it('still signs out here when the backend cannot be reached', async () => {
    mocks.logout.mockRejectedValue(new Error('Unable to connect to server.'));

    await expect(useAuthStore.getState().logout()).resolves.toBeUndefined();

    expect(mocks.removeAllTokens).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState()).toMatchObject({ user: null, isAuthenticated: false });
  });
});

describe('useAuthStore.login after a Sign Out', () => {
  const OTHER: User = { ...MERCHANT, id: 'u-2', email: 'other@example.com', full_name: 'Other' };

  beforeEach(() => {
    mocks.logout.mockReset();
    mocks.login.mockReset().mockResolvedValue({ access_token: 'access', refresh_token: 'refresh' });
    mocks.me.mockReset().mockResolvedValue(OTHER);
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true, isLoading: false });
  });

  it("waits for the Sign Out's server call, so that its answer cannot clear the new session", async () => {
    let answer: (value: unknown) => void = () => {};
    mocks.logout.mockReturnValue(new Promise((resolve) => (answer = resolve)));

    const signingOut = useAuthStore.getState().logout();
    const signingIn = useAuthStore.getState().login('other@example.com', 'pw');
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(mocks.login).not.toHaveBeenCalled();

    answer({ message: 'Logged out' });

    await expect(signingIn).resolves.toEqual({ success: true });
    expect(mocks.login).toHaveBeenCalledWith('other@example.com', 'pw');
    expect(useAuthStore.getState()).toMatchObject({ user: OTHER, isAuthenticated: true });
    await signingOut;
  });

  it('goes ahead when the Sign Out call failed or timed out', async () => {
    mocks.logout.mockRejectedValue(new DOMException('signal timed out', 'TimeoutError'));

    const signingOut = useAuthStore.getState().logout();

    await expect(useAuthStore.getState().login('other@example.com', 'pw')).resolves.toEqual({ success: true });
    expect(mocks.login).toHaveBeenCalledTimes(1);
    await signingOut;
  });

  it('does not wait when no Sign Out is in progress', async () => {
    mocks.logout.mockResolvedValue({ message: 'Logged out' });
    await useAuthStore.getState().logout();

    await expect(useAuthStore.getState().login('other@example.com', 'pw')).resolves.toEqual({ success: true });
    expect(mocks.login).toHaveBeenCalledTimes(1);
  });
});

describe('useAuthStore.signedOut (an explicit Sign Out, for the dashboard gate)', () => {
  // After Sign Out the gate sends the tab to plain /login; a visitor who did not sign out is
  // sent to /login?redirect=<the page> so that signing in brings them back.
  beforeEach(() => {
    mocks.hasAuth = true;
    mocks.logout.mockReset().mockResolvedValue({ message: 'Logged out' });
    mocks.login.mockReset().mockResolvedValue({ access_token: 'access', refresh_token: 'refresh' });
    mocks.me.mockReset().mockResolvedValue(MERCHANT);
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true, isLoading: false, signedOut: false });
  });

  it('is false on a tab where nobody signed out', () => {
    expect(useAuthStore.getState().signedOut).toBe(false);
  });

  it('is set by logout at once, together with the signed-out state', async () => {
    let answer: (value: unknown) => void = () => {};
    mocks.logout.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const seen: Array<[boolean, boolean]> = [];
    const unsubscribe = useAuthStore.subscribe((state) => seen.push([state.isAuthenticated, state.signedOut]));

    const pending = useAuthStore.getState().logout();

    // One update: the gate never sees a signed-out store that is not marked as a Sign Out.
    expect(seen).toEqual([[false, true]]);
    answer({ message: 'Logged out' });
    await pending;
    unsubscribe();
    expect(useAuthStore.getState().signedOut).toBe(true);
  });

  it('is cleared by the next successful sign-in', async () => {
    await useAuthStore.getState().logout();

    await expect(useAuthStore.getState().login('merchant@example.com', 'pw')).resolves.toEqual({ success: true });

    expect(useAuthStore.getState()).toMatchObject({ isAuthenticated: true, signedOut: false });
  });

  it('stays set when a sign-in fails', async () => {
    await useAuthStore.getState().logout();
    mocks.login.mockRejectedValue(new Error('Incorrect email or password. Please try again.'));

    await expect(useAuthStore.getState().login('merchant@example.com', 'wrong')).resolves.toMatchObject({
      success: false,
    });

    expect(useAuthStore.getState().signedOut).toBe(true);
  });

  it('is cleared when checkAuth finds a session (signed in again in another tab)', async () => {
    await useAuthStore.getState().logout();

    await useAuthStore.getState().checkAuth();

    expect(useAuthStore.getState()).toMatchObject({ user: MERCHANT, isAuthenticated: true, signedOut: false });
  });

  it('is not set by checkAuth finding no session: that is not a Sign Out', async () => {
    mocks.hasAuth = false;
    useAuthStore.setState({ user: null, isAuthenticated: false, isLoading: true });

    await useAuthStore.getState().checkAuth();

    expect(useAuthStore.getState()).toMatchObject({ isAuthenticated: false, isLoading: false, signedOut: false });
  });

  it('is not set by checkAuth finding an expired session', async () => {
    mocks.me.mockRejectedValue(new Error('Your session has expired. Please log in again.'));

    await useAuthStore.getState().checkAuth();

    expect(useAuthStore.getState()).toMatchObject({ isAuthenticated: false, signedOut: false });
  });
});

describe('onSignedInUserChange', () => {
  const OTHER: User = { ...MERCHANT, id: 'u-2', email: 'other@example.com', full_name: 'Other' };
  let changed: ReturnType<typeof vi.fn<() => void>>;
  let unsubscribe: () => void;

  beforeEach(() => {
    changed = vi.fn<() => void>();
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true, isLoading: false });
    unsubscribe = onSignedInUserChange(changed);
    return () => unsubscribe();
  });

  it('reports a different user signing in after a Sign Out', () => {
    useAuthStore.setState({ user: null, isAuthenticated: false });
    useAuthStore.setState({ user: OTHER, isAuthenticated: true });

    expect(changed).toHaveBeenCalledTimes(1);
  });

  it('reports a different user signing in without a Sign Out in between', () => {
    useAuthStore.setState({ user: OTHER, isAuthenticated: true });

    expect(changed).toHaveBeenCalledTimes(1);
  });

  it('does not report the same user signing in again, nor other updates', () => {
    useAuthStore.setState({ isLoading: true });
    useAuthStore.setState({ user: { ...MERCHANT, full_name: 'Renamed' } });
    useAuthStore.setState({ user: null, isAuthenticated: false });
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true });

    expect(changed).not.toHaveBeenCalled();
  });

  it('does not report the first sign-in on the tab, then reports the next account', () => {
    unsubscribe();
    useAuthStore.setState({ user: null, isAuthenticated: false });
    unsubscribe = onSignedInUserChange(changed);

    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true });
    expect(changed).not.toHaveBeenCalled();

    useAuthStore.setState({ user: null, isAuthenticated: false });
    useAuthStore.setState({ user: OTHER, isAuthenticated: true });
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it('stops reporting once unsubscribed', () => {
    unsubscribe();

    useAuthStore.setState({ user: OTHER, isAuthenticated: true });

    expect(changed).not.toHaveBeenCalled();
  });
});

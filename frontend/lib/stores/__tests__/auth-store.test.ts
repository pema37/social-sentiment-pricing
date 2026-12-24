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
 *
 * checkAuth() (2026-12-23): only the API's refusal (401, or 403 for a deactivated account) ends the
 * session. It took every failure for one, so a signed-in merchant who opened the dashboard while
 * the server restarted was signed out here (the hint cookie cleared) and sent to /login. Setup
 * changed on purpose: the ApiError stand-in has a status, as the real one does, and the "expired
 * session" case rejects with the 401 the client gives for it (it was an Error without a status).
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
  ApiError: class ApiError extends Error {
    constructor(
      public status: number,
      message: string
    ) {
      super(message);
    }
  },
}));

vi.mock('@/lib/auth/token', () => ({
  isAuthenticated: () => mocks.hasAuth,
  setTokens: vi.fn(),
  removeAllTokens: mocks.removeAllTokens,
}));

import { ApiError } from '@/lib/api';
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
    mocks.me.mockRejectedValue(new ApiError(401, 'Your session has expired. Please log in again.'));

    await useAuthStore.getState().checkAuth();

    expect(useAuthStore.getState()).toMatchObject({ isAuthenticated: false, signedOut: false });
  });
});

describe('useAuthStore.checkAuth: refused, or no answer', () => {
  const OTHER: User = { ...MERCHANT, id: 'u-2', email: 'other@example.com', full_name: 'Other' };

  beforeEach(() => {
    mocks.hasAuth = true;
    mocks.removeAllTokens.mockReset();
    mocks.logout.mockReset().mockResolvedValue({ message: 'Logged out' });
    mocks.login.mockReset().mockResolvedValue({ access_token: 'access', refresh_token: 'refresh' });
    mocks.me.mockReset();
    // The page has just loaded: nothing is known yet.
    useAuthStore.setState({ user: null, isAuthenticated: false, isLoading: true, signedOut: false, sessionCheckFailed: false });
  });

  const NO_ANSWER: Array<[string, Error]> = [
    ['no network', new ApiError(0, 'Unable to connect to server. Please check your internet connection.')],
    ['a 404 (the host answers for a server that is down)', new ApiError(404, 'Resource not found.')],
    ['a 429', new ApiError(429, 'Too many attempts. Please wait a moment and try again.')],
    ['a 500', new ApiError(500, 'Server error. Please try again later.')],
    ['a 502', new ApiError(502, 'Server is starting up. Please try again in a moment.')],
    ['a session that cannot be refreshed now (503)', new ApiError(503, 'Service temporarily unavailable.')],
    ['an error that is not the API\'s', new TypeError('x is not a function')],
  ];

  it.each([
    [401, 'Your session has expired. Please log in again.'],
    [403, 'This account has been deactivated. Please contact support.'],
  ])('a %s ends the session', async (status, message) => {
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true });
    mocks.me.mockRejectedValue(new ApiError(status, message));

    await useAuthStore.getState().checkAuth();

    expect(mocks.removeAllTokens).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState()).toMatchObject({
      user: null,
      isAuthenticated: false,
      isLoading: false,
      sessionCheckFailed: false,
    });
  });

  it.each(NO_ANSWER)('%s keeps the session, and says that it could not be checked', async (_name, error) => {
    mocks.me.mockRejectedValue(error);

    await useAuthStore.getState().checkAuth();

    expect(mocks.removeAllTokens).not.toHaveBeenCalled(); // the hint cookie stays: still signed in
    expect(useAuthStore.getState()).toMatchObject({
      user: null,
      isAuthenticated: false,
      isLoading: false,
      signedOut: false,
      sessionCheckFailed: true,
    });
  });

  it('no answer for a merchant who is using the app changes nothing on screen', async () => {
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true, isLoading: false });
    mocks.me.mockRejectedValue(NO_ANSWER[0][1]);

    await useAuthStore.getState().checkAuth();

    expect(useAuthStore.getState()).toMatchObject({ user: MERCHANT, isAuthenticated: true, sessionCheckFailed: true });
  });

  it('is over with the next check that is answered, either way', async () => {
    mocks.me.mockRejectedValueOnce(NO_ANSWER[0][1]);
    await useAuthStore.getState().checkAuth();
    mocks.me.mockResolvedValueOnce(MERCHANT);
    await useAuthStore.getState().checkAuth();
    expect(useAuthStore.getState()).toMatchObject({ user: MERCHANT, isAuthenticated: true, sessionCheckFailed: false });

    mocks.me.mockRejectedValueOnce(NO_ANSWER[0][1]);
    await useAuthStore.getState().checkAuth();
    mocks.me.mockRejectedValueOnce(new ApiError(401, 'Your session has expired. Please log in again.'));
    await useAuthStore.getState().checkAuth();
    expect(useAuthStore.getState()).toMatchObject({ user: null, isAuthenticated: false, sessionCheckFailed: false });
  });

  it('is over without a session to check, after a Sign Out, and after a sign-in', async () => {
    useAuthStore.setState({ sessionCheckFailed: true });
    mocks.hasAuth = false;
    await useAuthStore.getState().checkAuth();
    expect(useAuthStore.getState().sessionCheckFailed).toBe(false);
    expect(mocks.me).not.toHaveBeenCalled();

    useAuthStore.setState({ sessionCheckFailed: true });
    await useAuthStore.getState().logout();
    expect(useAuthStore.getState()).toMatchObject({ signedOut: true, sessionCheckFailed: false });

    useAuthStore.setState({ sessionCheckFailed: true });
    mocks.me.mockResolvedValue(MERCHANT);
    await useAuthStore.getState().login('merchant@example.com', 'pw');
    expect(useAuthStore.getState()).toMatchObject({ isAuthenticated: true, sessionCheckFailed: false });
  });

  describe('an answer about the session before a Sign Out or a sign-in', () => {
    let answer: { resolve: (user: User) => void; reject: (error: Error) => void };
    let checking: Promise<void>;

    beforeEach(() => {
      useAuthStore.setState({ user: MERCHANT, isAuthenticated: true });
      mocks.me.mockReturnValueOnce(new Promise<User>((resolve, reject) => (answer = { resolve, reject })));
      checking = useAuthStore.getState().checkAuth();
    });

    it('does not sign the merchant in again after the Sign Out', async () => {
      await useAuthStore.getState().logout();

      answer.resolve(MERCHANT);
      await checking;

      expect(useAuthStore.getState()).toMatchObject({
        user: null,
        isAuthenticated: false,
        isLoading: false,
        signedOut: true,
      });
    });

    it.each([
      ['a refusal', new ApiError(401, 'Your session has expired. Please log in again.')],
      ['no answer', new ApiError(0, 'Unable to connect to server.')],
    ])('%s does not touch the next account, signed in meanwhile', async (_name, error) => {
      await useAuthStore.getState().logout();
      mocks.me.mockResolvedValueOnce(OTHER);
      await useAuthStore.getState().login('other@example.com', 'pw');
      mocks.removeAllTokens.mockReset();

      answer.reject(error);
      await checking;

      expect(mocks.removeAllTokens).not.toHaveBeenCalled();
      expect(useAuthStore.getState()).toMatchObject({
        user: OTHER,
        isAuthenticated: true,
        isLoading: false,
        sessionCheckFailed: false,
      });
    });
  });

  // Signing in without a Sign Out first: the hint cookie of an ended session keeps a check
  // running while the login form is used.
  describe('an answer about the old session while another account signs in', () => {
    const REFUSAL = new ApiError(401, 'Your session has expired. Please log in again.');

    function pendingMe(): { resolve: (user: User) => void; reject: (error: Error) => void } {
      let answer!: { resolve: (user: User) => void; reject: (error: Error) => void };
      mocks.me.mockReturnValueOnce(new Promise<User>((resolve, reject) => (answer = { resolve, reject })));
      return answer;
    }

    it('a refusal does not end the session the sign-in has just begun', async () => {
      const oldAnswer = pendingMe();
      const checking = useAuthStore.getState().checkAuth();
      const newAnswer = pendingMe();
      const signingIn = useAuthStore.getState().login('other@example.com', 'pw');
      await vi.waitFor(() => expect(mocks.me).toHaveBeenCalledTimes(2)); // the new tokens are set

      oldAnswer.reject(REFUSAL);
      await checking;
      expect(mocks.removeAllTokens).not.toHaveBeenCalled();

      newAnswer.resolve(OTHER);
      expect(await signingIn).toEqual({ success: true });
      expect(useAuthStore.getState()).toMatchObject({ user: OTHER, isAuthenticated: true, sessionCheckFailed: false });
    });

    it('the old account does not come back after the sign-in', async () => {
      const oldAnswer = pendingMe();
      const checking = useAuthStore.getState().checkAuth();
      mocks.me.mockResolvedValueOnce(OTHER);
      await useAuthStore.getState().login('other@example.com', 'pw');

      oldAnswer.resolve(MERCHANT);
      await checking;

      expect(useAuthStore.getState()).toMatchObject({ user: OTHER, isAuthenticated: true, isLoading: false });
    });
  });

  // The app in the Shopify admin signs in again when the shop is linked to another account
  // meanwhile, and a saved profile is read again: a slow answer to the earlier check, about the
  // previous account or the previous name, must not land on top of the later one.
  describe('two checks at once: the later one counts', () => {
    interface Answer {
      resolve: (user: User) => void;
      reject: (error: Error) => void;
    }

    function check(): { answer: Answer; done: Promise<void> } {
      let answer!: Answer;
      mocks.me.mockReturnValueOnce(new Promise<User>((resolve, reject) => (answer = { resolve, reject })));
      return { answer, done: useAuthStore.getState().checkAuth() };
    }

    it.each<[string, (answer: Answer) => void]>([
      ["the previous account's data", (answer) => answer.resolve(MERCHANT)],
      ['a refusal', (answer) => answer.reject(new ApiError(401, 'Your session has expired. Please log in again.'))],
      ['no answer', (answer) => answer.reject(new ApiError(0, 'Unable to connect to server.'))],
    ])('%s from the earlier check, arriving last, changes nothing', async (_name, arrive) => {
      const earlier = check();
      const later = check();
      later.answer.resolve(OTHER);
      await later.done;

      arrive(earlier.answer);
      await earlier.done;

      expect(mocks.removeAllTokens).not.toHaveBeenCalled();
      expect(useAuthStore.getState()).toMatchObject({
        user: OTHER,
        isAuthenticated: true,
        isLoading: false,
        sessionCheckFailed: false,
      });
    });

    it('the earlier answer, arriving first, does not show: the page waits for the later one', async () => {
      const earlier = check();
      const later = check();
      earlier.answer.resolve(MERCHANT);
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(useAuthStore.getState()).toMatchObject({ user: null, isAuthenticated: false, isLoading: true });

      later.answer.resolve(OTHER);
      await later.done;
      expect(useAuthStore.getState()).toMatchObject({ user: OTHER, isAuthenticated: true, isLoading: false });
    });

    // The sign-in inside the Shopify admin reads the store as soon as its checkAuth() has ended.
    describe('every call ends with the newest check', () => {
      /** Records the name of each call that has ended, and the user the store had then. */
      function ends(calls: Record<string, Promise<void>>): string[] {
        const seen: string[] = [];
        for (const [name, done] of Object.entries(calls)) {
          void done.then(
            () => seen.push(`${name}: ${useAuthStore.getState().user?.id ?? 'nobody'}`),
            () => seen.push(`${name} failed`)
          );
        }
        return seen;
      }
      const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

      it('an overtaken call whose own answer has come waits for the later one', async () => {
        const [earlier, later] = [check(), check()];
        const seen = ends({ earlier: earlier.done, later: later.done });

        earlier.answer.resolve(MERCHANT);
        await tick();
        expect(seen).toEqual([]);

        later.answer.resolve(OTHER);
        await tick();
        expect(seen.sort()).toEqual(['earlier: u-2', 'later: u-2']);
      });

      it('an overtaken call does not wait for its own answer', async () => {
        const [earlier, later] = [check(), check()];
        const seen = ends({ earlier: earlier.done, later: later.done });

        later.answer.resolve(OTHER); // the earlier request never answers
        await tick();

        expect(seen.sort()).toEqual(['earlier: u-2', 'later: u-2']);
      });

      it('of three calls, all end with the third, in whatever order the answers come', async () => {
        const [first, second, third] = [check(), check(), check()];
        const seen = ends({ first: first.done, second: second.done, third: third.done });

        second.answer.resolve(MERCHANT);
        await tick();
        first.answer.reject(new ApiError(401, 'Your session has expired. Please log in again.'));
        await tick();
        expect(seen).toEqual([]);

        third.answer.resolve(OTHER);
        await tick();
        expect(seen.sort()).toEqual(['first: u-2', 'second: u-2', 'third: u-2']);
        expect(mocks.removeAllTokens).not.toHaveBeenCalled();
      });

      it('a check without a session ends the earlier call too, at once', async () => {
        const earlier = check();
        const seen = ends({ earlier: earlier.done });
        mocks.hasAuth = false;

        await useAuthStore.getState().checkAuth();
        await tick();

        expect(seen).toEqual(['earlier: nobody']);
        expect(useAuthStore.getState()).toMatchObject({ isAuthenticated: false, isLoading: false });
      });

      it('a check after all of them ended is a new one: it waits for its own answer', async () => {
        const [earlier, later] = [check(), check()];
        later.answer.resolve(OTHER);
        await later.done;

        const next = check();
        const seen = ends({ next: next.done });
        earlier.answer.resolve(MERCHANT); // late: it must not end the new one either
        await tick();
        expect(seen).toEqual([]);

        next.answer.resolve(MERCHANT);
        await tick();
        expect(seen).toEqual(['next: u-1']);
      });

      it('a Sign Out meanwhile: the calls still end, and nobody is signed in again', async () => {
        const [earlier, later] = [check(), check()];
        const seen = ends({ earlier: earlier.done, later: later.done });
        await useAuthStore.getState().logout();

        earlier.answer.resolve(MERCHANT);
        later.answer.resolve(MERCHANT);
        await tick();

        expect(seen.sort()).toEqual(['earlier: nobody', 'later: nobody']);
        expect(useAuthStore.getState()).toMatchObject({ user: null, isAuthenticated: false, signedOut: true });
      });

      it('an error of the newest check (a subscriber that throws) reaches every call, and the next check runs', async () => {
        const [earlier, later] = [check(), check()];
        const seen = ends({ earlier: earlier.done, later: later.done });
        const unsubscribe = useAuthStore.subscribe(() => {
          throw new Error('a subscriber failed');
        });
        later.answer.resolve(OTHER);
        await tick();
        unsubscribe();
        expect(seen.sort()).toEqual(['earlier failed', 'later failed']);

        const next = check();
        next.answer.resolve(MERCHANT);
        await next.done;
        expect(useAuthStore.getState()).toMatchObject({ user: MERCHANT, isAuthenticated: true });
      });
    });

    it('a check that finds no session makes the earlier answer an old one', async () => {
      const earlier = check();
      mocks.hasAuth = false;
      await useAuthStore.getState().checkAuth();

      earlier.answer.resolve(MERCHANT);
      await earlier.done;

      expect(useAuthStore.getState()).toMatchObject({ user: null, isAuthenticated: false, isLoading: false });
    });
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

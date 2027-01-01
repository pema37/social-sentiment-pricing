'use client';

// frontend/lib/stores/auth-store.ts

/**
 * Auth Store - Global authentication state using Zustand
 * 
 * PATCHED (2025-01-07): Added refresh token support.
 * - Saves refresh_token on login
 * - Clears both tokens on logout
 *
 * FIXED (2026-12-10): logout() cleared only what JavaScript can reach (the hint cookie,
 * the in-memory token, this store). The session itself lives in the httpOnly cookies,
 * which only POST /api/v1/auth/logout clears, and nothing called it: after Sign Out the
 * browser stayed signed in to the API until the cookies expired. logout() now calls it.
 * It signs out here synchronously and returns the server call's promise, which callers
 * must not wait for before leaving (see useSignOut in lib/hooks/use-auth.ts). login() waits
 * for that call (bounded by its timeout): the answer clears the session cookies, and an
 * answer arriving after the next sign-in's would clear that new session's cookies.
 *
 * FIXED (2026-12-11): `signedOut` records an explicit Sign Out, so that the dashboard gate
 * sends the tab to plain /login. The gate sends a visitor who is not signed in to
 * /login?redirect=<this page>, and it took a Sign Out for that case too: the next account
 * signed in on the tab landed on the previous account's last page.
 *
 * FIXED (2026-12-23): checkAuth() took every failure of GET /auth/me for the end of the
 * session: while the server restarted, or without a network, opening the dashboard cleared the
 * hint cookie and sent a signed-in merchant to /login. Only the API's refusal ends the session
 * now (401, or 403 for a deactivated account). Anything else keeps it and sets
 * `sessionCheckFailed`: the dashboard gate then offers to try again. Of two checks at once
 * only the later one counts, whichever answers first.
 * Every checkAuth() call now ends with the newest check: one that a later check overtook
 * ended before that one had answered, so a caller that read the store next (the sign-in
 * inside the Shopify admin) saw the state from before both.
 *
 * FIXED (2026-12-23): login() and logout() tell the API client that the session before is over
 * (leaveSession). It applied the answers to that session's requests to the new one: a late
 * refresh signed the new account out or gave its requests the old account's token, and a
 * request refused late was sent again as the new account.
 *
 * FIXED (2026-12-31): a tab went on showing its account after another tab had signed in as
 * somebody else, whose session its requests then used. It starts again now (startAgainFor).
 */

import { create } from 'zustand';
import { isAuthenticated as hasAuth, setTokens, removeAllTokens } from '@/lib/auth/token';
import { followSessionWith, tellOtherTabs } from '@/lib/auth/other-tabs';
import { authApi, ApiError } from '@/lib/api';
import { leaveSession } from '@/lib/api/client';
import type { User } from '@/types';

// Define the shape of our auth state
interface AuthState {
  user: User | null;
  isLoading: boolean;
  isAuthenticated: boolean;
  /**
   * True from a Sign Out on this tab until the next sign-in (login() or a checkAuth() that
   * finds a session). A session that expired or was never there is not a Sign Out.
   */
  signedOut: boolean;
  /**
   * True when the last checkAuth() got no answer about the session (no network, a 5xx, a 429):
   * the session is kept, and `user` and `isAuthenticated` are what they were before.
   */
  sessionCheckFailed: boolean;

  login: (email: string, password: string) => Promise<{ success: boolean; error?: string }>;
  register: (email: string, password: string, fullName: string) => Promise<{ success: boolean; error?: string }>;
  logout: () => Promise<void>;
  checkAuth: () => Promise<void>;
}

// Helper to extract error message
function getErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    return error.message;
  }
  if (error instanceof Error) {
    return error.message;
  }
  if (typeof error === 'object' && error !== null && 'message' in error) {
    return String((error as { message: unknown }).message);
  }
  return fallback;
}

/** True when the API refused the session: 401 (none, or over) or 403 (a deactivated account). */
function refusesTheSession(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 401 || error.status === 403);
}

// The server call of the last Sign Out while it runs (see logout and login).
let logoutRequest: Promise<void> | null = null;

// Counts this tab's sign-ins and Sign Outs: the answer to a checkAuth() that was sent before
// one of them says nothing about the session after it.
let sessionNumber = 0;

// Counts the checkAuth() calls: a later one makes the answer to an earlier one an old one.
let checkNumber = 0;

/** What every checkAuth() call waits for while a check runs: the end of the newest one. */
interface NewestCheck {
  ended: Promise<void>;
  /** Ends every waiting call as `check` (the newest one, over by now) ended. */
  end: (check: Promise<void>) => void;
}

let newestCheck: NewestCheck | null = null;

function waitForNewestCheck(): NewestCheck {
  let end: NewestCheck['end'] = () => {};
  const ended = new Promise<void>((resolve) => (end = resolve));
  return { ended, end };
}

/** What GET /auth/me answers: the account, or the error. */
async function readAccount(): Promise<{ user: User } | { error: unknown }> {
  try {
    return { user: await authApi.me() };
  } catch (error: unknown) {
    return { error };
  }
}

// Create the store
export const useAuthStore = create<AuthState>((set) => ({
  user: null,
  isLoading: true,
  isAuthenticated: false,
  signedOut: false,
  sessionCheckFailed: false,

  login: async (email, password) => {
    try {
      // A Sign Out still telling the server finishes first, so that its answer (which clears
      // the session cookies) cannot land after this sign-in's. It gives up after a timeout.
      await logoutRequest;

      // Call the login API
      const response = await authApi.login(email, password);
      
      // Backend sets httpOnly cookies. Set hint cookie for middleware.
      leaveSession();
      setTokens(response.access_token, response.refresh_token);
      sessionNumber += 1; // from here on, an answer about the session before is an old one
      
      // Fetch the user's profile data
      const user = await authApi.me();
      
      // Update state with user data
      set({ user, isAuthenticated: true, signedOut: false, sessionCheckFailed: false });
      tellOtherTabs(user.id);
      
      return { success: true };
    } catch (error: unknown) {
      const message = getErrorMessage(error, 'Login failed. Please try again.');
      return { success: false, error: message };
    }
  },
  
  register: async (email, password, fullName) => {
    try {
      await authApi.register(email, password, fullName);
      return { success: true };
    } catch (error: unknown) {
      const message = getErrorMessage(error, 'Registration failed. Please try again.');
      return { success: false, error: message };
    }
  },
  
  logout: async () => {
    // What JavaScript holds goes at once: the hint cookie, the in-memory token, the user.
    // In the same update, so that the dashboard gate never sees this as an ended session.
    sessionNumber += 1;
    leaveSession();
    removeAllTokens();
    set({ user: null, isAuthenticated: false, signedOut: true, sessionCheckFailed: false });
    tellOtherTabs(null);
    // The httpOnly session cookies only the backend can clear. The request is bounded
    // (authApi.logout times out), and nothing should wait for it.
    const request = (async () => {
      try {
        await authApi.logout();
      } catch {
        // Signed out here either way; the session cookies then last until they expire.
      }
    })();
    logoutRequest = request;
    await request;
    if (logoutRequest === request) logoutRequest = null;
  },

  checkAuth: () => {
    checkNumber += 1;
    const [thisCheck, thisSession] = [checkNumber, sessionNumber];

    const check = async (): Promise<void> => {
      if (!hasAuth()) {
        set({ isLoading: false, isAuthenticated: false, sessionCheckFailed: false });
        return;
      }

      // Token exists - verify it's still valid
      // Note: If token is expired, the API client will auto-refresh it
      const answer = await readAccount();
      if (thisCheck !== checkNumber) return; // checked again meanwhile: that check says how it is
      if (thisSession !== sessionNumber) {
        set({ isLoading: false }); // signed in or out meanwhile: an answer about the old session
        return;
      }
      if ('user' in answer) {
        const { user } = answer;
        set({ user, isAuthenticated: true, isLoading: false, signedOut: false, sessionCheckFailed: false });
        tellOtherTabs(user.id);
        return;
      }
      if (refusesTheSession(answer.error)) {
        // Token is invalid and refresh failed - clear everything
        removeAllTokens();
        set({ user: null, isAuthenticated: false, isLoading: false, sessionCheckFailed: false });
        return;
      }
      // No answer about the session (the server restarting, no network): keep it.
      set({ isLoading: false, sessionCheckFailed: true });
    };

    // Every call made while a check runs waits on one promise, which only the newest check
    // ends: an earlier one waits for nothing of its own, so none can wait for another in turn.
    const waiting = (newestCheck ??= waitForNewestCheck());
    const running = check();
    const ended = () => {
      if (thisCheck !== checkNumber) return; // a later check ends it
      newestCheck = null;
      waiting.end(running);
    };
    running.then(ended, ended);
    return waiting.ended;
  },
}));

/**
 * The browser's session is `userId`'s now (null: nobody's). When this tab shows another account it
 * leaves that one's page at once and loads the app again, as whoever has the session, or at the
 * login page. True when it does.
 */
function startAgainFor(userId: string | null): boolean {
  const { user } = useAuthStore.getState();
  if (!user || user.id === userId) return false;
  checkNumber += 1; // a check still running would bring the account back
  useAuthStore.setState({ user: null, isAuthenticated: false, isLoading: true });
  window.location.href = '/dashboard';
  return true;
}

followSessionWith(startAgainFor);

/**
 * Call `listener` each time a user signs in who is not the user signed in last on this tab
 * (signing out in between does not count as a change). Returns the unsubscribe function.
 *
 * It runs inside the store update that sets the new user, before anything renders for that
 * user. Used to forget the previous account's cached data (useClearQueryCacheOnUserChange).
 */
export function onSignedInUserChange(listener: () => void): () => void {
  let lastUserId: string | null = useAuthStore.getState().user?.id ?? null;
  return useAuthStore.subscribe((state) => {
    const userId = state.user?.id ?? null;
    if (userId === null || userId === lastUserId) return;
    const changed = lastUserId !== null;
    lastUserId = userId;
    if (changed) listener();
  });
}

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
 */

import { create } from 'zustand';
import { isAuthenticated as hasAuth, setTokens, removeAllTokens } from '@/lib/auth/token';
import { authApi, ApiError } from '@/lib/api';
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

// The server call of the last Sign Out while it runs (see logout and login).
let logoutRequest: Promise<void> | null = null;

// Create the store
export const useAuthStore = create<AuthState>((set) => ({
  user: null,
  isLoading: true,
  isAuthenticated: false,
  signedOut: false,

  login: async (email, password) => {
    try {
      // A Sign Out still telling the server finishes first, so that its answer (which clears
      // the session cookies) cannot land after this sign-in's. It gives up after a timeout.
      await logoutRequest;

      // Call the login API
      const response = await authApi.login(email, password);
      
      // Backend sets httpOnly cookies. Set hint cookie for middleware.
      setTokens(response.access_token, response.refresh_token);
      
      // Fetch the user's profile data
      const user = await authApi.me();
      
      // Update state with user data
      set({ user, isAuthenticated: true, signedOut: false });
      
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
    removeAllTokens();
    set({ user: null, isAuthenticated: false, signedOut: true });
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

  checkAuth: async () => {
    if (!hasAuth()) {
      set({ isLoading: false, isAuthenticated: false });
      return;
    }
    
    try {
      // Token exists - verify it's still valid
      // Note: If token is expired, the API client will auto-refresh it
      const user = await authApi.me();
      set({ user, isAuthenticated: true, isLoading: false, signedOut: false });
    } catch {
      // Token is invalid and refresh failed - clear everything
      removeAllTokens();
      set({ user: null, isAuthenticated: false, isLoading: false });
    }
  },
}));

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

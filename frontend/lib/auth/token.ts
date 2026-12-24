// frontend/lib/auth/token.ts

/**
 * Token Management Utilities
 *
 * FIXED (2026-03-21): BUG-001 — Removed localStorage JWT storage.
 * JWTs are now stored in httpOnly cookies set by the backend.
 * JavaScript cannot read the actual tokens (that's the point — XSS-safe).
 *
 * This module manages:
 *  - The `ssp_auth` hint cookie (non-httpOnly) so Next.js middleware can
 *    detect auth state server-side and prevent flash of unauthorized content.
 *  - The in-memory access token the API client sends as a Bearer header, and,
 *    in embedded mode, which bearer that is (see CHANGED below).
 *
 * Regular browser auth: httpOnly cookies (credentials: 'include').
 * Shopify embedded auth: the app JWT of the embedded session in memory
 * (Authorization header), never a raw App Bridge ID token.
 *
 * CHANGED (2026-12-21, R10-C, BUG-902's frontend half): two variables, chosen by the session
 * mode of the document (lib/auth/embedded-session.ts), not one shared slot.
 *  - Standalone mode (a top-level document, and any document before its mode is set): exactly
 *    what this module did. `_bearerToken` is the access token of the last sign-in or refresh,
 *    and the `ssp_auth` hint cookie tells the middleware that a session exists.
 *  - Embedded mode (framed in the Shopify admin, where no cookie is sent): the bearer is the app
 *    JWT of the embedded session, held by embedded-session.ts. `_bearerToken` and the hint cookie
 *    are neither read nor written: they belong to the browser's standalone session, which a
 *    framed page must not use, change or end. So the raw Shopify ID token, or a token of
 *    another account, can never be sent as this document's bearer.
 */

import {
  clearEmbeddedBearer,
  getEmbeddedBearer,
  hasEmbeddedRenewer,
  isEmbeddedSession,
} from '@/lib/auth/embedded-session';

// ─────────────────────────────────────────────────────────────────────────────
// In-memory token of the standalone session
// ─────────────────────────────────────────────────────────────────────────────

let _bearerToken: string | null = null;

/**
 * The bearer token to send as the Authorization header: in embedded mode the app JWT of the
 * embedded session; in standalone mode the in-memory access token, or null when only the
 * httpOnly cookies carry the session.
 */
export function getBearerToken(): string | null {
  return isEmbeddedSession() ? getEmbeddedBearer() : _bearerToken;
}

// ─────────────────────────────────────────────────────────────────────────────
// Hint cookie helpers
// ─────────────────────────────────────────────────────────────────────────────

function hasHintCookie(): boolean {
  if (typeof document === 'undefined') return false;
  return document.cookie.split(';').some(c => c.trim().startsWith('ssp_auth=1'));
}

function setHintCookie(): void {
  if (typeof document === 'undefined') return;
  document.cookie = 'ssp_auth=1; path=/; max-age=604800; SameSite=Lax; Secure';
}

function clearHintCookie(): void {
  if (typeof document === 'undefined') return;
  document.cookie = 'ssp_auth=; path=/; max-age=0; SameSite=Lax; Secure';
}

// ─────────────────────────────────────────────────────────────────────────────
// Public API — signatures preserved for callers
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Check whether the user has an active auth session.
 * Returns the in-memory bearer token or a truthy hint string when httpOnly
 * cookies are in use. Returns null if not authenticated. In embedded mode:
 * the embedded bearer, or null.
 */
export function getToken(): string | null {
  if (typeof window === 'undefined') return null;
  if (isEmbeddedSession()) return getEmbeddedBearer();
  return _bearerToken ?? (hasHintCookie() ? 'httponly' : null);
}

/**
 * Store a token. For regular login the actual JWT lives in an httpOnly cookie
 * set by the backend — this sets the hint cookie and keeps the access token in
 * memory, which the API client sends as a Bearer header.
 *
 * In embedded mode this writes nothing: the embedded bearer is written only by
 * a renewal of the embedded session (embedded-session.ts), and the hint cookie
 * belongs to the browser's standalone session.
 */
export function setToken(token: string): void {
  if (typeof window === 'undefined') return;
  if (isEmbeddedSession()) return;
  _bearerToken = token === 'httponly' ? null : token;
  setHintCookie();
}

/**
 * Clear the auth hint cookie and in-memory token. In embedded mode: only the
 * embedded bearer (see removeAllTokens).
 */
export function removeToken(): void {
  if (typeof window === 'undefined') return;
  if (isEmbeddedSession()) {
    clearEmbeddedBearer();
    return;
  }
  _bearerToken = null;
  clearHintCookie();
}

/**
 * Refresh tokens are now stored in httpOnly cookies by the backend.
 * These functions are kept for API compatibility but are no-ops.
 * In embedded mode there is no refresh token: null.
 */
export function getRefreshToken(): string | null {
  if (isEmbeddedSession()) return null;
  return hasHintCookie() ? 'httponly' : null;
}

export function setRefreshToken(_token: string): void {
  // No-op: backend sets the httpOnly cookie directly
}

export function removeRefreshToken(): void {
  // No-op: cleared by backend /auth/logout or cookie expiry
}

// ─────────────────────────────────────────────────────────────────────────────
// Combined Operations
// ─────────────────────────────────────────────────────────────────────────────

/** Store tokens after login. Sets hint cookie and optional in-memory bearer. */
export function setTokens(accessToken: string, _refreshToken?: string): void {
  setToken(accessToken);
}

/**
 * Clear all auth state.
 *
 * In embedded mode only the embedded bearer is cleared, and the `ssp_auth` hint
 * cookie is left alone: it belongs to the browser's standalone session, and a
 * framed page must not end it. This covers the auth store's checkAuth (when
 * /auth/me fails) and logout; the API client's handleAuthError ends the
 * embedded session itself (endEmbeddedSession), which clears the same bearer.
 */
export function removeAllTokens(): void {
  if (isEmbeddedSession()) {
    clearEmbeddedBearer();
    return;
  }
  _bearerToken = null;
  clearHintCookie();
}

/**
 * Check if user is authenticated: in standalone mode, an in-memory token or the
 * hint cookie; in embedded mode, the embedded bearer (the API client renews it
 * before a request when it is nearly expired). The hint cookie says nothing
 * about a framed page, which sends no cookie.
 */
export function isAuthenticated(): boolean {
  if (isEmbeddedSession()) return getEmbeddedBearer() !== null;
  return _bearerToken !== null || hasHintCookie();
}

/**
 * Check if we can attempt a refresh: the hint cookie in standalone mode; in
 * embedded mode, a registered renewer of the embedded session.
 */
export function canRefresh(): boolean {
  if (isEmbeddedSession()) return hasEmbeddedRenewer();
  return hasHintCookie();
}

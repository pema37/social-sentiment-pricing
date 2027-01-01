// frontend/lib/api/client.ts

/**
 * API Client - handles fetch, auth, and errors
 * 
 * PATCHED (2025-01-07): Added automatic token refresh on 401 errors.
 * PATCHED (2025-01-15): Integrated centralized error parsing from errors.ts
 *
 * CHANGED (2026-12-21, R10-C):
 *  - A refresh signs the user out only when POST /auth/refresh refuses the session (401 or 403).
 *    A 5xx, a 429 or a network error keeps the session; the request that needed the refresh
 *    fails with the retryable error a 503 gives (sessionUnavailableError).
 *  - Embedded mode (lib/auth/embedded-session.ts: the document is framed in the Shopify admin):
 *    no cookie is sent (credentials 'omit'); the bearer is the app JWT of the embedded session,
 *    renewed before a request when it is missing or nearly expired; a refresh is the embedded
 *    renewer, never /auth/refresh; and the end of the session is reported to the embedded gate
 *    instead of navigating to /login. Standalone mode is unchanged apart from the refresh rule.
 *  - The per-request `bearer` option (RequestOptions.bearer).
 */

import {
  getBearerToken,
  setToken,
  setRefreshToken,
  removeAllTokens
} from '@/lib/auth/token';
import {
  embeddedBearerNeedsRenewal,
  endEmbeddedSession,
  hasUnexpiredEmbeddedBearer,
  isEmbeddedSession,
  renewEmbeddedSession,
  type EmbeddedSessionLostReason,
} from '@/lib/auth/embedded-session';
import { isForAnotherAccount } from '@/lib/auth/other-tabs';
import { ErrorCodes, structuredErrorOf, type ErrorCode } from '@/lib/api/errors';
import { loginPathFor } from '@/lib/domain/redirects';

const getApiBaseUrl = () => {
  const envUrl = process.env.NEXT_PUBLIC_API_URL;
  if (envUrl) {
    if (envUrl.includes('railway.app')) {
      return envUrl.replace('http://', 'https://');
    }
    return envUrl;
  }
  return 'http://localhost:8000';
};

// Custom error class for API errors - enhanced with error codes
export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public code: ErrorCode = ErrorCodes.UNKNOWN_ERROR,
    public details?: unknown,
    public fieldErrors?: Record<string, string[]>
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

// Request options
interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  headers?: Record<string, string>;
  params?: Record<string, string | number | boolean | undefined>;
  /**
   * Aborts the request, e.g. AbortSignal.timeout(ms) to give up on a slow answer. It also stops
   * the wait for a session refresh after a 401 (the refresh goes on for the other requests).
   */
  signal?: AbortSignal;
  /**
   * A bearer token for this one request, sent as its Authorization header in place of the
   * session's, and never stored. Its 401 is thrown as it is: no session refresh and no sign-out
   * (handleAuthError), because the token is not the session's. Nor is the embedded session
   * renewed before it. For the raw Shopify ID token (the exchange, the install start) and for
   * the linking token of a sign-in inside the admin (the claim): in embedded mode the refresh
   * IS the exchange, so the exchange's own 401 must not wait for a refresh.
   */
  bearer?: string;
  _isRetry?: boolean;
}

/** The options of a request of this module: apiClient's, and the ones only this module sets. */
interface InternalRequestOptions extends RequestOptions {
  /**
   * How a 2xx answer is read: as JSON, or as a Blob for an answer that is not JSON, such as a
   * PDF. Not one of apiClient's options (it would let any caller claim apiClient<T> for a
   * Blob): postBlob is the public way to read a Blob.
   */
  _responseType: 'json' | 'blob';
}

// Build query string from params
function buildQueryString(params?: Record<string, string | number | boolean | undefined>): string {
  if (!params) return '';
  const query = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined) {
      query.set(key, String(value));
    }
  });
  const queryString = query.toString();
  return queryString ? `?${queryString}` : '';
}

/**
 * What a session refresh ended with:
 * - 'refreshed': a new token is held; the request is sent once more.
 * - 'refused': the session is over (/auth/refresh answered 401 or 403; in embedded mode the
 *   exchange refused the shop's session): handleAuthError.
 * - 'unavailable': it could not be done now (a 5xx, a 429, the network, an answer that cannot
 *   be read; in embedded mode as the renewer reports it): the session is kept, nothing is
 *   cleared, nothing navigates, and the request fails with sessionUnavailableError.
 */
type RefreshOutcome = 'refreshed' | 'refused' | 'unavailable';

// The session refresh running now, shared by every request that gets a 401 meanwhile
let refreshPromise: Promise<RefreshOutcome> | null = null;

// Aborts the POST /auth/refresh running now (standalone mode only)
let refreshRequest: AbortController | null = null;

// Counts the standalone app's Sign Outs and sign-ins (leaveSession). Each request notes it when
// it is sent: once it has changed, a 401 is about a session that is over.
let sessionNumber = 0;

/**
 * Attempt to refresh the access token using the httpOnly refresh cookie.
 * The cookie is sent automatically via credentials: 'include'.
 *
 * FIXED (2026-12-21, R10-C): any failed refresh signed the user out, also a 503, which
 * /auth/refresh answers with the session cookies kept when the sign-out list (Redis) cannot be
 * asked (BUG-592), a 429, and a network error. Only a 401 or a 403 ends the session now.
 *
 * In embedded mode the refresh is the embedded session's renewer (a new Shopify ID token and
 * POST /api/v1/auth/shopify/session), never /auth/refresh: a framed page has no refresh cookie,
 * and a standalone session's token must never land in the embedded slot.
 *
 * FIXED (2026-12-23): an answer that came after a Sign Out and another sign-in was applied to
 * the new session: a refusal signed the new account out, and a success gave its requests the
 * earlier account's token. See leaveSession.
 */
async function refreshAccessToken(): Promise<RefreshOutcome> {
  if (isEmbeddedSession()) {
    const outcome = await renewEmbeddedSession();
    return outcome === 'renewed' ? 'refreshed' : outcome;
  }

  const request = new AbortController();
  refreshRequest = request;
  try {
    const response = await fetch(`${getApiBaseUrl()}/api/v1/auth/refresh`, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
      },
      signal: request.signal,
    });
    const data = response.ok ? await response.json() : null;

    // Signed out, or in again, since: whatever it says is about the session before.
    if (request.signal.aborted) return 'unavailable';

    if (!response.ok) {
      return response.status === 401 || response.status === 403 ? 'refused' : 'unavailable';
    }

    // Another tab has signed in as somebody else since: nothing is sent as that account here.
    if (data.access_token && isForAnotherAccount(data.access_token)) return 'unavailable';

    // Backend sets new httpOnly cookies automatically.
    // Update the hint cookie so middleware stays in sync.
    if (data.access_token) {
      setToken(data.access_token);
    }
    if (data.refresh_token) {
      setRefreshToken(data.refresh_token);
    }

    return 'refreshed';
  } catch {
    // No answer, or one that cannot be read: nothing says that the session ended.
    return 'unavailable';
  }
}

/**
 * Handle token refresh with deduplication: one refresh at a time, shared by every request that
 * needs it, and a new one only after it has answered.
 *
 * With `signal`, the caller stops waiting when the signal aborts, and this rejects with its
 * abort reason; the refresh itself goes on for the other requests that wait for it. Without a
 * signal, the wait is what it always was. Every request that waits gets the same outcome.
 */
function handleTokenRefresh(signal?: AbortSignal): Promise<RefreshOutcome> {
  if (!refreshPromise) {
    const running: Promise<RefreshOutcome> = refreshAccessToken().finally(() => {
      // An abandoned one may end after the next session has started its own.
      if (refreshPromise === running) refreshPromise = null;
    });
    refreshPromise = running;
  }
  return signal ? untilAborted(refreshPromise, signal) : refreshPromise;
}

/**
 * The session held so far is over: the auth store calls this at every Sign Out and sign-in of
 * the standalone app. Nothing that was sent in it touches the next one:
 * - the refresh running now is aborted, so that an answer still on its way sets no cookies over
 *   the new ones, and what it answers is not used;
 * - a request that waits for it, or whose 401 comes from now on, fails with
 *   sessionUnavailableError: it is not sent again as somebody else, and does not sign them out.
 * The next request that needs a refresh starts one of its own.
 */
export function leaveSession(): void {
  sessionNumber += 1;
  refreshRequest?.abort();
  refreshRequest = null;
  refreshPromise = null;
}

/** `promise`, or a rejection with the abort reason of `signal` as soon as it aborts. */
function untilAborted<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise<T>((resolve, reject) => {
    const stop = () => reject(signal.reason);
    signal.addEventListener('abort', stop, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', stop));
  });
}

/**
 * Handle final auth failure.
 *
 * In embedded mode the embedded bearer is cleared and the embedded session is told that it was
 * lost (`embeddedReason`); nothing navigates: the embedded gate shows why. A /login page inside
 * the Shopify admin would be a dead end (no cookie is sent there), and the standalone session
 * of the browser is not this document's to end.
 */
function handleAuthError(embeddedReason: EmbeddedSessionLostReason) {
  if (typeof window === 'undefined') return;
  
  if (isEmbeddedSession()) {
    endEmbeddedSession(embeddedReason);
    return;
  }

  removeAllTokens();
  
  const currentPath = window.location.pathname;
  if (currentPath !== '/login' && currentPath !== '/register') {
    // Keep the query string too: /integrations/claim needs its integration_id.
    window.location.href = loginPathFor(currentPath + window.location.search, { expired: 'true' });
  }
}

// Get error code from status
function getErrorCode(status: number): ErrorCode {
  switch (status) {
    case 400:
      return ErrorCodes.VALIDATION_ERROR;
    case 401:
      return ErrorCodes.AUTHENTICATION_ERROR;
    case 403:
      return ErrorCodes.AUTHORIZATION_ERROR;
    case 404:
      return ErrorCodes.NOT_FOUND;
    case 422:
      return ErrorCodes.VALIDATION_ERROR;
    case 429:
      return ErrorCodes.RATE_LIMIT;
    case 500:
    case 502:
    case 503:
    case 504:
      return ErrorCodes.SERVER_ERROR;
    default:
      return ErrorCodes.UNKNOWN_ERROR;
  }
}

// Parse validation errors into field-specific errors
function parseFieldErrors(errorData: unknown): Record<string, string[]> | undefined {
  if (!errorData || typeof errorData !== 'object') return undefined;
  
  const err = errorData as Record<string, unknown>;
  
  if (Array.isArray(err.detail)) {
    const fieldErrors: Record<string, string[]> = {};
    
    for (const item of err.detail) {
      if (item && typeof item === 'object' && 'loc' in item && 'msg' in item) {
        const loc = item.loc as (string | number)[];
        const field = loc[loc.length - 1]?.toString() || 'unknown';
        if (!fieldErrors[field]) {
          fieldErrors[field] = [];
        }
        fieldErrors[field].push(item.msg as string);
      }
    }
    
    return Object.keys(fieldErrors).length > 0 ? fieldErrors : undefined;
  }
  
  return undefined;
}

const SESSION_EXPIRED_MESSAGE = 'Your session has expired. Please log in again.';

/** The sign-in and sign-up endpoints: they answer without a session. */
function isSignInEndpoint(endpoint: string): boolean {
  return endpoint.includes('/auth/login') || isRegisterEndpoint(endpoint);
}

/** The sign-up endpoint: the only one whose conflict is an email that is already registered. */
function isRegisterEndpoint(endpoint: string): boolean {
  return endpoint.includes('/auth/register');
}

/**
 * The message to show for an error text the backend sent (an HTTPException's detail), answered
 * with `status` by `endpoint`.
 *
 * FIXED (2026-12-11): a text was taken for a session expiry whenever it held "expired" or
 * "invalid" and "token", whatever the answer: a 400 "Invalid or expired reset token", or a
 * store's "Invalid access token" relayed in a 502, read "Your session has expired". Only a 401
 * says that the session ended. Likewise "already exists" reads as a registered email only for
 * the sign-up endpoint.
 */
function messageForErrorText(text: string, status: number, endpoint: string): string {
  const lower = text.toLowerCase();

  if (isRegisterEndpoint(endpoint) && lower.includes('already exists')) {
    return 'This email is already registered. Please sign in instead.';
  }
  if (lower.includes('incorrect email or password')) {
    return 'Incorrect email or password. Please try again.';
  }
  if (lower.includes('deactivated')) {
    return 'This account has been deactivated. Please contact support.';
  }
  if (status === 401) {
    if (lower.includes('invalid') && lower.includes('token')) {
      return SESSION_EXPIRED_MESSAGE;
    }
    if (lower.includes('expired')) {
      return SESSION_EXPIRED_MESSAGE;
    }
    if (lower.includes('could not validate credentials')) {
      return SESSION_EXPIRED_MESSAGE;
    }
  }
  // The backend's answer to an exception no handler expected (unhandled_exception_handler).
  if (lower.trim() === 'internal server error') {
    return 'Server error. Please try again later.';
  }

  return text;
}

/**
 * Extract the error message from an API error body, answered with `status` by `endpoint`.
 *
 * Two shapes carry the backend's text: FastAPI's default {"detail": ...}, and
 * {"error": ..., "correlation_id": ...} from the handlers the deployed backend registers
 * (backend/core/exception_handlers.py, in main.py). Its HTTPException handler sent only
 * `error` until 2026-12-11 and sends both keys since; its handlers for other exceptions
 * send only `error`.
 * FIXED (2026-12-11): only `detail` was read, so on staging and production every such message
 * fell back to the status text (a mistyped password read "Your session has expired"). `detail`
 * wins when a body has both.
 * FIXED (2026-12-11): a detail (or error) that is a {message, error_code} object, as the pricing
 * approval routes send, fell back to the status text too: a second click on Apply (409
 * APPLY_IN_PROGRESS) read "This email is already registered.", and the store that refused its
 * credentials (502) "Server is starting up". Its message is shown as it is (structuredErrorOf:
 * the reconnect message for a credential that can't be used), not through messageForErrorText, whose
 * rules are for the auth texts. The status texts stay for an answer without a usable body;
 * the 409 one names the email for the sign-up endpoint only.
 */
function parseErrorMessage(status: number, errorData: unknown, endpoint = ''): string {
  if (errorData && typeof errorData === 'object') {
    const err = errorData as Record<string, unknown>;

    // FastAPI validation errors
    if (Array.isArray(err.detail)) {
      const messages = err.detail
        .map((item: { msg?: string }) => item.msg || 'Validation error')
        .join(', ');
      return messages || 'Please check your input';
    }

    // `detail`, then the deployed backend's `error`: a structured error, or a text
    for (const value of [err.detail, err.error]) {
      const structured = structuredErrorOf(value);
      if (structured) {
        return structured.message;
      }
      if (typeof value === 'string' && value.trim()) {
        return messageForErrorText(value, status, endpoint);
      }
    }

    if (typeof err.message === 'string') {
      return err.message;
    }
  }
  
  switch (status) {
    case 400:
      return 'Invalid request. Please check your input.';
    case 401:
      return SESSION_EXPIRED_MESSAGE;
    case 403:
      return 'Access denied.';
    case 404:
      return 'Resource not found.';
    case 409:
      return isRegisterEndpoint(endpoint)
        ? 'This email is already registered.'
        : 'This request conflicts with the latest data. Refresh the page and try again.';
    case 422:
      return 'Please check your input and try again.';
    case 429:
      return 'Too many attempts. Please wait a moment and try again.';
    case 500:
      return 'Server error. Please try again later.';
    case 502:
      return 'Server is starting up. Please try again in a moment.';
    case 503:
      return 'Service temporarily unavailable. Please try again later.';
    case 504:
      return 'Server timeout. Please try again.';
    default:
      return status > 0 
        ? `Request failed (error ${status}). Please try again.`
        : 'Unable to connect to server. Please check your connection.';
  }
}

/**
 * The credentials of every request: 'omit' in embedded mode, where the frame neither sends nor
 * stores a cookie of the app (so a standalone session's cookie can never decide who a framed
 * page is), 'include' otherwise (the httpOnly session cookies).
 */
function sessionCredentials(): RequestCredentials {
  return isEmbeddedSession() ? 'omit' : 'include';
}

/**
 * The error of a request whose session could not be refreshed now (a 5xx, a 429, the network):
 * the one a 503 without a body gives elsewhere in this client (status 503, SERVER_ERROR,
 * "Service temporarily unavailable. Please try again later."). isRetryableError accepts it,
 * React Query retries a query that failed with it, and the app-wide handler does not take it
 * for a failed sign-in. The session is kept.
 */
function sessionUnavailableError(endpoint: string): ApiError {
  return new ApiError(503, parseErrorMessage(503, {}, endpoint), getErrorCode(503), {});
}

/**
 * Embedded mode, before a request is sent: when the embedded bearer is missing or has 30
 * seconds or less left, wait for a renewal, through the one flight every request shares
 * (handleTokenRefresh). Then:
 * - renewed: the request goes with the new bearer;
 * - unavailable: the request goes with the bearer held while its deadline has not come, and is
 *   not sent otherwise (sessionUnavailableError);
 * - refused: the session ends (handleAuthError) and the request is not sent (a 401 ApiError).
 * Rejects with the abort reason when `signal` aborts first, or while it waits.
 */
async function renewBeforeSending(endpoint: string, signal?: AbortSignal): Promise<void> {
  if (!embeddedBearerNeedsRenewal()) return;
  if (signal?.aborted) throw signal.reason;

  const outcome = await handleTokenRefresh(signal);
  if (outcome === 'refreshed') return;
  if (outcome === 'unavailable') {
    if (hasUnexpiredEmbeddedBearer()) return;
    throw sessionUnavailableError(endpoint);
  }
  handleAuthError('renewal_refused');
  throw new ApiError(401, SESSION_EXPIRED_MESSAGE, ErrorCodes.AUTHENTICATION_ERROR, {});
}

/** What apiClient rejects with for anything that is not already an ApiError (no answer, an abort). */
function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError(
    0,
    error instanceof Error && error.message.includes('fetch')
      ? 'Unable to connect to server. Please check your internet connection.'
      : 'Network error. Please try again.',
    ErrorCodes.NETWORK_ERROR
  );
}

// Main API client: the answer read as JSON (undefined for a 204)
export function apiClient<T>(
  endpoint: string,
  options: RequestOptions = {}
): Promise<T> {
  // Whatever else the options hold, apiClient reads JSON: postBlob reads a Blob.
  return sendRequest<T>(endpoint, { ...options, _responseType: 'json' });
}

/** apiClient's request, and postBlob's: the answer read as `_responseType` says. */
async function sendRequest<T>(
  endpoint: string,
  options: InternalRequestOptions
): Promise<T> {
  const { method = 'GET', body, headers = {}, params, signal, bearer: ownBearer, _isRetry = false } = options;

  const queryString = buildQueryString(params);
  const url = `${getApiBaseUrl()}${endpoint}${queryString}`;

  // Embedded mode: a missing or nearly expired app JWT is renewed before the request is sent,
  // except for a request that brings its own bearer, and for the sign-in endpoints, which
  // answer without a session (the account-linking card signs in while the shop has no session
  // yet: a renewal would be refused, and the sign-in never sent). Nothing happens here in
  // standalone mode.
  if (ownBearer === undefined && isEmbeddedSession() && !isSignInEndpoint(endpoint)) {
    try {
      await renewBeforeSending(endpoint, signal);
    } catch (error) {
      throw asApiError(error);
    }
  }

  // The request's own bearer, or the session's: the app JWT in embedded mode; in standalone
  // mode the in-memory access token, next to the httpOnly cookies (credentials: 'include').
  const bearer = ownBearer ?? getBearerToken();
  const sentIn = sessionNumber;

  const config: RequestInit = {
    method,
    cache: 'no-store',
    credentials: sessionCredentials(),
    headers: {
      'Content-Type': 'application/json',
      ...(bearer && { Authorization: `Bearer ${bearer}` }),
      ...headers,
    },
    signal,
  };
  
  if (body) {
    config.body = JSON.stringify(body);
  }
  
  try {
    const response = await fetch(url, config);
    
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      
      // Handle 401 Unauthorized. A request that brought its own bearer gets its 401 as it is
      // (the throw below): that token is not the session's.
      if (response.status === 401 && ownBearer === undefined) {
        // Signed out, or in again, since it was sent (leaveSession).
        if (sentIn !== sessionNumber) throw sessionUnavailableError(endpoint);

        const isAuthEndpoint = endpoint.includes('/auth/login') || 
                               endpoint.includes('/auth/register') ||
                               endpoint.includes('/auth/refresh');
        
        if (_isRetry || isAuthEndpoint) {
          // In embedded mode a sign-in endpoint answers the sign-in of the account-linking card:
          // its 401 (a wrong password) is that answer, not the end of the embedded session.
          if (_isRetry || !isEmbeddedSession()) {
            handleAuthError('request_refused');
          }
          throw new ApiError(
            response.status,
            parseErrorMessage(response.status, errorData, endpoint),
            ErrorCodes.AUTHENTICATION_ERROR,
            errorData
          );
        }
        
        // Rejects with the abort reason when `signal` aborts meanwhile (the catch below).
        const outcome = await handleTokenRefresh(signal);
        
        if (outcome === 'refreshed') {
          return sendRequest<T>(endpoint, { ...options, _isRetry: true });
        } else if (outcome === 'unavailable') {
          // The session is kept: this request fails, and may be tried again.
          throw sessionUnavailableError(endpoint);
        } else {
          handleAuthError('renewal_refused');
        }
      }
      
      throw new ApiError(
        response.status,
        parseErrorMessage(response.status, errorData, endpoint),
        getErrorCode(response.status),
        errorData,
        parseFieldErrors(errorData)
      );
    }
    
    // postBlob(): the body as it came, an empty Blob for a 204. T is Blob there.
    if (options._responseType === 'blob') {
      return (await response.blob()) as T;
    }

    if (response.status === 204) {
      return undefined as T;
    }
    
    return await response.json();
  } catch (error) {
    throw asApiError(error);
  }
}

/** Options for openStream(). */
export interface StreamRequestOptions {
  params?: Record<string, string | number | boolean | undefined>;
  /** Stops the request, and the reading of its body. */
  signal?: AbortSignal;
  /** 'GET' (the default), or 'POST' for a stream behind a POST route. */
  method?: 'GET' | 'POST';
  /**
   * What a POST sends. A FormData, a Blob (a File too) or a URLSearchParams is sent as it is,
   * with the Content-Type fetch() gives it (multipart/form-data with its boundary for a form);
   * any other value is sent as JSON. Each of them can be sent again on the retry after a 401
   * (a ReadableStream could not: it is not supported). A GET sends no body.
   */
  body?: unknown;
}

/**
 * GET a streaming response (text/event-stream) with apiClient's authentication.
 *
 * An EventSource sends cookies only. That fails twice: the Shopify embedded session is a
 * bearer token held in memory, with no cookie, and an expired access cookie never goes
 * through apiClient's refresh. This sends what apiClient sends (the session cookies with
 * credentials 'include', or no cookie in embedded mode; the Authorization header when a bearer
 * token is held) and, on a 401, refreshes the session through the same helper as apiClient and
 * retries once. In embedded mode it renews a missing or nearly expired bearer first, as
 * apiClient does.
 *
 * Resolves with the response once its status is OK; the caller reads the body (see
 * readEventStream in ./event-stream). Rejects with ApiError when the request fails, and with
 * the abort reason when `signal` aborts it.
 *
 * With `method: 'POST'` it POSTs `body` (see StreamRequestOptions) and is otherwise the same:
 * the same authentication, and on a 401 one refresh and one retry with the same body.
 *
 * When `signal` aborts while the session is being refreshed, this stops waiting for the refresh
 * and rejects with the abort reason (the refresh goes on for the other requests).
 */
export function openStream(endpoint: string, options: StreamRequestOptions = {}): Promise<Response> {
  return openStreamAttempt(endpoint, options, false);
}

async function openStreamAttempt(
  endpoint: string,
  options: StreamRequestOptions,
  isRetry: boolean
): Promise<Response> {
  const { params, signal } = options;
  const url = `${getApiBaseUrl()}${endpoint}${buildQueryString(params)}`;

  // Embedded mode: the app JWT is renewed first when it is missing or nearly expired (as for
  // apiClient). Rejects with the abort reason when `signal` aborts while it waits.
  if (isEmbeddedSession()) {
    await renewBeforeSending(endpoint, signal);
  }

  const sentIn = sessionNumber;
  let response: Response;
  try {
    response = await fetch(url, streamRequestInit(options, getBearerToken()));
  } catch (error) {
    if (signal?.aborted) throw error; // stopped by the caller: not a network failure
    throw new ApiError(
      0,
      'Unable to connect to server. Please check your internet connection.',
      ErrorCodes.NETWORK_ERROR
    );
  }

  if (response.ok) {
    return response;
  }

  const errorData = await response.json().catch(() => ({}));

  if (response.status === 401) {
    // Signed out, or in again, since it was sent (leaveSession).
    if (sentIn !== sessionNumber) throw sessionUnavailableError(endpoint);

    if (!isRetry) {
      const outcome = await handleTokenRefresh(signal);
      // The retry sends the same request again: a POST, the same body.
      if (outcome === 'refreshed') {
        return openStreamAttempt(endpoint, options, true);
      }
      if (outcome === 'unavailable') {
        // The session is kept: this request fails, and may be tried again.
        throw sessionUnavailableError(endpoint);
      }
    }
    handleAuthError(isRetry ? 'request_refused' : 'renewal_refused');
    throw new ApiError(
      response.status,
      parseErrorMessage(response.status, errorData, endpoint),
      ErrorCodes.AUTHENTICATION_ERROR,
      errorData
    );
  }

  throw new ApiError(
    response.status,
    parseErrorMessage(response.status, errorData, endpoint),
    getErrorCode(response.status),
    errorData,
    parseFieldErrors(errorData)
  );
}

/** A body fetch() sends as it is, with a Content-Type of its own. */
function isSentAsIs(body: unknown): body is FormData | Blob | URLSearchParams {
  return body instanceof FormData || body instanceof Blob || body instanceof URLSearchParams;
}

/**
 * The fetch() options of a stream request, with the bearer token held now (null: the cookie
 * flow) and the credentials of the session mode (sessionCredentials). A GET (any method but
 * 'POST') is exactly what it was before `method` and `body` existed: no body, no Content-Type.
 * A POST sends its body: a FormData, a Blob or a URLSearchParams as it is (fetch() gives it its
 * own Content-Type), anything else as JSON.
 */
function streamRequestInit({ method, body, signal }: StreamRequestOptions, bearer: string | null): RequestInit {
  if (method !== 'POST') {
    return {
      method: 'GET',
      cache: 'no-store',
      credentials: sessionCredentials(),
      headers: {
        Accept: 'text/event-stream',
        ...(bearer && { Authorization: `Bearer ${bearer}` }),
      },
      signal,
    };
  }

  const payload = isSentAsIs(body) || body === undefined ? body : JSON.stringify(body);
  return {
    method: 'POST',
    cache: 'no-store',
    credentials: sessionCredentials(),
    headers: {
      Accept: 'text/event-stream',
      // Only for JSON: fetch() gives a FormData, a Blob or a URLSearchParams its own.
      ...(typeof payload === 'string' && { 'Content-Type': 'application/json' }),
      ...(bearer && { Authorization: `Bearer ${bearer}` }),
    },
    body: payload,
    signal,
  };
}

/**
 * POST `body` to `endpoint` as api.post does, and resolve with the answer's body as a Blob: for
 * an answer that is not JSON, such as a PDF. It is apiClient's request (the same headers, the
 * same refresh and single retry after a 401, the same ApiError on failure); only the answer is
 * read differently. A 204 resolves with an empty Blob.
 */
export function postBlob(endpoint: string, body?: unknown): Promise<Blob> {
  return sendRequest<Blob>(endpoint, { method: 'POST', body, _responseType: 'blob' });
}

// Convenience methods
export const api = {
  get: <T>(endpoint: string, params?: Record<string, string | number | boolean | undefined>) =>
    apiClient<T>(endpoint, { method: 'GET', params }),
  
  post: <T>(endpoint: string, body?: unknown) =>
    apiClient<T>(endpoint, { method: 'POST', body }),
  
  put: <T>(endpoint: string, body?: unknown) =>
    apiClient<T>(endpoint, { method: 'PUT', body }),
  
  patch: <T>(endpoint: string, body?: unknown) =>
    apiClient<T>(endpoint, { method: 'PATCH', body }),
  
  delete: <T>(endpoint: string) =>
    apiClient<T>(endpoint, { method: 'DELETE' }),

  /** POST JSON and read the answer as a Blob (a PDF): see postBlob. */
  postBlob,
};



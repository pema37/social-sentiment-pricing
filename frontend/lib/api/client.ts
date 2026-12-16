// frontend/lib/api/client.ts

/**
 * API Client - handles fetch, auth, and errors
 * 
 * PATCHED (2025-01-07): Added automatic token refresh on 401 errors.
 * PATCHED (2025-01-15): Integrated centralized error parsing from errors.ts
 */

import {
  getBearerToken,
  setToken,
  setRefreshToken,
  removeAllTokens
} from '@/lib/auth/token';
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

// The session refresh running now, shared by every request that gets a 401 meanwhile
let refreshPromise: Promise<boolean> | null = null;

/**
 * Attempt to refresh the access token using the httpOnly refresh cookie.
 * The cookie is sent automatically via credentials: 'include'.
 */
async function refreshAccessToken(): Promise<boolean> {
  try {
    const response = await fetch(`${getApiBaseUrl()}/api/v1/auth/refresh`, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
      },
    });

    if (!response.ok) {
      return false;
    }

    const data = await response.json();

    // Backend sets new httpOnly cookies automatically.
    // Update the hint cookie so middleware stays in sync.
    if (data.access_token) {
      setToken(data.access_token);
    }
    if (data.refresh_token) {
      setRefreshToken(data.refresh_token);
    }

    return true;
  } catch {
    return false;
  }
}

/**
 * Handle token refresh with deduplication: one refresh at a time, shared by every request that
 * needs it, and a new one only after it has answered.
 *
 * With `signal`, the caller stops waiting when the signal aborts, and this rejects with its
 * abort reason; the refresh itself goes on for the other requests that wait for it. Without a
 * signal, the wait is what it always was.
 */
function handleTokenRefresh(signal?: AbortSignal): Promise<boolean> {
  if (!refreshPromise) {
    refreshPromise = refreshAccessToken().finally(() => {
      refreshPromise = null;
    });
  }
  return signal ? untilAborted(refreshPromise, signal) : refreshPromise;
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

// Handle final auth failure
function handleAuthError() {
  if (typeof window === 'undefined') return;
  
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
 * the reconnect message for a refused credential), not through messageForErrorText, whose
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
  const { method = 'GET', body, headers = {}, params, signal, _isRetry = false } = options;

  const queryString = buildQueryString(params);
  const url = `${getApiBaseUrl()}${endpoint}${queryString}`;

  // Shopify embedded flow: App Bridge session token sent as Bearer header.
  // Regular flow: httpOnly cookies sent automatically via credentials: 'include'.
  const bearer = getBearerToken();

  const config: RequestInit = {
    method,
    cache: 'no-store',
    credentials: 'include',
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
      
      // Handle 401 Unauthorized
      if (response.status === 401) {
        const isAuthEndpoint = endpoint.includes('/auth/login') || 
                               endpoint.includes('/auth/register') ||
                               endpoint.includes('/auth/refresh');
        
        if (_isRetry || isAuthEndpoint) {
          handleAuthError();
          throw new ApiError(
            response.status,
            parseErrorMessage(response.status, errorData, endpoint),
            ErrorCodes.AUTHENTICATION_ERROR,
            errorData
          );
        }
        
        // Rejects with the abort reason when `signal` aborts meanwhile (the catch below).
        const refreshed = await handleTokenRefresh(signal);
        
        if (refreshed) {
          return sendRequest<T>(endpoint, { ...options, _isRetry: true });
        } else {
          handleAuthError();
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
    if (error instanceof ApiError) {
      throw error;
    }
    throw new ApiError(
      0,
      error instanceof Error && error.message.includes('fetch')
        ? 'Unable to connect to server. Please check your internet connection.'
        : 'Network error. Please try again.',
      ErrorCodes.NETWORK_ERROR
    );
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
 * credentials 'include', the Authorization header when a bearer token is held) and, on a
 * 401, refreshes the session through the same helper as apiClient and retries once.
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
    // The retry sends the same request again: a POST, the same body.
    if (!isRetry && (await handleTokenRefresh(signal))) {
      return openStreamAttempt(endpoint, options, true);
    }
    handleAuthError();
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
 * flow). A GET (any method but 'POST') is exactly what it was before `method` and `body`
 * existed: no body, no Content-Type. A POST sends its body: a FormData, a Blob or a
 * URLSearchParams as it is (fetch() gives it its own Content-Type), anything else as JSON.
 */
function streamRequestInit({ method, body, signal }: StreamRequestOptions, bearer: string | null): RequestInit {
  if (method !== 'POST') {
    return {
      method: 'GET',
      cache: 'no-store',
      credentials: 'include',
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
    credentials: 'include',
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



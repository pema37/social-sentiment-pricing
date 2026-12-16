// frontend/lib/api/__tests__/errors-parse.test.ts

/**
 * parseApiError and getErrorMessage (lib/api/errors.ts) for the errors the API client throws.
 *
 * ApiError (lib/api/client.ts) keeps the response body in `details`. parseApiError read a
 * `data` key that ApiError does not have, so for every ApiError it saw no body: the backend's
 * message gave way to the status's stock text in getErrorMessage (the app-wide mutation toast in
 * app/providers.tsx), and a structured error_code was never mapped. It now reads `details`, and
 * the message is the one the client derived from the body (ApiError.message), so the app-wide
 * toast says what the hooks' own toasts say.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { api, ApiError } from '@/lib/api/client';
import {
  ErrorCodes,
  getErrorDetails,
  getErrorMessage,
  isAlreadyProcessedError,
  isAuthError,
  isExpiredError,
  isIntegrationError,
  parseApiError,
} from '@/lib/api/errors';

const API = 'http://localhost:8000/api/v1';
const RECONNECT = "Your store refused ActualPrice's credentials. Reconnect your store in Settings → Integrations.";

/** What the backend answers for HTTPException(status, detail): http_exception_handler's body. */
function productionError(status: number, detail: unknown) {
  return HttpResponse.json(
    { detail, error: detail, status_code: status, correlation_id: 'corr-1' },
    { status }
  );
}

/** The ApiError the client rejects `request` with. */
async function apiFailureOf(request: Promise<unknown>): Promise<ApiError> {
  const error = await request.then(
    () => {
      throw new Error('the request succeeded');
    },
    (reason: unknown) => reason
  );
  expect(error).toBeInstanceOf(ApiError);
  return error as ApiError;
}

describe('parseApiError for an ApiError of the client', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    window.history.replaceState({}, '', '/login');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    window.history.replaceState({}, '', '/');
  });

  it("gives the backend's message, not the status text", async () => {
    server.use(http.get(`${API}/payments/plans/x`, () => productionError(404, 'Plan not found')));

    const error = await apiFailureOf(api.get('/api/v1/payments/plans/x'));

    expect(getErrorMessage(error)).toBe('Plan not found');
    expect(parseApiError(error)).toMatchObject({ code: ErrorCodes.NOT_FOUND, status: 404, message: 'Plan not found' });
  });

  it('gives the message the client shows, for the same error', async () => {
    server.use(http.post(`${API}/auth/register`, () => productionError(400, 'User already exists')));

    const error = await apiFailureOf(api.post('/api/v1/auth/register', { email: 'merchant@example.com' }));

    expect(getErrorMessage(error)).toBe(error.message);
    expect(getErrorMessage(error)).toBe('This email is already registered. Please sign in instead.');
  });

  it('reads a structured error: its message, its code and the suggestion for it', async () => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/apply`, () =>
        productionError(502, { message: RECONNECT, error_code: 'CREDENTIALS_INVALID_RECONNECT_REQUIRED' })
      )
    );

    const error = await apiFailureOf(api.post('/api/v1/pricing/recommendations/rec-1/apply'));

    expect(getErrorDetails(error)).toEqual({
      message: RECONNECT,
      suggestion: 'Go to Settings → Integrations to reconnect your store',
    });
    expect(parseApiError(error)).toMatchObject({ code: ErrorCodes.INTEGRATION_NOT_ACTIVE, status: 502 });
    expect(isIntegrationError(error)).toBe(true);
  });

  it("keeps a server error's own message", async () => {
    // core/exception_handlers.database_exception_handler
    server.use(
      http.get(`${API}/payments/plans`, () =>
        HttpResponse.json(
          { error: 'A database error occurred. Please try again later.', correlation_id: 'corr-1' },
          { status: 503 }
        )
      )
    );

    const error = await apiFailureOf(api.get('/api/v1/payments/plans'));

    expect(getErrorMessage(error)).toBe('A database error occurred. Please try again later.');
    expect(parseApiError(error)).toMatchObject({ code: ErrorCodes.SERVER_ERROR, status: 503 });
  });

  it("gives an unhandled exception's body the server-error text", async () => {
    server.use(
      http.get(`${API}/payments/plans`, () =>
        HttpResponse.json({ error: 'Internal server error', correlation_id: 'corr-1' }, { status: 500 })
      )
    );

    const error = await apiFailureOf(api.get('/api/v1/payments/plans'));

    expect(getErrorMessage(error)).toBe('Server error. Please try again later.');
  });

  it('keeps the field errors of a validation error', async () => {
    server.use(
      http.post(`${API}/auth/register`, () =>
        HttpResponse.json(
          { detail: [{ loc: ['body', 'email'], msg: 'value is not a valid email address', type: 'value_error' }] },
          { status: 422 }
        )
      )
    );

    const error = await apiFailureOf(api.post('/api/v1/auth/register', {}));

    expect(parseApiError(error)).toMatchObject({
      code: ErrorCodes.VALIDATION_ERROR,
      message: 'value is not a valid email address',
      fieldErrors: { email: ['value is not a valid email address'] },
      status: 422,
    });
  });

  it('still tells an authentication error and the conflict of a second Apply', async () => {
    server.use(
      http.post(`${API}/auth/login`, () => productionError(401, 'Incorrect email or password')),
      http.post(`${API}/pricing/recommendations/rec-1/approve`, () =>
        productionError(409, {
          message: 'This recommendation is already being applied. Refresh in a moment to see the result.',
          error_code: 'APPLY_IN_PROGRESS',
        })
      )
    );

    const signIn = await apiFailureOf(api.post('/api/v1/auth/login', {}));
    const secondApply = await apiFailureOf(api.post('/api/v1/pricing/recommendations/rec-1/approve'));

    expect(isAuthError(signIn)).toBe(true);
    expect(getErrorMessage(signIn)).toBe('Incorrect email or password. Please try again.');
    expect(isAuthError(secondApply)).toBe(false);
    expect(isExpiredError(secondApply)).toBe(false);
    expect(isAlreadyProcessedError(secondApply)).toBe(true);
    expect(getErrorMessage(secondApply)).toBe(
      'This recommendation is already being applied. Refresh in a moment to see the result.'
    );
  });

  it('gives a network failure the network code', async () => {
    const error = new ApiError(0, 'Unable to connect to server. Please check your internet connection.', ErrorCodes.NETWORK_ERROR);

    expect(parseApiError(error)).toMatchObject({
      code: ErrorCodes.NETWORK_ERROR,
      message: 'Unable to connect to server. Please check your internet connection.',
    });
  });
});

describe('parseApiError for other errors (unchanged)', () => {
  it('reads an error object that keeps its body in `data`', () => {
    expect(parseApiError({ status: 404, data: { detail: 'Competitor not found' } })).toMatchObject({
      code: ErrorCodes.NOT_FOUND,
      message: 'Competitor not found',
      status: 404,
    });
  });

  it('reads an axios-style error', () => {
    expect(
      parseApiError({ response: { status: 400, data: { detail: 'Bad product id' } } })
    ).toMatchObject({ code: ErrorCodes.VALIDATION_ERROR, message: 'Bad product id' });
  });

  it("gives a plain Error its message, and a failed fetch the network text", () => {
    expect(getErrorMessage(new Error('Invalid price value'))).toBe('Invalid price value');
    expect(parseApiError(new TypeError('Failed to fetch'))).toMatchObject({ code: ErrorCodes.NETWORK_ERROR });
  });
});

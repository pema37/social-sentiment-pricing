// frontend/lib/api/__tests__/error-messages.test.ts

/**
 * The message of an ApiError comes from the backend's error body, in both of its shapes.
 *
 * FastAPI's default handler answers an HTTPException with {"detail": "..."}. Staging and
 * production register core/exception_handlers.http_exception_handler (main.py), which answers
 * {"error": "...", "status_code": ..., "correlation_id": "..."} instead (since 2026-12-11 it
 * sends `detail` too; a backend deployed before that, and its handlers for other exceptions,
 * send only `error`). Until 2026-12-11 the client read only `detail`, so on the deployed
 * backend every such message was replaced by the status's generic text: a mistyped password
 * read "Your session has expired".
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { api, ApiError } from '@/lib/api/client';
import { useAuthStore } from '@/lib/stores/auth-store';

const API = 'http://localhost:8000/api/v1';

/** What core/exception_handlers.http_exception_handler answers for HTTPException(status, detail). */
function productionError(status: number, detail: unknown) {
  return HttpResponse.json({ error: detail, status_code: status, correlation_id: 'corr-1' }, { status });
}

/** The ApiError that `request` rejects with. */
async function failureOf(request: Promise<unknown>): Promise<ApiError> {
  const error = await request.then(
    () => {
      throw new Error('the request succeeded');
    },
    (reason: unknown) => reason
  );
  expect(error).toBeInstanceOf(ApiError);
  return error as ApiError;
}

describe('ApiError messages from the error body', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    // The login and register pages: an auth endpoint's 401 does not navigate from here.
    window.history.replaceState({}, '', '/login');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    window.history.replaceState({}, '', '/');
  });

  describe("production's {error, status_code, correlation_id} body", () => {
    it.each([
      [
        'a wrong password',
        '/auth/login',
        401,
        'Incorrect email or password',
        'Incorrect email or password. Please try again.',
      ],
      [
        'an email that is already registered',
        '/auth/register',
        400,
        'User already exists',
        'This email is already registered. Please sign in instead.',
      ],
      [
        'a deactivated account',
        '/auth/login',
        403,
        'User account is deactivated',
        'This account has been deactivated. Please contact support.',
      ],
      ['any other message', '/auth/register', 404, 'Plan not found', 'Plan not found'],
    ])('shows the message for %s', async (_label, path, status, detail, expected) => {
      server.use(http.post(`${API}${path}`, () => productionError(status, detail)));

      const error = await failureOf(api.post(`/api/v1${path}`, { email: 'merchant@example.com' }));

      expect(error.status).toBe(status);
      expect(error.message).toBe(expected);
    });

    it("gives the login page that message, not 'session expired'", async () => {
      server.use(http.post(`${API}/auth/login`, () => productionError(401, 'Incorrect email or password')));

      const result = await useAuthStore.getState().login('merchant@example.com', 'wrong');

      expect(result).toEqual({ success: false, error: 'Incorrect email or password. Please try again.' });
    });

    it.each([
      ['an empty error', ''],
      ['a blank error', '   '],
      ['an error that is neither text nor {message, error_code}', { code: 'PLAN_NOT_FOUND' }],
      ['no error at all', undefined],
    ])('falls back to the status text for %s', async (_label, detail) => {
      server.use(http.get(`${API}/payments/plans/x`, () => productionError(404, detail)));

      const error = await failureOf(api.get('/api/v1/payments/plans/x'));

      expect(error.message).toBe('Resource not found.');
    });

    // Until 2026-12-11 this fell back to the status text too ("Resource not found."); see
    // error-messages-structured.test.ts for the pricing routes' structured errors.
    it('shows the message of a {message, error_code} error', async () => {
      server.use(
        http.get(`${API}/payments/plans/x`, () =>
          productionError(404, { message: 'Plan not found', error_code: 'PLAN_NOT_FOUND' })
        )
      );

      const error = await failureOf(api.get('/api/v1/payments/plans/x'));

      expect(error.message).toBe('Plan not found');
    });
  });

  describe("the backend's handlers for other exceptions", () => {
    it("shows the status text, not 'Internal server error', for an unhandled exception", async () => {
      // core/exception_handlers.unhandled_exception_handler
      server.use(
        http.get(`${API}/payments/plans`, () =>
          HttpResponse.json({ error: 'Internal server error', correlation_id: 'corr-1' }, { status: 500 })
        )
      );

      const error = await failureOf(api.get('/api/v1/payments/plans'));

      expect(error.status).toBe(500);
      expect(error.message).toBe('Server error. Please try again later.');
    });

    it("shows the database handler's message", async () => {
      // core/exception_handlers.database_exception_handler
      server.use(
        http.get(`${API}/payments/plans`, () =>
          HttpResponse.json(
            { error: 'A database error occurred. Please try again later.', correlation_id: 'corr-1' },
            { status: 503 }
          )
        )
      );

      const error = await failureOf(api.get('/api/v1/payments/plans'));

      expect(error.message).toBe('A database error occurred. Please try again later.');
    });
  });

  describe("FastAPI's {detail} body (unchanged)", () => {
    it('maps a string detail the same way', async () => {
      server.use(
        http.post(`${API}/auth/login`, () =>
          HttpResponse.json({ detail: 'Incorrect email or password' }, { status: 401 })
        )
      );

      const error = await failureOf(api.post('/api/v1/auth/login', {}));

      expect(error.message).toBe('Incorrect email or password. Please try again.');
    });

    it('joins the messages of a validation error', async () => {
      server.use(
        http.post(`${API}/auth/register`, () =>
          HttpResponse.json(
            { detail: [{ loc: ['body', 'email'], msg: 'value is not a valid email address' }] },
            { status: 422 }
          )
        )
      );

      const error = await failureOf(api.post('/api/v1/auth/register', {}));

      expect(error.message).toBe('value is not a valid email address');
      expect(error.fieldErrors).toEqual({ email: ['value is not a valid email address'] });
    });
  });

  describe('a body with both detail and error', () => {
    it('uses detail', async () => {
      server.use(
        http.post(`${API}/auth/login`, () =>
          HttpResponse.json({ detail: 'User account is deactivated', error: 'Forbidden' }, { status: 403 })
        )
      );

      const error = await failureOf(api.post('/api/v1/auth/login', {}));

      expect(error.message).toBe('This account has been deactivated. Please contact support.');
    });

    it('uses a validation detail', async () => {
      server.use(
        http.post(`${API}/auth/register`, () =>
          HttpResponse.json(
            { detail: [{ loc: ['body', 'password'], msg: 'String should have at least 8 characters' }], error: 'Bad' },
            { status: 422 }
          )
        )
      );

      const error = await failureOf(api.post('/api/v1/auth/register', {}));

      expect(error.message).toBe('String should have at least 8 characters');
    });
  });
});

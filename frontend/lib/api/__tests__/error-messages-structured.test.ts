// frontend/lib/api/__tests__/error-messages-structured.test.ts

/**
 * The text of an ApiError for the error bodies the pricing routes send, and where the client's
 * stock texts belong.
 *
 * The approval routes answer an ApprovalError with {"detail": {"message", "error_code"}}, which
 * core/exception_handlers.http_exception_handler sends under both `detail` and `error`
 * (backend/api/v1/routes/pricing/_helpers.py approval_error_to_http). Until 2026-12-11 the
 * client read only a string or a list there, so these messages gave way to a text picked by
 * the status: the "reconnect your store" 502 (Bug 313.01) read "Server is starting up", and a
 * second click on Apply (409 APPLY_IN_PROGRESS) read "This email is already registered."
 *
 * The session-expiry texts are for 401 answers only: a 400 "Invalid or expired reset token" or
 * a 410 "This recommendation has expired" is not a signed-out session.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { api, ApiError } from '@/lib/api/client';
import { pricingApi, ApprovalError } from '@/lib/api/pricing';

const API = 'http://localhost:8000/api/v1';
const RECONNECT = "ActualPrice can't use the saved credentials of your store. Reconnect your store under Integrations.";

/** What the backend answers for HTTPException(status, detail): http_exception_handler's body. */
function productionError(status: number, detail: unknown) {
  return HttpResponse.json(
    { detail, error: detail, status_code: status, correlation_id: 'corr-1' },
    { status }
  );
}

/** The rejection of `request` (fails the test when it resolves). */
async function failureOf(request: Promise<unknown>): Promise<unknown> {
  return request.then(
    () => {
      throw new Error('the request succeeded');
    },
    (reason: unknown) => reason
  );
}

/** The ApiError that `request` rejects with. */
async function apiFailureOf(request: Promise<unknown>): Promise<ApiError> {
  const error = await failureOf(request);
  expect(error).toBeInstanceOf(ApiError);
  return error as ApiError;
}

describe('an error body whose detail is {message, error_code}', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    // A 401 of these tests would otherwise navigate: the client does not leave /login.
    window.history.replaceState({}, '', '/login');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    window.history.replaceState({}, '', '/');
  });

  it.each([
    [
      'APPLY_IN_PROGRESS',
      409,
      'This recommendation is already being applied. Refresh in a moment to see the result.',
    ],
    [
      'VARIANT_PRICES_DIFFER',
      409,
      "This product's variants have different prices in your store, so ActualPrice can't apply one price " +
        'to all of them. Change these prices in your store.',
    ],
    [
      'OUT_OF_BOUNDS',
      422,
      "The recommended price is outside this product's current min/max price bounds. Generate a new recommendation or adjust the bounds.",
    ],
    ['RECOMMENDATION_EXPIRED', 410, 'This recommendation has expired. Please generate a new one.'],
    ['DAILY_LIMIT_REACHED', 429, "You've reached today's limit of price changes. Try again tomorrow."],
    ['INVALID_STATUS', 409, 'This recommendation cannot be modified in its current state'],
  ])('shows the server message for %s (%i)', async (code, status, message) => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/approve`, () =>
        productionError(status, { message, error_code: code })
      )
    );

    const error = await apiFailureOf(api.post('/api/v1/pricing/recommendations/rec-1/approve'));

    expect(error.status).toBe(status);
    expect(error.message).toBe(message);
  });

  it.each([
    ['CREDENTIALS_INVALID_RECONNECT_REQUIRED', RECONNECT],
    ['INVALID_CREDENTIALS', '[API] Invalid API key or access token (unrecognized login or wrong password)'],
  ])('shows the reconnect message for %s, not "Server is starting up"', async (code, message) => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/approve`, () =>
        productionError(502, { message, error_code: code })
      )
    );

    const error = await apiFailureOf(api.post('/api/v1/pricing/recommendations/rec-1/approve'));

    expect(error.status).toBe(502);
    expect(error.message).toBe(RECONNECT);
  });

  it('reads the object under `error` when the body has no detail', async () => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/approve`, () =>
        HttpResponse.json(
          { error: { message: 'This recommendation has already been applied', error_code: 'ALREADY_APPLIED' } },
          { status: 409 }
        )
      )
    );

    const error = await apiFailureOf(api.post('/api/v1/pricing/recommendations/rec-1/approve'));

    expect(error.message).toBe('This recommendation has already been applied');
  });

  it('does not take an expiry message for a signed-out session', async () => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/approve`, () =>
        productionError(410, {
          message: 'This recommendation has expired. Please generate a new one.',
          error_code: 'EXPIRED',
        })
      )
    );

    const error = await apiFailureOf(api.post('/api/v1/pricing/recommendations/rec-1/approve'));

    expect(error.message).not.toMatch(/session/i);
  });

  it.each([
    ['an empty message', { message: '', error_code: 'PLAN_NOT_FOUND' }],
    ['a message that is not text', { message: 42, error_code: 'PLAN_NOT_FOUND' }],
    ['no message', { error_code: 'PLAN_NOT_FOUND' }],
  ])('falls back to the status text for %s', async (_label, detail) => {
    server.use(http.get(`${API}/payments/plans/x`, () => productionError(404, detail)));

    const error = await apiFailureOf(api.get('/api/v1/payments/plans/x'));

    expect(error.message).toBe('Resource not found.');
  });
});

describe('the approval API functions', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('reject Approve with an ApprovalError carrying the message and the code', async () => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/approve`, () =>
        productionError(409, {
          message: 'This recommendation is already being applied. Refresh in a moment to see the result.',
          error_code: 'APPLY_IN_PROGRESS',
        })
      )
    );

    const error = await failureOf(pricingApi.approveRecommendation('rec-1'));

    expect(error).toBeInstanceOf(ApprovalError);
    expect(error).toMatchObject({
      name: 'ApprovalError',
      code: 'APPLY_IN_PROGRESS',
      message: 'This recommendation is already being applied. Refresh in a moment to see the result.',
    });
  });

  it('reject Apply on a refused store token with the reconnect message', async () => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/apply`, () =>
        productionError(502, { message: RECONNECT, error_code: 'CREDENTIALS_INVALID_RECONNECT_REQUIRED' })
      )
    );

    const error = await failureOf(pricingApi.applyRecommendation('rec-1'));

    expect(error).toBeInstanceOf(ApprovalError);
    expect(error).toMatchObject({ code: 'CREDENTIALS_INVALID_RECONNECT_REQUIRED', message: RECONNECT });
  });

  it('reject Reject with an error without a status, so an expiry is not taken for a signed-out session', async () => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/reject`, () =>
        productionError(410, {
          message: 'This recommendation has expired. Please generate a new one.',
          error_code: 'RECOMMENDATION_EXPIRED',
        })
      )
    );

    const error = await failureOf(pricingApi.rejectRecommendation('rec-1', { reason: 'Too low for the season' }));

    expect(error).toBeInstanceOf(ApprovalError);
    expect(error).toMatchObject({
      code: 'RECOMMENDATION_EXPIRED',
      message: 'This recommendation has expired. Please generate a new one.',
    });
    expect(error).not.toHaveProperty('status');
  });

  it('reject with the client message when the body is not structured', async () => {
    server.use(
      http.post(`${API}/pricing/recommendations/rec-1/approve`, () =>
        productionError(404, 'Recommendation not found')
      )
    );

    const error = await failureOf(pricingApi.approveRecommendation('rec-1'));

    expect(error).toBeInstanceOf(Error);
    expect(error).not.toBeInstanceOf(ApprovalError);
    expect((error as Error).message).toBe('Recommendation not found');
    expect(error).not.toHaveProperty('status');
  });
});

describe('the stock texts of a status, where they belong', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    window.history.replaceState({}, '', '/login');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    window.history.replaceState({}, '', '/');
  });

  it('says the email is registered for a 409 of the register endpoint without a usable body', async () => {
    server.use(http.post(`${API}/auth/register`, () => HttpResponse.json({}, { status: 409 })));

    const error = await apiFailureOf(api.post('/api/v1/auth/register', { email: 'merchant@example.com' }));

    expect(error.message).toBe('This email is already registered.');
  });

  it('gives any other 409 without a usable body a neutral conflict text', async () => {
    server.use(http.post(`${API}/pricing/recommendations/rec-1/approve`, () => HttpResponse.json({}, { status: 409 })));

    const error = await apiFailureOf(api.post('/api/v1/pricing/recommendations/rec-1/approve'));

    expect(error.message).not.toMatch(/email/i);
    expect(error.message).toBe('This request conflicts with the latest data. Refresh the page and try again.');
  });

  it('keeps "already exists" texts of other endpoints as they are', async () => {
    server.use(
      http.post(`${API}/competitors/`, () => productionError(400, 'A competitor with this URL already exists'))
    );

    const error = await apiFailureOf(api.post('/api/v1/competitors/', { url: 'https://shop.example' }));

    expect(error.message).toBe('A competitor with this URL already exists');
  });

  it('keeps "Server is starting up" for a 502 without a usable body', async () => {
    server.use(
      http.get(`${API}/products/`, () => new HttpResponse('<html>Bad Gateway</html>', { status: 502 }))
    );

    const error = await apiFailureOf(api.get('/api/v1/products/'));

    expect(error.message).toBe('Server is starting up. Please try again in a moment.');
  });
});

describe('session-expiry texts, for 401 answers only', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    window.history.replaceState({}, '', '/login');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    window.history.replaceState({}, '', '/');
  });

  it.each([
    ['a reset link that expired', '/auth/reset-password', 400, 'Invalid or expired reset token'],
    ['a malformed reset token', '/auth/reset-password', 400, 'Invalid token format'],
    ['an expired offer', '/pricing/rules', 422, 'The promotion window expired before it started'],
    ['a store error', '/integrations/x/sync', 502, 'Shopify answered: Invalid access token'],
  ])('shows %s as it is', async (_label, path, status, detail) => {
    server.use(http.post(`${API}${path}`, () => productionError(status, detail)));

    const error = await apiFailureOf(api.post(`/api/v1${path}`, {}));

    expect(error.status).toBe(status);
    expect(error.message).toBe(detail);
  });

  it.each([
    ['an expired token', 'Token expired'],
    ['an invalid token', 'Invalid token'],
    ['credentials that cannot be validated', 'Could not validate credentials'],
  ])('says the session expired for a 401 with %s', async (_label, detail) => {
    server.use(
      http.get(`${API}/products/`, () => productionError(401, detail)),
      http.post(`${API}/auth/refresh`, () => productionError(401, 'Invalid or expired refresh token'))
    );

    const error = await apiFailureOf(api.get('/api/v1/products/'));

    expect(error.status).toBe(401);
    expect(error.message).toBe('Your session has expired. Please log in again.');
  });
});

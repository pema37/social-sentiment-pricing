// frontend/lib/api/__tests__/shopify-session.test.ts

/**
 * lib/api/shopify-session.ts: the two calls that carry the raw Shopify ID token (BUG-902's
 * frontend half, design R9 4.5), through the API client's per-request `bearer` option:
 *
 * - exchangeShopifySession(idToken, signal?)  POST /api/v1/auth/shopify/session
 * - startEmbeddedInstall(idToken, retry)      POST /api/v1/integrations/shopify/install/session[?retry=1]
 *
 * and the readers of an error answer: the structured detail in ApiError.details (the backend's
 * body: {detail: {message, error_code, claim_integration_id?}, error: <the same>, ...}).
 *
 * The ID token is sent for that one request and never stored; its 401 comes back as it is (no
 * renewal of the embedded session, no "session lost"); no cookie goes with it in embedded mode.
 * Only the global fetch is mocked. Each test is one document: fresh modules.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

type ApiModule = typeof import('@/lib/api/shopify-session');
type ClientModule = typeof import('@/lib/api/client');
type SessionModule = typeof import('@/lib/auth/embedded-session');
type TokenModule = typeof import('@/lib/auth/token');

const API = 'https://api.example.test';
const EXCHANGE_URL = `${API}/api/v1/auth/shopify/session`;
const INSTALL_URL = `${API}/api/v1/integrations/shopify/install/session`;
const ID_TOKEN = 'shopify-id-token';

const SESSION_BODY = {
  access_token: 'app-jwt',
  token_type: 'bearer',
  expires_in: 300,
  shop: 'cool-store.myshopify.com',
  integration_id: '0b9f3c1e-5d2a-4f6b-9c8d-7e6f5a4b3c2d',
  integration_status: 'active',
  needs_reconnect: false,
  claim_integration_id: null,
};

/** The backend's body for an HTTPException with a structured detail. */
function errorBody(status: number, detail: Record<string, unknown>) {
  return { detail, error: detail, status_code: status, correlation_id: 'corr-1' };
}

const fetchMock = vi.fn<typeof fetch>();
let api: ApiModule;
let client: ClientModule;
let session: SessionModule;
let token: TokenModule;
const lost = vi.fn();
const renewer = vi.fn(async () => ({ outcome: 'renewed' as const, accessToken: 'renewed-jwt', expiresIn: 300 }));

function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function initOf(n: number): RequestInit {
  return fetchMock.mock.calls[n]?.[1] ?? {};
}

function headersOf(n: number): Record<string, string> {
  return (initOf(n).headers ?? {}) as Record<string, string>;
}

async function rejectionOf(promise: Promise<unknown>): Promise<unknown> {
  return promise.then(
    () => {
      throw new Error('expected a rejection');
    },
    (reason: unknown) => reason
  );
}

beforeEach(async () => {
  vi.resetModules();
  fetchMock.mockReset();
  lost.mockReset();
  renewer.mockClear();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);

  session = await import('@/lib/auth/embedded-session');
  token = await import('@/lib/auth/token');
  client = await import('@/lib/api/client');
  api = await import('@/lib/api/shopify-session');
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

/** Embedded mode, as the provider sets it in a framed document, with a renewer and a listener. */
function embeddedDocument() {
  session.setSessionMode('embedded');
  session.registerEmbeddedRenewer(renewer);
  session.onEmbeddedSessionLost(lost);
}

// ─────────────────────────────────────────────────────────────────────────────
// exchangeShopifySession
// ─────────────────────────────────────────────────────────────────────────────

describe('exchangeShopifySession', () => {
  it('posts the ID token as the bearer of that one request, with no body and no cookie', async () => {
    embeddedDocument();
    fetchMock.mockResolvedValue(jsonAnswer(200, SESSION_BODY));

    await expect(api.exchangeShopifySession(ID_TOKEN)).resolves.toEqual(SESSION_BODY);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toBe(EXCHANGE_URL);
    expect(initOf(0).method).toBe('POST');
    expect(initOf(0).body).toBeUndefined();
    expect(initOf(0).credentials).toBe('omit');
    expect(headersOf(0).Authorization).toBe(`Bearer ${ID_TOKEN}`);
    // Sent at once: the embedded session is not renewed first (the exchange IS the renewal).
    expect(renewer).not.toHaveBeenCalled();
  });

  it('stores nothing: neither the ID token nor the answered app JWT becomes the bearer', async () => {
    embeddedDocument();
    fetchMock.mockResolvedValue(jsonAnswer(200, SESSION_BODY));

    await api.exchangeShopifySession(ID_TOKEN);

    expect(token.getBearerToken()).toBeNull();
    expect(session.getEmbeddedBearer()).toBeNull();
  });

  it('passes the abort signal on', async () => {
    embeddedDocument();
    const controller = new AbortController();
    fetchMock.mockResolvedValue(jsonAnswer(200, SESSION_BODY));

    await api.exchangeShopifySession(ID_TOKEN, controller.signal);

    expect(initOf(0).signal).toBe(controller.signal);
  });

  it('throws its 401 as it is: no renewal, no second request, no "session lost"', async () => {
    embeddedDocument();
    const detail = {
      message: 'The Shopify session could not be verified. Reload the app from your Shopify admin.',
      error_code: 'SHOPIFY_SESSION_INVALID',
    };
    fetchMock.mockResolvedValue(jsonAnswer(401, errorBody(401, detail)));

    const error = await rejectionOf(api.exchangeShopifySession(ID_TOKEN));

    expect(error).toBeInstanceOf(client.ApiError);
    expect((error as InstanceType<ClientModule['ApiError']>).status).toBe(401);
    expect(api.shopifyErrorDetailOf(error)).toEqual(detail);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(renewer).not.toHaveBeenCalled();
    expect(lost).not.toHaveBeenCalled();
  });

  it('keeps the claim id of a 409 SHOP_NOT_LINKED in ApiError.details', async () => {
    embeddedDocument();
    const detail = {
      message: 'This shop is not connected to an ActualPrice account yet. Sign in or create an account to connect it.',
      error_code: 'SHOP_NOT_LINKED',
      claim_integration_id: '11111111-2222-4333-8444-555555555555',
    };
    fetchMock.mockResolvedValue(jsonAnswer(409, errorBody(409, detail)));

    const error = await rejectionOf(api.exchangeShopifySession(ID_TOKEN));

    expect(api.shopifyErrorDetailOf(error)).toEqual(detail);
    expect(api.refusalOf(error)).toEqual({
      kind: 'refused',
      status: 409,
      errorCode: 'SHOP_NOT_LINKED',
      claimIntegrationId: '11111111-2222-4333-8444-555555555555',
    });
  });

  it('refuses an empty ID token without sending anything', async () => {
    embeddedDocument();

    await expect(api.exchangeShopifySession('')).rejects.toThrow(TypeError);

    expect(fetchMock).not.toHaveBeenCalled();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// startEmbeddedInstall
// ─────────────────────────────────────────────────────────────────────────────

describe('startEmbeddedInstall', () => {
  const ANSWER = { authorization_url: 'https://admin.shopify.com/store/cool-store/oauth/authorize?client_id=abc' };

  it('posts the ID token as the bearer, without retry=1 for the automatic step', async () => {
    embeddedDocument();
    fetchMock.mockResolvedValue(jsonAnswer(200, ANSWER));

    await expect(api.startEmbeddedInstall(ID_TOKEN, false)).resolves.toEqual(ANSWER);

    expect(String(fetchMock.mock.calls[0][0])).toBe(INSTALL_URL);
    expect(initOf(0).method).toBe('POST');
    expect(initOf(0).body).toBeUndefined();
    expect(initOf(0).credentials).toBe('omit');
    expect(headersOf(0).Authorization).toBe(`Bearer ${ID_TOKEN}`);
    expect(renewer).not.toHaveBeenCalled();
    expect(session.getEmbeddedBearer()).toBeNull();
  });

  it('sends retry=1 when a person asked to try again', async () => {
    embeddedDocument();
    fetchMock.mockResolvedValue(jsonAnswer(200, ANSWER));

    await api.startEmbeddedInstall(ID_TOKEN, true);

    expect(String(fetchMock.mock.calls[0][0])).toBe(`${INSTALL_URL}?retry=1`);
  });

  it('passes the abort signal on', async () => {
    embeddedDocument();
    const controller = new AbortController();
    fetchMock.mockResolvedValue(jsonAnswer(200, ANSWER));

    await api.startEmbeddedInstall(ID_TOKEN, false, controller.signal);

    expect(initOf(0).signal).toBe(controller.signal);
  });

  it('throws 409 SHOPIFY_CONNECT_JUST_FAILED with its code readable', async () => {
    embeddedDocument();
    const detail = {
      message: 'The last attempt to connect this store did not finish. Try again to connect it.',
      error_code: 'SHOPIFY_CONNECT_JUST_FAILED',
    };
    fetchMock.mockResolvedValue(jsonAnswer(409, errorBody(409, detail)));

    const error = await rejectionOf(api.startEmbeddedInstall(ID_TOKEN, false));

    expect(api.refusalOf(error)).toEqual({
      kind: 'refused',
      status: 409,
      errorCode: 'SHOPIFY_CONNECT_JUST_FAILED',
      claimIntegrationId: undefined,
    });
  });

  it('throws its 401 as it is: no renewal, no "session lost"', async () => {
    embeddedDocument();
    fetchMock.mockResolvedValue(
      jsonAnswer(401, errorBody(401, { message: 'x', error_code: 'SHOPIFY_SESSION_INVALID' }))
    );

    const error = await rejectionOf(api.startEmbeddedInstall(ID_TOKEN, true));

    expect(api.refusalOf(error)).toMatchObject({ kind: 'refused', status: 401, errorCode: 'SHOPIFY_SESSION_INVALID' });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(renewer).not.toHaveBeenCalled();
    expect(lost).not.toHaveBeenCalled();
  });

  it('refuses an empty ID token without sending anything', async () => {
    embeddedDocument();

    await expect(api.startEmbeddedInstall('', true)).rejects.toThrow(TypeError);

    expect(fetchMock).not.toHaveBeenCalled();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// Reading an error answer
// ─────────────────────────────────────────────────────────────────────────────

describe('isShopifyErrorDetail', () => {
  it('accepts an object with a non-empty string error_code', () => {
    expect(api.isShopifyErrorDetail({ error_code: 'SHOP_NOT_LINKED' })).toBe(true);
    expect(api.isShopifyErrorDetail({ message: 'm', error_code: 'X', claim_integration_id: null })).toBe(true);
  });

  it('refuses anything else', () => {
    expect(api.isShopifyErrorDetail(null)).toBe(false);
    expect(api.isShopifyErrorDetail(undefined)).toBe(false);
    expect(api.isShopifyErrorDetail('SHOP_NOT_LINKED')).toBe(false);
    expect(api.isShopifyErrorDetail(['SHOP_NOT_LINKED'])).toBe(false);
    expect(api.isShopifyErrorDetail({})).toBe(false);
    expect(api.isShopifyErrorDetail({ error_code: '' })).toBe(false);
    expect(api.isShopifyErrorDetail({ error_code: 409 })).toBe(false);
    expect(api.isShopifyErrorDetail({ message: 'only a message' })).toBe(false);
  });
});

describe('shopifyErrorDetailOf', () => {
  it('reads the detail under `detail`, else under `error`', () => {
    const detail = { message: 'm', error_code: 'SHOP_LINK_AMBIGUOUS' };
    expect(api.shopifyErrorDetailOf(new client.ApiError(409, 'x', undefined, { detail }))).toEqual(detail);
    expect(api.shopifyErrorDetailOf(new client.ApiError(409, 'x', undefined, { detail: 'text', error: detail }))).toEqual(detail);
  });

  it('is null for an answer without a structured detail, and for anything not an ApiError', () => {
    expect(api.shopifyErrorDetailOf(new client.ApiError(500, 'x', undefined, { detail: 'Internal Server Error' }))).toBeNull();
    expect(api.shopifyErrorDetailOf(new client.ApiError(500, 'x', undefined, {}))).toBeNull();
    expect(api.shopifyErrorDetailOf(new client.ApiError(500, 'x'))).toBeNull();
    expect(api.shopifyErrorDetailOf(new client.ApiError(500, 'x', undefined, 'text'))).toBeNull();
    expect(api.shopifyErrorDetailOf(new Error('x'))).toBeNull();
    expect(api.shopifyErrorDetailOf({ details: { detail: { error_code: 'X' } } })).toBeNull();
    expect(api.shopifyErrorDetailOf(null)).toBeNull();
  });
});

describe('refusalOf', () => {
  it('is a refusal for an ApiError with an HTTP status, its code and claim id read from the detail', () => {
    const error = new client.ApiError(409, 'x', undefined, {
      detail: { message: 'm', error_code: 'SHOP_NOT_LINKED', claim_integration_id: null },
    });
    expect(api.refusalOf(error)).toEqual({ kind: 'refused', status: 409, errorCode: 'SHOP_NOT_LINKED', claimIntegrationId: null });
  });

  it('is a refusal without a code for an answer without a structured detail (a 429, a 5xx)', () => {
    expect(api.refusalOf(new client.ApiError(429, 'x', undefined, { detail: 'Rate limit exceeded' }))).toEqual({
      kind: 'refused',
      status: 429,
      errorCode: null,
      claimIntegrationId: undefined,
    });
    expect(api.refusalOf(new client.ApiError(502, 'x', undefined, {}))).toMatchObject({ status: 502, errorCode: null });
  });

  it('is "no answer" for the network (status 0) and for anything not an ApiError', () => {
    expect(api.refusalOf(new client.ApiError(0, 'Network error. Please try again.'))).toEqual({ kind: 'no_answer' });
    expect(api.refusalOf(new TypeError('Failed to fetch'))).toEqual({ kind: 'no_answer' });
    expect(api.refusalOf(undefined)).toEqual({ kind: 'no_answer' });
  });
});

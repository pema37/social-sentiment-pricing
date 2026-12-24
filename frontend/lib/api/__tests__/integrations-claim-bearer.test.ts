// frontend/lib/api/__tests__/integrations-claim-bearer.test.ts

/**
 * The two claim calls of lib/api/integrations.ts accept a per-request bearer (R10-D2, design R9
 * 4.4.2 and 4.5): inside the Shopify admin, the linking token of a sign-in in the frame is sent
 * as the Authorization header of that one request, never stored, and its 401 comes back as it
 * is. Without the option the calls are as before: the session's bearer and the client's 401 path.
 *
 * Only the global fetch is mocked, so each test sees every request. Each test is one document:
 * fresh modules, the session mode set once.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

type IntegrationsModule = typeof import('@/lib/api/integrations');
type SessionModule = typeof import('@/lib/auth/embedded-session');
type TokenModule = typeof import('@/lib/auth/token');
type ClientModule = typeof import('@/lib/api/client');

const API = 'https://api.example.test';
const ID = '3f2b8c1e-5d4a-4b6f-9e21-7a8c9d0e1f23';
const CLAIM = `${API}/api/v1/integrations/${ID}/claim`;
const PREVIEW = { integration_id: ID, platform: 'shopify', shop_domain: 'cool-store.myshopify.com', account_email: 'a@example.test' };
const CLAIMED = { ok: true, integration_id: ID, status: 'active' };

const fetchMock = vi.fn<typeof fetch>();
let integrations: IntegrationsModule;
let session: SessionModule;
let token: TokenModule;
let client: ClientModule;
const lost = vi.fn();
const realLocation = window.location;

function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

function headersOf(n: number): Record<string, string> {
  return (fetchMock.mock.calls[n]?.[1]?.headers ?? {}) as Record<string, string>;
}

async function newDocument(mode: 'embedded' | 'standalone') {
  vi.resetModules();
  session = await import('@/lib/auth/embedded-session');
  token = await import('@/lib/auth/token');
  client = await import('@/lib/api/client');
  integrations = await import('@/lib/api/integrations');
  session.setSessionMode(mode);
  session.onEmbeddedSessionLost(lost);
}

beforeEach(() => {
  fetchMock.mockReset();
  lost.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  Object.defineProperty(window, 'location', {
    configurable: true,
    value: { pathname: '/dashboard', search: '', href: 'https://app.example.test/dashboard' },
  });
});

afterEach(() => {
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe('in embedded mode, with the linking token', () => {
  beforeEach(async () => {
    await newDocument('embedded');
  });

  it('sends the preview and the claim with that token, no cookie, and stores nothing', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(200, PREVIEW))
      .mockResolvedValueOnce(jsonAnswer(200, CLAIMED));
    const renewer = vi.fn();
    session.registerEmbeddedRenewer(renewer);

    await expect(integrations.getClaimPreview(ID, { bearer: 'linking-jwt' })).resolves.toEqual(PREVIEW);
    await expect(integrations.claimIntegration(ID, { bearer: 'linking-jwt' })).resolves.toEqual(CLAIMED);

    expect(requests()).toEqual([`GET ${CLAIM}`, `POST ${CLAIM}`]);
    expect(headersOf(0).Authorization).toBe('Bearer linking-jwt');
    expect(headersOf(1).Authorization).toBe('Bearer linking-jwt');
    expect(fetchMock.mock.calls.map(([, init]) => init?.credentials)).toEqual(['omit', 'omit']);
    // The shop has no session yet: nothing renews it before these calls, nothing holds the token.
    expect(renewer).not.toHaveBeenCalled();
    expect(token.getBearerToken()).toBeNull();
    expect(session.getEmbeddedBearer()).toBeNull();
  });

  it('throws its 401 as it is: no renewal, no "session lost"', async () => {
    fetchMock.mockResolvedValue(jsonAnswer(401, { detail: 'Could not validate credentials' }));
    const renewer = vi.fn();
    session.registerEmbeddedRenewer(renewer);

    const error = await integrations.claimIntegration(ID, { bearer: 'linking-jwt' }).catch((reason: unknown) => reason);

    expect(error).toBeInstanceOf(client.ApiError);
    expect((error as InstanceType<ClientModule['ApiError']>).status).toBe(401);
    expect(requests()).toEqual([`POST ${CLAIM}`]);
    expect(renewer).not.toHaveBeenCalled();
    expect(lost).not.toHaveBeenCalled();
  });

  it('refuses an empty token without sending anything', async () => {
    await expect(integrations.getClaimPreview(ID, { bearer: '' })).rejects.toBeInstanceOf(TypeError);
    await expect(integrations.claimIntegration(ID, { bearer: '' })).rejects.toBeInstanceOf(TypeError);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("without the option, sends the session's app JWT (the claim banner of a ready app)", async () => {
    session.registerEmbeddedRenewer(async () => ({ outcome: 'renewed', accessToken: 'app-jwt', expiresIn: 300 }));
    fetchMock.mockResolvedValue(jsonAnswer(200, PREVIEW));

    await expect(integrations.getClaimPreview(ID)).resolves.toEqual(PREVIEW);

    expect(requests()).toEqual([`GET ${CLAIM}`]);
    expect(headersOf(0).Authorization).toBe('Bearer app-jwt');
  });
});

describe('in standalone mode, without the option (the claim page)', () => {
  beforeEach(async () => {
    await newDocument('standalone');
  });

  it('is unchanged: the cookie, no Authorization without a held token', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(200, PREVIEW))
      .mockResolvedValueOnce(jsonAnswer(200, CLAIMED));

    await integrations.getClaimPreview(ID);
    await integrations.claimIntegration(ID);

    expect(requests()).toEqual([`GET ${CLAIM}`, `POST ${CLAIM}`]);
    expect(fetchMock.mock.calls.map(([, init]) => init?.credentials)).toEqual(['include', 'include']);
    expect(headersOf(0).Authorization).toBeUndefined();
    expect(JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body))).toEqual({});
  });
});

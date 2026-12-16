// frontend/lib/api/__tests__/retrospective-audit-report.test.ts
//
// BUG-054: the retrospective audit page (app/(dashboard)/analytics/audit/page.tsx) sent its own
// requests, the PDF one with fetch() and a hand-built Authorization header. Both requests now
// live in lib/api/retrospective-audit-report.ts and go through the shared client:
//  - POST /api/v1/audit/retrospective/email with api.post;
//  - POST /api/v1/audit/retrospective/pdf with api.postBlob, since its answer is application/pdf
//    bytes, which api.post cannot hand back (apiClient reads every 2xx body as JSON).
//
// Mocks the shared client's api.post (not MSW) and the global fetch; the rest of the client
// (api.postBlob, apiClient, the session refresh, ApiError) is the real one, so a refresh after a
// 401 is a fetch call of its own (POST /api/v1/auth/refresh). For the browser storage checks,
// localStorage and sessionStorage are swapped for stand-ins that record every read.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const mockApi = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock('@/lib/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api/client')>();
  return { ...actual, api: { ...actual.api, ...mockApi } };
});

import { ApiError, api } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { getBearerToken, removeAllTokens, setToken } from '@/lib/auth/token';
import {
  retrospectiveAuditReportApi,
  type AuditEmailRequest,
  type AuditEmailResponse,
} from '@/lib/api/retrospective-audit-report';

const API_URL = 'https://api.example.test';
const PDF_URL = `${API_URL}/api/v1/audit/retrospective/pdf`;
const REFRESH_URL = `${API_URL}/api/v1/auth/refresh`;
const PDF_BYTES = '%PDF-1.4\n% retrospective audit\n%%EOF\n';

/** POST /audit/retrospective/pdf, answered: the PDF as an attachment. */
function pdfAnswer(): Response {
  return new Response(PDF_BYTES, {
    status: 200,
    headers: {
      'Content-Type': 'application/pdf',
      'Content-Disposition': 'attachment; filename="pricing-audit-90d-20261210.pdf"',
    },
  });
}

/** A JSON answer, the way FastAPI sends its errors. */
function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** POST /api/v1/auth/refresh, answered: the client keeps the new access token in memory. */
function refreshAnswer(accessToken = 'fresh-session-token'): Response {
  return jsonAnswer(200, { access_token: accessToken, token_type: 'bearer' });
}

const fetchMock = vi.fn<typeof fetch>();

/** "METHOD url" of every fetch call, in order. */
function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

/** The RequestInit of the n-th fetch call. */
function requestInit(n: number): RequestInit {
  const init = fetchMock.mock.calls[n]?.[1];
  if (!init) throw new Error(`fetch call ${n} has no RequestInit`);
  return init;
}

/** The headers the n-th fetch call sent. */
function requestHeaders(n: number): Record<string, string> {
  return requestInit(n).headers as Record<string, string>;
}

beforeEach(() => {
  mockApi.post.mockReset();
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API_URL);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  removeAllTokens();
  window.history.replaceState({}, '', '/');
});

// ─────────────────────────────────────────────────────────────────────────────
// emailPdf
// ─────────────────────────────────────────────────────────────────────────────

describe('retrospectiveAuditReportApi.emailPdf', () => {
  const REQUEST: AuditEmailRequest = {
    to_email: 'prospect@store.com',
    lookback_days: 60,
    store_name: 'Acme Outdoors',
    personal_note: 'As promised, the numbers.',
  };

  // POST /audit/retrospective/email: AuditEmailResponse in backend/api/v1/routes/audit_email.py.
  const SENT: AuditEmailResponse = {
    success: true,
    message: 'Audit sent to prospect@store.com',
    message_id: 'msg-1',
  };

  it('posts the request to /api/v1/audit/retrospective/email through the shared client', async () => {
    mockApi.post.mockResolvedValueOnce(SENT);

    await expect(retrospectiveAuditReportApi.emailPdf(REQUEST)).resolves.toEqual(SENT);

    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/audit/retrospective/email', REQUEST);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects with the shared client's error when the e-mail cannot be sent", async () => {
    const refused = new ApiError(
      502,
      'Failed to send email: SendGrid quota exceeded',
      ErrorCodes.SERVER_ERROR
    );
    mockApi.post.mockRejectedValueOnce(refused);

    await expect(retrospectiveAuditReportApi.emailPdf(REQUEST)).rejects.toBe(refused);
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// downloadPdf
// ─────────────────────────────────────────────────────────────────────────────

describe('retrospectiveAuditReportApi.downloadPdf', () => {
  it('POSTs lookback_days to /api/v1/audit/retrospective/pdf with the session cookies and resolves with the PDF', async () => {
    fetchMock.mockResolvedValueOnce(pdfAnswer());

    const pdf = await retrospectiveAuditReportApi.downloadPdf(30);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(PDF_URL);
    const init = requestInit(0);
    expect(init.method).toBe('POST');
    expect(init.credentials).toBe('include');
    expect(init.body).toBe(JSON.stringify({ lookback_days: 30 }));
    // No session token in memory (the cookie flow): no Authorization header.
    expect(init.headers).toEqual({ 'Content-Type': 'application/json' });

    expect(pdf).toBeInstanceOf(Blob);
    expect(pdf.type).toBe('application/pdf');
    expect(await pdf.text()).toBe(PDF_BYTES);
  });

  it('asks the API host the shared client uses for every request', async () => {
    // Unset: the client's default host. The page used a same-origin path, which next.config.ts
    // rewrites to that same host.
    vi.stubEnv('NEXT_PUBLIC_API_URL', '');
    fetchMock.mockResolvedValueOnce(pdfAnswer());
    await retrospectiveAuditReportApi.downloadPdf(90);
    // A Railway URL written with http:// is asked over https://.
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://backend.example.up.railway.app');
    fetchMock.mockResolvedValueOnce(pdfAnswer());
    await retrospectiveAuditReportApi.downloadPdf(90);

    expect(fetchMock.mock.calls.map(([input]) => String(input))).toEqual([
      'http://localhost:8000/api/v1/audit/retrospective/pdf',
      'https://backend.example.up.railway.app/api/v1/audit/retrospective/pdf',
    ]);
  });

  it('sends the in-memory Shopify session token as a Bearer header, as apiClient does', async () => {
    setToken('app-bridge-session-token');
    fetchMock.mockResolvedValueOnce(pdfAnswer());

    await retrospectiveAuditReportApi.downloadPdf(90);

    expect(requestHeaders(0)).toEqual({
      'Content-Type': 'application/json',
      Authorization: 'Bearer app-bridge-session-token',
    });
  });

  it('on a 401, lets the shared client refresh the session, then asks once more', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(refreshAnswer())
      .mockResolvedValueOnce(pdfAnswer());

    const pdf = await retrospectiveAuditReportApi.downloadPdf(90);

    expect(await pdf.text()).toBe(PDF_BYTES);
    expect(requests()).toEqual([`POST ${PDF_URL}`, `POST ${REFRESH_URL}`, `POST ${PDF_URL}`]);
    expect(requestInit(1).credentials).toBe('include'); // the refresh cookie
    expect(requestInit(2)).toMatchObject({
      method: 'POST',
      credentials: 'include',
      body: JSON.stringify({ lookback_days: 90 }),
    });
  });

  it('asks again with the token the refresh left in memory (Shopify embedded)', async () => {
    setToken('expired-session-token');
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Token expired' }))
      .mockResolvedValueOnce(refreshAnswer('refreshed-session-token'))
      .mockResolvedValueOnce(pdfAnswer());

    await retrospectiveAuditReportApi.downloadPdf(90);

    expect(requestHeaders(0).Authorization).toBe('Bearer expired-session-token');
    expect(requestHeaders(2).Authorization).toBe('Bearer refreshed-session-token');
  });

  it('on a 401 the session cannot be refreshed: rejects with an authentication ApiError, asks no more and signs out', async () => {
    window.history.replaceState({}, '', '/login'); // the client does not navigate away from /login
    setToken('expired-session-token');
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Invalid refresh token' }));

    const error = await retrospectiveAuditReportApi.downloadPdf(90).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 401,
      code: ErrorCodes.AUTHENTICATION_ERROR,
      message: 'Your session has expired. Please log in again.',
    });
    expect(requests()).toEqual([`POST ${PDF_URL}`, `POST ${REFRESH_URL}`]);
    expect(getBearerToken()).toBeNull();
  });

  it('a second 401 after the refresh rejects with an authentication ApiError, without another refresh', async () => {
    window.history.replaceState({}, '', '/login');
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(refreshAnswer())
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }));

    const error = await retrospectiveAuditReportApi.downloadPdf(90).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 401,
      code: ErrorCodes.AUTHENTICATION_ERROR,
      message: 'Your session has expired. Please log in again.',
    });
    expect(requests()).toEqual([`POST ${PDF_URL}`, `POST ${REFRESH_URL}`, `POST ${PDF_URL}`]);
    expect(getBearerToken()).toBeNull(); // signed out, as after any request of the client
  });

  it.each([
    {
      status: 500,
      answer: () => jsonAnswer(500, { detail: 'PDF generation failed' }),
      code: ErrorCodes.SERVER_ERROR,
      message: 'PDF generation failed',
    },
    {
      status: 403,
      answer: () => jsonAnswer(403, { detail: 'Inactive user' }),
      code: ErrorCodes.AUTHORIZATION_ERROR,
      message: 'Inactive user',
    },
    {
      status: 422,
      answer: () =>
        jsonAnswer(422, {
          detail: [
            {
              loc: ['body', 'lookback_days'],
              msg: 'Input should be less than or equal to 365',
              type: 'less_than_equal',
            },
          ],
        }),
      code: ErrorCodes.VALIDATION_ERROR,
      message: 'Input should be less than or equal to 365',
    },
    {
      // The error body of the deployed backend (core/exception_handlers.py), without `detail`.
      status: 500,
      answer: () => jsonAnswer(500, { error: 'Internal server error', status_code: 500, correlation_id: 'c-1' }),
      code: ErrorCodes.SERVER_ERROR,
      message: 'Server error. Please try again later.',
    },
    {
      // The Railway edge, while the backend restarts: not JSON.
      status: 502,
      answer: () =>
        new Response('<html><body>Bad Gateway</body></html>', {
          status: 502,
          headers: { 'Content-Type': 'text/html' },
        }),
      code: ErrorCodes.SERVER_ERROR,
      message: 'Server is starting up. Please try again in a moment.',
    },
  ])(
    'a $status answer rejects with an ApiError carrying the status, the code and "$message"',
    async ({ status, answer, code, message }) => {
      fetchMock.mockResolvedValueOnce(answer());

      const error = await retrospectiveAuditReportApi.downloadPdf(90).catch((e: unknown) => e);

      expect(error).toBeInstanceOf(ApiError);
      expect(error).toMatchObject({ status, code, message });
      expect(fetchMock).toHaveBeenCalledTimes(1); // only a 401 calls for a refresh
    }
  );

  it('rejects with a network ApiError when no answer comes back', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));

    const error = await retrospectiveAuditReportApi.downloadPdf(90).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 0,
      code: ErrorCodes.NETWORK_ERROR,
      message: 'Unable to connect to server. Please check your internet connection.',
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('rejects with a network ApiError when the answer breaks off while the PDF is read', async () => {
    const brokenOff = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('%PDF-1.4\n'));
        controller.error(new TypeError('terminated'));
      },
    });
    fetchMock.mockResolvedValueOnce(new Response(brokenOff, { status: 200 }));

    const error = await retrospectiveAuditReportApi.downloadPdf(90).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 0, code: ErrorCodes.NETWORK_ERROR, message: 'Network error. Please try again.' });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// Browser storage. BUG-054 was filed because the page sent a token it read from localStorage.
// ─────────────────────────────────────────────────────────────────────────────

const LEAKED = 'token-from-browser-storage';

/** happy-dom's own storages, kept before any test swaps the globals. */
const REAL_STORAGES = [window.localStorage, window.sessionStorage];

/** Where earlier code kept the token: the audit page, and lib/auth/token.ts before BUG-001. */
const LEGACY_TOKEN_KEYS = ['access_token', 'ssp_access_token'];

/**
 * Stands in for localStorage or sessionStorage. It records every property read, and has a
 * token for whoever asks: getItem() and key() return it, and so does a key read directly.
 *
 * Why not spies: vi.spyOn(Storage.prototype, 'getItem') never sees a localStorage read here.
 * happy-dom's Storage pins its own bound copy of getItem the first time getItem is read, and
 * MSW's cookie store reads localStorage when lib/testing/setup.ts starts the server, before any
 * spy exists. A later vi.spyOn(localStorage, 'getItem') just hands back that prototype spy.
 */
function storageTrap(): { storage: Storage; reads: (string | symbol)[] } {
  const reads: (string | symbol)[] = [];
  const storage = new Proxy({} as Storage, {
    get(_target, property) {
      reads.push(property);
      if (property === 'length') return 1;
      if (property === 'getItem' || property === 'key') return () => LEAKED;
      if (property === 'setItem' || property === 'removeItem' || property === 'clear') {
        return () => undefined;
      }
      return LEAKED;
    },
  });
  return { storage, reads };
}

describe('retrospectiveAuditReportApi and browser storage', () => {
  it('its source never names localStorage or sessionStorage', () => {
    const source = readFileSync(
      resolve(dirname(fileURLToPath(import.meta.url)), '../retrospective-audit-report.ts'),
      'utf8'
    );

    expect(source).not.toMatch(/localStorage|sessionStorage/);
  });

  describe.each<[flow: string, token: string | null]>([
    ['the cookie flow (no token in memory)', null],
    ['the Shopify embedded flow (token in memory)', 'app-bridge-session-token'],
  ])('in %s', (_flow, token) => {
    let local: ReturnType<typeof storageTrap>;
    let session: ReturnType<typeof storageTrap>;

    beforeEach(() => {
      // In the real storages too, for code that kept hold of one before the globals were swapped.
      for (const storage of REAL_STORAGES) {
        for (const key of LEGACY_TOKEN_KEYS) storage.setItem(key, LEAKED);
      }
      local = storageTrap();
      session = storageTrap();
      vi.stubGlobal('localStorage', local.storage);
      vi.stubGlobal('sessionStorage', session.storage);
      if (token) setToken(token);
    });

    afterEach(() => {
      for (const storage of REAL_STORAGES) {
        for (const key of LEGACY_TOKEN_KEYS) storage.removeItem(key);
      }
    });

    /** Neither storage was read, and no request carried a token from one. */
    function expectNothingFromStorage(): void {
      expect(local.reads).toEqual([]);
      expect(session.reads).toEqual([]);
      for (const [input, init] of fetchMock.mock.calls) {
        const sent = [String(input), ...new Headers(init?.headers).values(), String(init?.body)];
        expect(sent.join('\n')).not.toContain(LEAKED);
      }
      expect(JSON.stringify(mockApi.post.mock.calls)).not.toContain(LEAKED);
    }

    it('downloadPdf and emailPdf read no storage and send no token from it', async () => {
      fetchMock.mockResolvedValueOnce(pdfAnswer());
      mockApi.post.mockResolvedValueOnce({ success: true, message: 'Audit sent to a@b.co' });

      await retrospectiveAuditReportApi.downloadPdf(90);
      await retrospectiveAuditReportApi.emailPdf({ to_email: 'a@b.co', lookback_days: 90 });

      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(mockApi.post).toHaveBeenCalledTimes(1);
      expectNothingFromStorage();
    });

    it('downloadPdf reads no storage when it asks again after a 401', async () => {
      fetchMock
        .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
        .mockResolvedValueOnce(refreshAnswer())
        .mockResolvedValueOnce(pdfAnswer());

      await retrospectiveAuditReportApi.downloadPdf(90);

      expect(requests()).toEqual([`POST ${PDF_URL}`, `POST ${REFRESH_URL}`, `POST ${PDF_URL}`]);
      expectNothingFromStorage();
    });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// The PDF request is the shared client's (api.postBlob): no fetch() and no token of its own.
// (apiClient's JSON reading, which api.post uses, rejects this answer: see
// lib/api/__tests__/client-stream-and-blob.test.ts.)
// ─────────────────────────────────────────────────────────────────────────────

describe('retrospectiveAuditReportApi.downloadPdf and the shared client', () => {
  it('asks api.postBlob for the PDF and resolves with its Blob', async () => {
    const pdf = new Blob([PDF_BYTES], { type: 'application/pdf' });
    const postBlob = vi.spyOn(api, 'postBlob').mockResolvedValueOnce(pdf);

    await expect(retrospectiveAuditReportApi.downloadPdf(60)).resolves.toBe(pdf);

    expect(postBlob).toHaveBeenCalledTimes(1);
    expect(postBlob).toHaveBeenCalledWith('/api/v1/audit/retrospective/pdf', { lookback_days: 60 });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects with api.postBlob's error as it is", async () => {
    const refused = new ApiError(500, 'PDF generation failed', ErrorCodes.SERVER_ERROR);
    vi.spyOn(api, 'postBlob').mockRejectedValueOnce(refused);

    await expect(retrospectiveAuditReportApi.downloadPdf(60)).rejects.toBe(refused);
  });

  it('its source sends no request of its own', () => {
    const source = readFileSync(
      resolve(dirname(fileURLToPath(import.meta.url)), '../retrospective-audit-report.ts'),
      'utf8'
    );
    const code = source.replace(/\/\*[\s\S]*?\*\/|\/\/[^\n]*/g, ''); // the comments may tell the story

    expect(code).not.toMatch(/\bfetch\(/);
    expect(code).not.toMatch(/getBearerToken|Authorization|auth\/me|authApi/);
    expect(code).toMatch(/\bapi\.postBlob\(/);
  });
});

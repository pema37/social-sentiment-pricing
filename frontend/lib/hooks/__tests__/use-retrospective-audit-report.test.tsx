// frontend/lib/hooks/__tests__/use-retrospective-audit-report.test.tsx
//
// BUG-054: the audit page's two actions, moved out of app/(dashboard)/analytics/audit/page.tsx
// into lib/hooks/use-retrospective-audit-report.ts:
//  - useEmailAuditPdf e-mails the audit PDF (POST /api/v1/audit/retrospective/email);
//  - useExportAuditPdf downloads it (POST /api/v1/audit/retrospective/pdf) as
//    pricing-audit-<days>d.pdf.
// They keep what the page did: the e-mail modal shows the error message itself, and a failed
// export is logged, not toasted.
//
// Mocks the shared client's api.post and the global fetch: the PDF goes through the real
// api.postBlob, whose answer is bytes (see lib/api/__tests__/retrospective-audit-report.test.ts).

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { renderHook, act } from '@testing-library/react';

const mockApi = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock('@/lib/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api/client')>();
  return { ...actual, api: { ...actual.api, ...mockApi } };
});

import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { removeAllTokens } from '@/lib/auth/token';
import type { AuditEmailRequest } from '@/lib/api/retrospective-audit-report';
import { useEmailAuditPdf, useExportAuditPdf } from '@/lib/hooks/use-retrospective-audit-report';

const PDF_URL = 'https://api.example.test/api/v1/audit/retrospective/pdf';
const PDF_BYTES = '%PDF-1.4\n% retrospective audit\n%%EOF\n';
const BLOB_URL = 'blob:https://app.example.test/3f1c2d4e';

function pdfAnswer(): Response {
  return new Response(PDF_BYTES, { status: 200, headers: { 'Content-Type': 'application/pdf' } });
}

function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** A promise settled by the test, to look at the hook while the request runs. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
  mockApi.post.mockReset();
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'https://api.example.test');
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  removeAllTokens(); // a refresh leaves its access token in memory
});

// ─────────────────────────────────────────────────────────────────────────────
// useEmailAuditPdf
// ─────────────────────────────────────────────────────────────────────────────

describe('useEmailAuditPdf', () => {
  const REQUEST: AuditEmailRequest = {
    to_email: 'prospect@store.com',
    lookback_days: 90,
    store_name: 'Acme Outdoors',
  };

  it('starts idle', () => {
    const { result } = renderHook(() => useEmailAuditPdf());

    expect(result.current).toMatchObject({ loading: false, sent: false, error: null });
  });

  it('sends the e-mail through the shared client and is loading until it is sent', async () => {
    const answer = deferred<unknown>();
    mockApi.post.mockReturnValueOnce(answer.promise);
    const { result } = renderHook(() => useEmailAuditPdf());

    let sending!: Promise<void>;
    act(() => {
      sending = result.current.sendEmail(REQUEST);
    });

    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/audit/retrospective/email', REQUEST);
    expect(result.current).toMatchObject({ loading: true, sent: false, error: null });

    await act(async () => {
      answer.resolve({ success: true, message: 'Audit sent to prospect@store.com' });
      await sending;
    });

    expect(result.current).toMatchObject({ loading: false, sent: true, error: null });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("shows the backend's message when the e-mail cannot be sent", async () => {
    mockApi.post.mockRejectedValueOnce(
      new ApiError(502, 'Failed to send email: SendGrid quota exceeded', ErrorCodes.SERVER_ERROR)
    );
    const { result } = renderHook(() => useEmailAuditPdf());

    await act(() => result.current.sendEmail(REQUEST));

    expect(result.current).toMatchObject({
      loading: false,
      sent: false,
      error: 'Failed to send email: SendGrid quota exceeded',
    });
  });

  it('falls back to a generic message when the failure is not an Error', async () => {
    mockApi.post.mockRejectedValueOnce('offline');
    const { result } = renderHook(() => useEmailAuditPdf());

    await act(() => result.current.sendEmail(REQUEST));

    expect(result.current).toMatchObject({ loading: false, sent: false, error: 'Failed to send email' });
  });

  it('a new attempt clears the last error, and reset clears what was sent', async () => {
    mockApi.post.mockRejectedValueOnce(
      new ApiError(422, 'No products with competitor data to audit.', ErrorCodes.VALIDATION_ERROR)
    );
    const { result } = renderHook(() => useEmailAuditPdf());
    await act(() => result.current.sendEmail(REQUEST));
    expect(result.current.error).toBe('No products with competitor data to audit.');

    const answer = deferred<unknown>();
    mockApi.post.mockReturnValueOnce(answer.promise);
    let sending!: Promise<void>;
    act(() => {
      sending = result.current.sendEmail(REQUEST);
    });
    expect(result.current).toMatchObject({ loading: true, sent: false, error: null });

    await act(async () => {
      answer.resolve({ success: true, message: 'Audit sent to prospect@store.com' });
      await sending;
    });
    expect(result.current.sent).toBe(true);

    act(() => result.current.reset());
    expect(result.current).toMatchObject({ loading: false, sent: false, error: null });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// useExportAuditPdf
// ─────────────────────────────────────────────────────────────────────────────

describe('useExportAuditPdf', () => {
  /** Stands in for the browser's download: the object URL and the anchor clicked. */
  function captureDownload() {
    const createObjectURL = vi.spyOn(URL, 'createObjectURL').mockReturnValue(BLOB_URL);
    const revokeObjectURL = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
    const clicked: { href: string; download: string }[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement
    ) {
      clicked.push({ href: this.href, download: this.download });
    });
    return { createObjectURL, revokeObjectURL, clicked };
  }

  it('downloads the PDF as pricing-audit-<days>d.pdf', async () => {
    const download = captureDownload();
    fetchMock.mockResolvedValueOnce(pdfAnswer());
    const { result } = renderHook(() => useExportAuditPdf());

    await act(() => result.current.exportPdf(30));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(PDF_URL);
    expect(fetchMock.mock.calls[0][1]?.body).toBe(JSON.stringify({ lookback_days: 30 }));

    expect(download.createObjectURL).toHaveBeenCalledTimes(1);
    const file = download.createObjectURL.mock.calls[0][0] as Blob;
    expect(await file.text()).toBe(PDF_BYTES);
    expect(download.clicked).toEqual([{ href: BLOB_URL, download: 'pricing-audit-30d.pdf' }]);
    expect(download.revokeObjectURL).toHaveBeenCalledWith(BLOB_URL);
    expect(result.current.loading).toBe(false);
  });

  it('is loading while the PDF is generated', async () => {
    captureDownload();
    const answer = deferred<Response>();
    fetchMock.mockReturnValueOnce(answer.promise);
    const { result } = renderHook(() => useExportAuditPdf());
    expect(result.current.loading).toBe(false);

    let exporting!: Promise<void>;
    act(() => {
      exporting = result.current.exportPdf(90);
    });
    expect(result.current.loading).toBe(true);

    await act(async () => {
      answer.resolve(pdfAnswer());
      await exporting;
    });
    expect(result.current.loading).toBe(false);
  });

  it('logs a failed export and downloads nothing', async () => {
    const download = captureDownload();
    const logged = vi.spyOn(console, 'error').mockImplementation(() => {});
    fetchMock.mockResolvedValueOnce(jsonAnswer(500, { detail: 'PDF generation failed' }));
    const { result } = renderHook(() => useExportAuditPdf());

    await act(() => result.current.exportPdf(90));

    expect(logged).toHaveBeenCalledTimes(1);
    expect(logged.mock.calls[0][0]).toBe('PDF export failed:');
    expect(logged.mock.calls[0][1]).toBeInstanceOf(ApiError);
    expect(logged.mock.calls[0][1]).toMatchObject({ status: 500, message: 'PDF generation failed' });
    expect(download.createObjectURL).not.toHaveBeenCalled();
    expect(download.clicked).toEqual([]);
    expect(result.current.loading).toBe(false);
  });

  it('refreshes an expired session through the shared client, then downloads', async () => {
    const download = captureDownload();
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(jsonAnswer(200, { access_token: 'fresh-token', token_type: 'bearer' }))
      .mockResolvedValueOnce(pdfAnswer());
    const { result } = renderHook(() => useExportAuditPdf());

    await act(() => result.current.exportPdf(90));

    expect(fetchMock.mock.calls.map(([input, init]) => `${init?.method} ${String(input)}`)).toEqual([
      `POST ${PDF_URL}`,
      'POST https://api.example.test/api/v1/auth/refresh',
      `POST ${PDF_URL}`,
    ]);
    expect(download.clicked).toEqual([{ href: BLOB_URL, download: 'pricing-audit-90d.pdf' }]);
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// Browser storage. BUG-054 was filed because the page sent a token it read from localStorage;
// the requests themselves are checked in lib/api/__tests__/retrospective-audit-report.test.ts.
// ─────────────────────────────────────────────────────────────────────────────

describe('use-retrospective-audit-report and browser storage', () => {
  it('its source never names localStorage or sessionStorage', () => {
    const source = readFileSync(
      resolve(dirname(fileURLToPath(import.meta.url)), '../use-retrospective-audit-report.ts'),
      'utf8'
    );

    expect(source).not.toMatch(/localStorage|sessionStorage/);
  });
});

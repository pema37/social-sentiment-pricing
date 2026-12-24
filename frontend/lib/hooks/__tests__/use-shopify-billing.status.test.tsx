// frontend/lib/hooks/__tests__/use-shopify-billing.status.test.tsx
//
// R9-F (BUG-507 follow-up): GET /integrations/shopify/billing/status answers 400 with a fixed text
// asking to reconnect the store when its stored token cannot be used (or its integration is in
// ERROR). The app's default retry rule (app/providers.tsx shouldRetry) asks a 400 twice more, and
// the same answer came back each time. The status query no longer retries a 4xx answer (it still
// retries a 5xx or no answer up to twice), and billingStatusProblem gives the page the API's text
// and whether the way out is a reconnect.
//
// The real hook, API function and client run; msw answers like the backend.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { ApiError } from '@/lib/api/client';
import { billingStatusProblem, retryBillingStatus, useShopifyBillingStatus } from '@/lib/hooks/use-shopify-billing';

const API = 'http://localhost:8000';
const STATUS_PATH = '/api/v1/integrations/shopify/billing/status';
const RECONNECT =
  "ActualPrice can no longer use your Shopify store's connection, so your subscription could not be " +
  'checked or changed. Reconnect your store in Settings → Integrations, then try again.';

let statusRequests = 0;

function statusAnswers(answer: () => Response) {
  server.use(
    http.get(`${API}${STATUS_PATH}`, () => {
      statusRequests += 1;
      return answer();
    }),
  );
}

/** A client that retries like the app's default rule would (up to 2 retries), without waiting. */
function renderStatusHook() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: 2, retryDelay: 0, gcTime: 0 } },
  });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return renderHook(() => useShopifyBillingStatus('demo.myshopify.com'), { wrapper: Wrapper });
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  statusRequests = 0;
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('retryBillingStatus', () => {
  it.each([400, 401, 403, 404, 409, 422, 429])('does not retry a %s answer', (status) => {
    expect(retryBillingStatus(0, new ApiError(status, 'no'))).toBe(false);
  });

  it.each([500, 502, 503, 504])('retries a %s answer up to twice', (status) => {
    const error = new ApiError(status, 'Server error. Please try again later.');
    expect(retryBillingStatus(0, error)).toBe(true);
    expect(retryBillingStatus(1, error)).toBe(true);
    expect(retryBillingStatus(2, error)).toBe(false);
  });

  it('retries no answer at all (a network failure) up to twice', () => {
    expect(retryBillingStatus(0, new ApiError(0, 'Unable to connect to the server'))).toBe(true);
    expect(retryBillingStatus(1, new TypeError('Failed to fetch'))).toBe(true);
    expect(retryBillingStatus(2, new TypeError('Failed to fetch'))).toBe(false);
  });
});

describe('billingStatusProblem', () => {
  it('is null without an error', () => {
    expect(billingStatusProblem(null)).toBeNull();
    expect(billingStatusProblem(undefined)).toBeNull();
  });

  it("gives a 400's text and asks for a reconnect", () => {
    expect(billingStatusProblem(new ApiError(400, RECONNECT))).toEqual({ message: RECONNECT, needsReconnect: true });
  });

  it('does not ask for a reconnect after a server error or no answer', () => {
    expect(billingStatusProblem(new ApiError(500, 'Server error. Please try again later.'))).toEqual({
      message: 'Server error. Please try again later.',
      needsReconnect: false,
    });
    expect(billingStatusProblem(new ApiError(0, 'Unable to connect to the server'))?.needsReconnect).toBe(false);
  });
});

describe('useShopifyBillingStatus over the wire', () => {
  it('asks once when the API answers 400, and the error carries the API text', async () => {
    statusAnswers(() => HttpResponse.json({ detail: RECONNECT }, { status: 400 }));

    const { result } = renderStatusHook();

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(statusRequests).toBe(1);
    expect(billingStatusProblem(result.current.error)).toEqual({ message: RECONNECT, needsReconnect: true });
  });

  it('reads the text from the deployed backend body too ({detail, error})', async () => {
    statusAnswers(() => HttpResponse.json({ detail: RECONNECT, error: RECONNECT }, { status: 400 }));

    const { result } = renderStatusHook();

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(statusRequests).toBe(1);
    expect(billingStatusProblem(result.current.error)?.message).toBe(RECONNECT);
  });

  it('still retries a 500 twice before it gives up', async () => {
    statusAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));

    const { result } = renderStatusHook();

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(statusRequests).toBe(3);
    expect(billingStatusProblem(result.current.error)?.needsReconnect).toBe(false);
  });

  it('sends the shop and gives the status when the API answers 200', async () => {
    let shopParam: string | null = null;
    server.use(
      http.get(`${API}${STATUS_PATH}`, ({ request }) => {
        shopParam = new URL(request.url).searchParams.get('shop_domain');
        return HttpResponse.json({ has_active_subscription: false, tier: null });
      }),
    );

    const { result } = renderStatusHook();

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(shopParam).toBe('demo.myshopify.com');
    expect(billingStatusProblem(result.current.error)).toBeNull();
  });
});

// frontend/lib/hooks/__tests__/use-pricing-failed-decision.test.tsx

/**
 * What a failed approve, reject or apply does to the recommendations on screen (fe-c, 2026-12-23).
 *
 * Refused by the server, the recommendation may not be pending any more (applied elsewhere,
 * expired): the recommendations are asked for again. Without an answer nothing says that it
 * changed, and they must not be: that request would fail too.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { configure, renderHook, waitFor, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { server } from '@/lib/testing';
import {
  useApplyRecommendation,
  useApproveRecommendation,
  useRecommendations,
  useRejectRecommendation,
} from '@/lib/hooks/use-pricing';
import { toast } from '@/lib/hooks/use-toast';

const API = 'http://localhost:8000';

// The first answer of a file takes longer than the default second on a busy machine.
configure({ asyncUtilTimeout: 10_000 });

/** How often the recommendations were asked for. */
let asked: number;

function useScreen() {
  return {
    recommendations: useRecommendations({ status: 'pending' }),
    approve: useApproveRecommendation(),
    reject: useRejectRecommendation(),
    apply: useApplyRecommendation(),
  };
}

const DECISIONS: [name: string, decide: (screen: ReturnType<typeof useScreen>) => Promise<unknown>][] = [
  ['approve', ({ approve }) => approve.mutateAsync({ id: 'rec-1' })],
  ['reject', ({ reject }) => reject.mutateAsync({ id: 'rec-1', data: { reason: 'Too high for us.' } })],
  ['apply', ({ apply }) => apply.mutateAsync('rec-1')],
];

/** A screen that has its recommendations. */
async function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { result } = renderHook(useScreen, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await waitFor(() => expect(result.current.recommendations.isSuccess).toBe(true));
  expect(asked).toBe(1);
  return { client, result };
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  vi.spyOn(toast, 'error').mockImplementation(() => {});
  asked = 0;
  server.use(
    http.get(`${API}/api/v1/pricing/recommendations`, () => {
      asked += 1;
      return HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20, total_pages: 0 });
    })
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe.each(DECISIONS)('a failed %s', (name, decide) => {
  it('asks for the recommendations again when the server refused it', async () => {
    const message = 'This recommendation cannot be modified in its current state';
    server.use(
      http.post(`${API}/api/v1/pricing/recommendations/rec-1/${name}`, () => {
        const detail = { message, error_code: 'INVALID_STATUS' };
        return HttpResponse.json({ detail, error: detail, status_code: 409 }, { status: 409 });
      })
    );
    const { result } = await setup();

    await act(() => expect(decide(result.current)).rejects.toThrow(message));

    await waitFor(() => expect(asked).toBe(2));
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ message }));
  });

  it('leaves them as they are when no answer came', async () => {
    server.use(http.post(`${API}/api/v1/pricing/recommendations/rec-1/${name}`, () => HttpResponse.error()));
    const { client, result } = await setup();

    await act(() => expect(decide(result.current)).rejects.toThrow('Unable to connect to server'));

    expect(client.isFetching()).toBe(0);
    expect(asked).toBe(1);
    expect(toast.error).toHaveBeenCalledOnce();
  });
});

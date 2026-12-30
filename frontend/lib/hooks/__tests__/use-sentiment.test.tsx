// frontend/lib/hooks/__tests__/use-sentiment.test.tsx

/**
 * The sentiment page's breakdown counts a product's analyses (BUG-1121), so an analysis of that
 * product has to refresh the counts.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { useAnalyzeSentiment, useSentimentSummary } from '@/lib/hooks/use-sentiment';

const API = 'http://localhost:8000';

/** The positive analyses the backend holds, by product, and how often each summary was asked for. */
let positive: Record<string, number>;
let asked: Record<string, number>;

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  positive = { 'p-1': 0, 'p-2': 2 };
  asked = { 'p-1': 0, 'p-2': 0 };
  server.use(
    http.get(`${API}/api/v1/sentiment/product/:id/summary`, ({ params }) => {
      const id = String(params.id);
      asked[id] += 1;
      return positive[id] === 0
        ? HttpResponse.json({ detail: 'No sentiment data found' }, { status: 404 })
        : HttpResponse.json({ product_id: id, positive_count: positive[id], neutral_count: 0, negative_count: 0 });
    }),
    http.post(`${API}/api/v1/sentiment/analyze/:id`, ({ params }) => {
      positive[String(params.id)] += 1;
      return HttpResponse.json({ sentiment_score: 0.8, sentiment_label: 'very_positive', confidence: 0.9 });
    })
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('useSentimentSummary', () => {
  it('counts an analysis of its product, and asks no more about another one', async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => ({ mug: useSentimentSummary('p-1'), cup: useSentimentSummary('p-2'), analyze: useAnalyzeSentiment() }),
      { wrapper }
    );
    await waitFor(() => expect(result.current.mug.isSuccess && result.current.cup.isSuccess).toBe(true));
    expect(result.current.mug.data).toBeNull();

    await act(() => result.current.analyze.mutateAsync({ product_id: 'p-1', content: 'Love it' }));

    await waitFor(() => expect(result.current.mug.data?.positive_count).toBe(1));
    expect(asked).toEqual({ 'p-1': 2, 'p-2': 1 });
  });

  it('asks nothing without a product', () => {
    const queryClient = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useSentimentSummary(null), { wrapper });

    expect(result.current.fetchStatus).toBe('idle');
  });
});

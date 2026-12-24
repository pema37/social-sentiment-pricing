// frontend/lib/hooks/__tests__/use-price-suggestion.test.tsx

/**
 * Review B3 / C7 (fe-b, 2026-12-21): usePriceSuggestion asked with use_ai=true unless told
 * otherwise, while the backend's default is false. Every product-page view therefore made a
 * model call, and the route replaced the pricing engine's reasoning (which cites the
 * competitor prices) with a model text that was given no competitor data. Decided: the hook's
 * default follows the backend's (no AI). A caller that wants the AI explanation still asks for
 * it explicitly; no screen does today.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { server } from '@/lib/testing';
import { productsApi } from '@/lib/api';
import { productKeys } from '@/lib/api/query-keys';
import { usePriceSuggestion } from '@/lib/hooks/use-products';

const API = 'http://localhost:8000';

let requests: URL[];

function serveSuggestion() {
  server.use(
    http.get(`${API}/api/v1/products/:id/price-suggestion`, ({ request, params }) => {
      const url = new URL(request.url);
      requests.push(url);
      return HttpResponse.json({
        product_id: String(params.id),
        current_price: '20.00',
        suggested_price: '19.59',
        change_percent: '-2.05',
        reasoning: 'Engine reasoning.',
        confidence: '0.65',
        factors: { sentiment_score: '0', mention_volume: 0 },
      });
    })
  );
}

function setup() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return { queryClient, wrapper };
}

describe('usePriceSuggestion', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    requests = [];
    serveSuggestion();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('asks without the AI explanation by default, as the backend does', async () => {
    const { queryClient, wrapper } = setup();
    const { result } = renderHook(() => usePriceSuggestion('p-1'), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(requests).toHaveLength(1);
    expect(requests[0].pathname).toBe('/api/v1/products/p-1/price-suggestion');
    expect(requests[0].searchParams.get('use_ai')).toBe('false');
    expect(result.current.data?.reasoning).toBe('Engine reasoning.');
    // Cached under the product's suggestion key, so the invalidations by prefix still reach it.
    expect(queryClient.getQueryCache().findAll({ queryKey: productKeys.priceSuggestion('p-1') })).toHaveLength(1);
  });

  it('asks for the AI explanation only when the caller says so', async () => {
    const { wrapper } = setup();
    const { result } = renderHook(() => usePriceSuggestion('p-1', true), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(requests).toHaveLength(1);
    expect(requests[0].searchParams.get('use_ai')).toBe('true');
  });

  it('asks for nothing without a product', () => {
    const { wrapper } = setup();
    const { result } = renderHook(() => usePriceSuggestion(null), { wrapper });

    expect(result.current.fetchStatus).toBe('idle');
    expect(requests).toHaveLength(0);
  });
});

describe('productsApi.getSuggestion', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    requests = [];
    serveSuggestion();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('asks without the AI explanation unless told otherwise', async () => {
    await productsApi.getSuggestion('p-1');
    await productsApi.getSuggestion('p-1', true);

    expect(requests.map((url) => url.searchParams.get('use_ai'))).toEqual(['false', 'true']);
  });
});

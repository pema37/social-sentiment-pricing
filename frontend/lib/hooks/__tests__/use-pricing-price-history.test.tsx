// frontend/lib/hooks/__tests__/use-pricing-price-history.test.tsx

/**
 * BUG-540 (fe-b, 2026-12-21): approving a recommendation whose price is applied did not refresh
 * the product page's Price History card. useApproveRecommendation invalidated
 * productKeys.priceHistory(product_id), which ends in `undefined` (no params) and so does not
 * match the card's ['products', 'price-history', id, { limit: 10 }]. All three hooks that change
 * a price now invalidate productKeys.priceHistoryAll(id), the prefix of every history query of
 * that product, whatever its params.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { server } from '@/lib/testing';

const mockToast = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
}));

vi.mock('@/lib/hooks/use-toast', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/hooks/use-toast')>()),
  toast: mockToast,
}));

import { productKeys } from '@/lib/api/query-keys';
import { useApplyRecommendation, useApproveRecommendation } from '@/lib/hooks/use-pricing';
import { usePriceHistory } from '@/lib/hooks/use-products';

const API = 'http://localhost:8000';

/** A recommendation as the approve and apply routes answer it. */
const recommendation = (status: string) => ({
  id: 'r-1',
  product_id: 'p-1',
  status,
  current_price: '24.99',
  recommended_price: '29.99',
});

let historyGets: Record<string, number>;

function serveHistory() {
  server.use(
    http.get(`${API}/api/v1/products/:id/price-history`, ({ params }) => {
      const id = String(params.id);
      historyGets[id] = (historyGets[id] ?? 0) + 1;
      return HttpResponse.json([]);
    })
  );
}

function setup() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  // The product page's Price History card asks for { limit: 10 }; another product's card is open too.
  const view = renderHook(
    () => ({
      history: usePriceHistory('p-1', { limit: 10 }),
      lastMonth: usePriceHistory('p-1', { days: 30 }),
      otherProduct: usePriceHistory('p-2', { limit: 10 }),
      approve: useApproveRecommendation(),
      apply: useApplyRecommendation(),
    }),
    { wrapper }
  );
  return { queryClient, view };
}

async function loaded(view: ReturnType<typeof setup>['view']) {
  await waitFor(() => {
    expect(view.result.current.history.isSuccess).toBe(true);
    expect(view.result.current.lastMonth.isSuccess).toBe(true);
    expect(view.result.current.otherProduct.isSuccess).toBe(true);
  });
  expect(historyGets).toEqual({ 'p-1': 2, 'p-2': 1 });
}

describe('price history after a pricing decision', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    historyGets = {};
    Object.values(mockToast).forEach((show) => show.mockReset());
    serveHistory();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("refetches the product's history queries with params after an approval that applies the price", async () => {
    server.use(
      http.post(`${API}/api/v1/pricing/recommendations/r-1/approve`, () =>
        HttpResponse.json(recommendation('applied'))
      )
    );
    const { view } = setup();
    await loaded(view);

    await act(async () => {
      await view.result.current.approve.mutateAsync({ id: 'r-1' });
    });

    // Both of p-1's history queries ({ limit: 10 } and { days: 30 }) are fetched again.
    await waitFor(() => expect(historyGets['p-1']).toBe(4));
    expect(historyGets['p-2']).toBe(1);
    expect(mockToast.success).toHaveBeenCalledWith({
      title: 'Price updated!',
      message: 'The new price has been applied to your store',
    });
  });

  // Approve and Apply live on the pricing pages: the product page's history is cached and fresh
  // (staleTime 60 s), not mounted, when the merchant decides. It has to be fetched again when the
  // product page opens next, not served from the cache.
  it.each([
    ['an approval that applies the price', 'approve'],
    ['an apply', 'apply'],
  ] as const)('fetches the cached history again when the product page reopens after %s', async (_label, action) => {
    server.use(
      http.post(`${API}/api/v1/pricing/recommendations/r-1/${action}`, () =>
        HttpResponse.json(recommendation('applied'))
      )
    );
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );

    const productPage = renderHook(() => usePriceHistory('p-1', { limit: 10 }), { wrapper });
    await waitFor(() => expect(productPage.result.current.isSuccess).toBe(true));
    productPage.unmount();
    expect(historyGets['p-1']).toBe(1);

    const pricingPage = renderHook(() => ({ approve: useApproveRecommendation(), apply: useApplyRecommendation() }), {
      wrapper,
    });
    await act(async () => {
      if (action === 'approve') await pricingPage.result.current.approve.mutateAsync({ id: 'r-1' });
      else await pricingPage.result.current.apply.mutateAsync('r-1');
    });
    pricingPage.unmount();
    expect(historyGets['p-1']).toBe(1);

    const reopened = renderHook(() => usePriceHistory('p-1', { limit: 10 }), { wrapper });
    await waitFor(() => expect(historyGets['p-1']).toBe(2));
    await waitFor(() => expect(reopened.result.current.isFetching).toBe(false));
  });
});

describe('productKeys.priceHistoryAll', () => {
  it("is the prefix of every price-history key of the product, and of no other product's", () => {
    const all = productKeys.priceHistoryAll('p-1');
    for (const key of [
      productKeys.priceHistory('p-1'),
      productKeys.priceHistory('p-1', { limit: 10 }),
      productKeys.priceHistory('p-1', { days: 30, limit: 5 }),
    ]) {
      expect(key.slice(0, all.length)).toEqual([...all]);
    }
    expect(productKeys.priceHistory('p-2', { limit: 10 }).slice(0, all.length)).not.toEqual([...all]);
  });

  it('leaves the keys of the history queries as they were', () => {
    expect(productKeys.priceHistory('p-1', { limit: 10 })).toEqual(['products', 'price-history', 'p-1', { limit: 10 }]);
    expect(productKeys.priceHistoryAll('p-1')).toEqual(['products', 'price-history', 'p-1']);
  });
});

// frontend/lib/hooks/__tests__/use-price-suggestion-refresh.test.tsx

/**
 * The price suggestion after a change of what it is worked out from (fe-b, 2026-12-23).
 *
 * usePriceSuggestion keeps a suggestion for 5 minutes. The pricing engine works it out from the
 * product's current and base price, its min and max price and its sentiment multiplier, so the
 * hooks that change one of those have to mark it stale. Two did not, and the product page went on
 * showing the old suggestion:
 *   - useApproveRecommendation, after an approval that applies its price (the page showed a
 *     suggestion for the old price next to the new price);
 *   - useUpdateProduct, after the edit form changed the limits (the page suggested a price below
 *     the new minimum, with Apply under it, and PATCH /products/{id} does not check the limits).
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

import { useApproveRecommendation } from '@/lib/hooks/use-pricing';
import { usePriceSuggestion, useUpdateProduct } from '@/lib/hooks/use-products';

const API = 'http://localhost:8000';

/** What the backend holds for p-1. */
let product: { current_price: string; min_price: string };
let suggestionGets: Record<string, number>;

function serveBackend() {
  server.use(
    http.get(`${API}/api/v1/products/:id/price-suggestion`, ({ params }) => {
      const id = String(params.id);
      suggestionGets[id] = (suggestionGets[id] ?? 0) + 1;
      return HttpResponse.json({
        product_id: id,
        current_price: product.current_price,
        // The engine would suggest 19.59, and keeps to the product's limits.
        suggested_price: Math.max(19.59, Number(product.min_price)).toFixed(2),
        change_percent: '-2.05',
        reasoning: 'Engine reasoning.',
        confidence: '0.65',
        factors: { sentiment_score: '0', mention_volume: 0 },
      });
    }),
    http.post(`${API}/api/v1/pricing/recommendations/r-1/approve`, () => {
      product.current_price = '25.00';
      return HttpResponse.json({
        id: 'r-1',
        product_id: 'p-1',
        status: 'applied',
        current_price: '20.00',
        recommended_price: '25.00',
      });
    }),
    http.patch(`${API}/api/v1/products/p-1`, async ({ request }) => {
      Object.assign(product, await request.json());
      return HttpResponse.json({ id: 'p-1', ...product });
    })
  );
}

type Actions = {
  approve: ReturnType<typeof useApproveRecommendation>;
  edit: ReturnType<typeof useUpdateProduct>;
};

describe('the price suggestion after a change of what it is worked out from', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    product = { current_price: '20.00', min_price: '10.00' };
    suggestionGets = {};
    Object.values(mockToast).forEach((show) => show.mockReset());
    serveBackend();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  // Approving and editing happen on other pages: the product page's suggestion is cached and
  // fresh, not mounted. It has to be asked for again when the product page opens next.
  it.each([
    [
      'an approval that applies its price',
      ({ approve }: Actions) => approve.mutateAsync({ id: 'r-1' }),
      { current_price: '25.00', suggested_price: '19.59' },
    ],
    [
      'an edit of its price limits',
      ({ edit }: Actions) => edit.mutateAsync({ id: 'p-1', data: { min_price: '22.00' } }),
      { current_price: '20.00', suggested_price: '22.00' },
    ],
  ])('is asked for again when the product page reopens after %s', async (_label, change, expected) => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const openSuggestions = () =>
      renderHook(() => ({ changed: usePriceSuggestion('p-1'), other: usePriceSuggestion('p-2') }), { wrapper });

    const productPages = openSuggestions();
    await waitFor(() => {
      expect(productPages.result.current.changed.isSuccess).toBe(true);
      expect(productPages.result.current.other.isSuccess).toBe(true);
    });
    expect(productPages.result.current.changed.data).toMatchObject({ current_price: '20.00', suggested_price: '19.59' });
    productPages.unmount();
    expect(suggestionGets).toEqual({ 'p-1': 1, 'p-2': 1 });

    const otherPage = renderHook(() => ({ approve: useApproveRecommendation(), edit: useUpdateProduct() }), { wrapper });
    await act(async () => {
      await change(otherPage.result.current);
    });
    otherPage.unmount();

    const reopened = openSuggestions();
    await waitFor(() => expect(suggestionGets['p-1']).toBe(2));
    await waitFor(() => expect(reopened.result.current.changed.data).toMatchObject(expected));
    // Another product's suggestion is still good, and is not asked for again.
    expect(suggestionGets['p-2']).toBe(1);
  });
});

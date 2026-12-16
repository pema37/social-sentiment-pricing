// frontend/lib/hooks/__tests__/use-apply-price-suggestion.test.tsx

/**
 * useApplyPriceSuggestion: "Apply Suggested Price" on a product (PATCH /api/v1/products/{id}
 * with the new current_price).
 *
 * audit-v-1 (frontend part):
 *   - a price that was applied is a new row of the product's price history, but the history
 *     was not refetched: the Price History card (its query asks for { limit: 10 }) kept the old
 *     rows until it went stale;
 *   - the backend refuses a new price for a product whose price comes from a connected store
 *     (409, the errors area's STORE_MANAGED_PRICE_MESSAGE): its message is what the merchant
 *     sees, not a generic text.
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
import { useApplyPriceSuggestion } from '@/lib/hooks/use-products';

const API = 'http://localhost:8000';
const STORE_MANAGED_PRICE_MESSAGE =
  "This product's price comes from your store. Change the price in your store; " +
  'ActualPrice picks it up at the next sync.';

function setup() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } },
  });
  // What the product page holds: the Price History card's query, and another product's
  queryClient.setQueryData(productKeys.priceHistory('p-1', { limit: 10 }), [{ id: 'ph-1', new_price: '24.99' }]);
  queryClient.setQueryData(productKeys.priceHistory('p-1'), [{ id: 'ph-1', new_price: '24.99' }]);
  queryClient.setQueryData(productKeys.priceHistory('p-2', { limit: 10 }), [{ id: 'ph-9', new_price: '9.99' }]);
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(() => useApplyPriceSuggestion(), { wrapper });
  return { queryClient, result };
}

const isInvalidated = (queryClient: QueryClient, key: readonly unknown[]) =>
  queryClient.getQueryState(key)?.isInvalidated ?? false;

describe('useApplyPriceSuggestion', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    Object.values(mockToast).forEach((show) => show.mockReset());
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("refetches the product's price history once the price is applied, whatever its query asked for", async () => {
    server.use(
      http.patch(`${API}/api/v1/products/p-1`, () => HttpResponse.json({ id: 'p-1', current_price: '29.99' }))
    );
    const { queryClient, result } = setup();

    await act(async () => {
      await result.current.mutateAsync({ id: 'p-1', price: 29.99 });
    });

    expect(isInvalidated(queryClient, productKeys.priceHistory('p-1', { limit: 10 }))).toBe(true);
    expect(isInvalidated(queryClient, productKeys.priceHistory('p-1'))).toBe(true);
    expect(isInvalidated(queryClient, productKeys.priceHistory('p-2', { limit: 10 }))).toBe(false);
    expect(mockToast.success).toHaveBeenCalledWith({
      title: 'Price updated',
      message: 'Price has been updated to $29.99',
    });
  });

  it("shows the backend's message when the price comes from the store (409)", async () => {
    server.use(
      http.patch(`${API}/api/v1/products/p-1`, () =>
        HttpResponse.json(
          {
            detail: STORE_MANAGED_PRICE_MESSAGE,
            error: STORE_MANAGED_PRICE_MESSAGE,
            status_code: 409,
            correlation_id: 'c-1',
          },
          { status: 409 }
        )
      )
    );
    const { queryClient, result } = setup();

    act(() => {
      result.current.mutate({ id: 'p-1', price: 29.99 });
    });

    await waitFor(() => expect(mockToast.error).toHaveBeenCalled());
    expect(mockToast.error).toHaveBeenCalledWith({ title: 'Failed to apply price', message: STORE_MANAGED_PRICE_MESSAGE });
    expect(mockToast.success).not.toHaveBeenCalled();
    expect(isInvalidated(queryClient, productKeys.priceHistory('p-1', { limit: 10 }))).toBe(false);
  });
});

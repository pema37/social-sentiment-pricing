// frontend/lib/hooks/__tests__/use-price-suggestion-inputs.test.tsx

/**
 * A change of the competitors or the sentiment a price suggestion is worked out from (2026-12-23).
 *
 * usePriceSuggestion keeps a suggestion for 5 minutes. After a fetched, changed or removed
 * competitor price, the product page and the products list went on showing the suggestion for the
 * old one, with Apply under it.
 * BUG-520 (2026-12-30): the merchant's minimum margin is one of the inputs too.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';

const mockApi = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() }));

vi.mock('@/lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/client')>()),
  api: mockApi,
  apiClient: mockApi.post,
}));

import { productKeys } from '@/lib/api/query-keys';
import {
  useDeleteCompetitor,
  useDeleteCompetitorProduct,
  useScrapeCompetitorPrice,
  useUpdateCompetitorProduct,
} from '@/lib/hooks/use-competitors';
import { useUpdatePricingSettings } from '@/lib/hooks/use-pricing';
import { useAnalyzeSentiment } from '@/lib/hooks/use-sentiment';

let queryClient: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);
const staleSuggestions = () =>
  ['p-1', 'p-2'].filter((id) => queryClient.getQueryState(productKeys.priceSuggestion(id))?.isInvalidated);

beforeEach(() => {
  vi.clearAllMocks();
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  for (const id of ['p-1', 'p-2']) queryClient.setQueryData(productKeys.priceSuggestion(id), {});
});

/** Each hook with one change to make: useChange() -> make it. */
function useFetchPrice() {
  const { mutateAsync } = useScrapeCompetitorPrice();
  return () => mutateAsync('cp-1');
}

function useUnlink() {
  const { mutateAsync } = useDeleteCompetitorProduct();
  return () => mutateAsync('cp-1');
}

function useChangePrice() {
  const { mutateAsync } = useUpdateCompetitorProduct();
  return () => mutateAsync({ id: 'cp-1', data: { current_price: '18.00' } });
}

function useDelete() {
  const { mutateAsync } = useDeleteCompetitor();
  return () => mutateAsync('c-1');
}

function useAnalyze() {
  const { mutateAsync } = useAnalyzeSentiment();
  return () => mutateAsync({ product_id: 'p-1', content: 'Great serum' });
}

function useSaveSettings() {
  const { mutateAsync } = useUpdatePricingSettings();
  return () => mutateAsync({ min_margin_percent: 25 });
}

const COMPETITOR_CHANGES = [
  ['fetching a competitor price', useFetchPrice],
  ['unlinking a competitor product', useUnlink],
  ['changing a competitor price', useChangePrice],
  ['deleting a competitor', useDelete],
] as const;

async function make(useChange: () => () => Promise<unknown>) {
  const { result } = renderHook(useChange, { wrapper });
  await act(() => result.current());
}

describe('the price suggestions', () => {
  // These hooks do not know which products the competitor is linked to.
  it.each(COMPETITOR_CHANGES)('are asked for again after %s', async (_what, change) => {
    for (const method of [mockApi.post, mockApi.patch, mockApi.delete]) method.mockResolvedValue({ id: 'cp-1' });

    await make(change);

    expect(staleSuggestions()).toEqual(['p-1', 'p-2']);
  });

  it('are asked for again after the pricing settings were saved', async () => {
    mockApi.patch.mockResolvedValue({ min_margin_percent: '25.00' });

    await make(useSaveSettings);

    expect(staleSuggestions()).toEqual(['p-1', 'p-2']);
  });

  it('are asked for again after an analysis, for the product it was made for', async () => {
    mockApi.post.mockResolvedValue({ id: 's-1' });

    await make(useAnalyze);

    expect(staleSuggestions()).toEqual(['p-1']);
  });

  it.each([
    ...COMPETITOR_CHANGES,
    ['an analysis', useAnalyze] as const,
    ['saving the settings', useSaveSettings] as const,
  ])('stay after %s that failed', async (_what, change) => {
    for (const method of [mockApi.post, mockApi.patch, mockApi.delete]) method.mockRejectedValue(new Error('refused'));

    await expect(make(change)).rejects.toThrow('refused');

    expect(staleSuggestions()).toEqual([]);
  });
});

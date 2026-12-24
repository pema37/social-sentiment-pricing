// frontend/lib/hooks/__tests__/use-competitor-matching.test.tsx
//
// BUG-106: with auto_link, "find competitors" links the matches it is sure of to the product
// (backend competitors/matching.py, _auto_link_competitors). The product page shows no list of
// competitors; what changes there is the price suggestion (PriceSuggestionCard ->
// usePriceSuggestion, key [...productKeys.priceSuggestion(id), useAi]), which the backend
// computes from the product's linked competitor prices (ProductService.get_price_suggestion).
// The competitor queries were already refreshed through competitorKeys.all; the suggestion was
// not, so the product page kept the one computed without the new competitors for up to five
// minutes (its staleTime). useProductMatch now marks that product's suggestion stale, and
// useBulkMatch does so for each product it was asked to match. Other products keep theirs.
//
// The shared client is mocked (not MSW): each test says what the backend answers.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider, type QueryKey } from '@tanstack/react-query';
import type { ReactNode } from 'react';

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock('@/lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/client')>()),
  api: mockApi,
}));

const mockToast = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
}));

vi.mock('@/lib/hooks/use-toast', () => ({
  useToast: () => mockToast,
  toast: mockToast,
}));

import { competitorKeys, productKeys } from '@/lib/api/query-keys';
import { useBulkMatch, useProductMatch } from '@/lib/hooks/use-competitor-matching';
import { usePriceSuggestion } from '@/lib/hooks/use-products';
import type {
  BulkMatchResponse,
  CompetitorSearchResponse,
  MatchedProduct,
  PriceSuggestion,
} from '@/types';

// ─────────────────────────────────────────────────────────────────────────────
// Backend answers
// ─────────────────────────────────────────────────────────────────────────────

const MATCH_URL = '/api/v1/competitors/match/product';
const BULK_URL = '/api/v1/competitors/match/bulk';
// usePriceSuggestion asks without the AI explanation by default (review B3 / C7, 2026-12-21).
const suggestionUrl = (productId: string) =>
  `/api/v1/products/${productId}/price-suggestion?use_ai=false`;

const match = (overrides: Partial<MatchedProduct> = {}): MatchedProduct => ({
  title: 'Blue Mug 350ml',
  url: 'https://shop.example.com/blue-mug',
  price: '12.99',
  currency: 'USD',
  merchant: 'Example Shop',
  merchant_domain: 'shop.example.com',
  image_url: null,
  rating: null,
  reviews_count: null,
  confidence_score: 0.92,
  confidence_percent: 92,
  source: 'duckduckgo',
  in_stock: true,
  ...overrides,
});

const searchResponse = (products: MatchedProduct[], success = true): CompetitorSearchResponse => ({
  success,
  status: success ? 'success' : 'failed',
  query_used: 'Blue Mug',
  total_found: products.length,
  products,
  providers_used: ['duckduckgo'],
  providers_failed: success ? [] : ['duckduckgo'],
  search_time_ms: 120,
  cached: false,
});

const FOUND = searchResponse([
  match(),
  match({ url: 'https://other.example.com/mug', merchant: 'Other', merchant_domain: 'other.example.com' }),
]);

const suggestion = (productId: string): PriceSuggestion => ({
  product_id: productId,
  current_price: 14,
  suggested_price: 13.5,
  change_percent: -3.57,
  reasoning: 'Competitors sell it for less.',
  confidence: 0.7,
  factors: { sentiment_score: null, competitor_avg_price: 12.99 },
});

const bulkResponse = (productIds: string[]): BulkMatchResponse => ({
  total_products: productIds.length,
  results: Object.fromEntries(
    productIds.map((id) => [id, { product_name: `Product ${id}`, success: true, total_found: 2 }])
  ),
});

// ─────────────────────────────────────────────────────────────────────────────
// Harness
// ─────────────────────────────────────────────────────────────────────────────

let client: QueryClient;

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const suggestionGets = (productId: string) =>
  mockApi.get.mock.calls.filter(([url]) => url === suggestionUrl(productId)).length;

/** The product page's price suggestion, loaded once; returns the mounted hook. */
async function openProductPage(productId: string) {
  const page = renderHook(() => usePriceSuggestion(productId), { wrapper });
  await waitFor(() => expect(page.result.current.isSuccess).toBe(true));
  return page;
}

/** Was every cached query under this key marked stale? (There has to be at least one.) */
function isInvalidated(key: QueryKey): boolean {
  const queries = client.getQueryCache().findAll({ queryKey: key });
  expect(queries.length).toBeGreaterThan(0);
  return queries.every((query) => query.state.isInvalidated);
}

/** Competitor queries the app keeps for p-1 (useCompetitorProducts, usePriceComparison). */
const COMPETITOR_QUERIES_P1: QueryKey[] = [
  [...competitorKeys.products(), { product_id: 'p-1' }],
  competitorKeys.analysis('p-1'),
];

beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity }, mutations: { retry: false } },
  });
  mockApi.get.mockImplementation(async (url: string) => {
    const found = /^\/api\/v1\/products\/([^/]+)\/price-suggestion/.exec(url);
    if (found) return suggestion(found[1]);
    throw new Error(`unexpected GET ${url}`);
  });
  for (const key of COMPETITOR_QUERIES_P1) client.setQueryData(key, { items: [] });
});

// ─────────────────────────────────────────────────────────────────────────────
// useProductMatch
// ─────────────────────────────────────────────────────────────────────────────

describe('useProductMatch after an auto-link', () => {
  it('fetches the price suggestion of the open product page again', async () => {
    mockApi.post.mockResolvedValue(FOUND);
    const page = await openProductPage('p-1');
    const finder = renderHook(() => useProductMatch(), { wrapper });
    expect(suggestionGets('p-1')).toBe(1);

    await act(() => finder.result.current.mutateAsync({ product_id: 'p-1', auto_link: true }));

    expect(mockApi.post).toHaveBeenCalledWith(MATCH_URL, { product_id: 'p-1', auto_link: true });
    await waitFor(() => expect(suggestionGets('p-1')).toBe(2));
    page.unmount();
  });

  it('marks the suggestion stale for the next visit, and the competitor queries too', async () => {
    mockApi.post.mockResolvedValue(FOUND);
    (await openProductPage('p-1')).unmount();
    const finder = renderHook(() => useProductMatch(), { wrapper });

    await act(() => finder.result.current.mutateAsync({ product_id: 'p-1', auto_link: true }));

    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(true);
    for (const key of COMPETITOR_QUERIES_P1) expect(isInvalidated(key)).toBe(true);

    // Back on the product page: the suggestion is asked for again, not taken from the cache.
    await openProductPage('p-1');
    await waitFor(() => expect(suggestionGets('p-1')).toBe(2));
  });

  it("leaves other products' suggestions alone", async () => {
    mockApi.post.mockResolvedValue(FOUND);
    (await openProductPage('p-1')).unmount();
    (await openProductPage('p-2')).unmount();
    const finder = renderHook(() => useProductMatch(), { wrapper });

    await act(() => finder.result.current.mutateAsync({ product_id: 'p-1', auto_link: true }));

    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(true);
    expect(isInvalidated(productKeys.priceSuggestion('p-2'))).toBe(false);
  });

  it('refreshes nothing without auto_link (nothing was linked)', async () => {
    mockApi.post.mockResolvedValue(FOUND);
    (await openProductPage('p-1')).unmount();
    const finder = renderHook(() => useProductMatch(), { wrapper });

    await act(() => finder.result.current.mutateAsync({ product_id: 'p-1', auto_link: false }));

    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(false);
    for (const key of COMPETITOR_QUERIES_P1) expect(isInvalidated(key)).toBe(false);
    expect(mockToast.success).toHaveBeenCalled();
  });

  it('refreshes nothing when no match was found', async () => {
    mockApi.post.mockResolvedValue(searchResponse([]));
    (await openProductPage('p-1')).unmount();
    const finder = renderHook(() => useProductMatch(), { wrapper });

    await act(() => finder.result.current.mutateAsync({ product_id: 'p-1', auto_link: true }));

    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(false);
    for (const key of COMPETITOR_QUERIES_P1) expect(isInvalidated(key)).toBe(false);
    expect(mockToast.info).toHaveBeenCalledWith(expect.objectContaining({ title: 'No Matches' }));
  });

  it('refreshes nothing when the search failed', async () => {
    mockApi.post.mockResolvedValue(searchResponse([match()], false));
    (await openProductPage('p-1')).unmount();
    const finder = renderHook(() => useProductMatch(), { wrapper });

    await act(() => finder.result.current.mutateAsync({ product_id: 'p-1', auto_link: true }));

    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(false);
    expect(mockToast.info).toHaveBeenCalledWith(expect.objectContaining({ title: 'No Matches' }));
  });

  it('refreshes nothing and reports the error when the request fails', async () => {
    mockApi.post.mockRejectedValue(new Error('Match failed: provider down'));
    (await openProductPage('p-1')).unmount();
    const finder = renderHook(() => useProductMatch(), { wrapper });

    await act(async () => {
      await expect(
        finder.result.current.mutateAsync({ product_id: 'p-1', auto_link: true })
      ).rejects.toThrow('Match failed: provider down');
    });

    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(false);
    for (const key of COMPETITOR_QUERIES_P1) expect(isInvalidated(key)).toBe(false);
    expect(mockToast.error).toHaveBeenCalledWith(
      expect.objectContaining({ title: 'Match Failed', message: 'Match failed: provider down' })
    );
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// useBulkMatch
// ─────────────────────────────────────────────────────────────────────────────

describe('useBulkMatch after an auto-link', () => {
  it("marks every matched product's suggestion stale, and only theirs", async () => {
    mockApi.post.mockResolvedValue(bulkResponse(['p-1', 'p-2']));
    for (const id of ['p-1', 'p-2', 'p-3']) (await openProductPage(id)).unmount();
    const bulk = renderHook(() => useBulkMatch(), { wrapper });

    await act(() =>
      bulk.result.current.mutateAsync({ product_ids: ['p-1', 'p-2'], auto_link: true })
    );

    expect(mockApi.post).toHaveBeenCalledWith(BULK_URL, { product_ids: ['p-1', 'p-2'], auto_link: true });
    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(true);
    expect(isInvalidated(productKeys.priceSuggestion('p-2'))).toBe(true);
    expect(isInvalidated(productKeys.priceSuggestion('p-3'))).toBe(false);
    for (const key of COMPETITOR_QUERIES_P1) expect(isInvalidated(key)).toBe(true);
  });

  it('refreshes nothing without auto_link', async () => {
    mockApi.post.mockResolvedValue(bulkResponse(['p-1']));
    (await openProductPage('p-1')).unmount();
    const bulk = renderHook(() => useBulkMatch(), { wrapper });

    await act(() => bulk.result.current.mutateAsync({ product_ids: ['p-1'] }));

    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(false);
    for (const key of COMPETITOR_QUERIES_P1) expect(isInvalidated(key)).toBe(false);
  });

  it('refreshes nothing and reports the error when the request fails', async () => {
    mockApi.post.mockRejectedValue(new Error('Bulk match failed: timeout'));
    (await openProductPage('p-1')).unmount();
    const bulk = renderHook(() => useBulkMatch(), { wrapper });

    await act(async () => {
      await expect(
        bulk.result.current.mutateAsync({ product_ids: ['p-1'], auto_link: true })
      ).rejects.toThrow('Bulk match failed: timeout');
    });

    expect(isInvalidated(productKeys.priceSuggestion('p-1'))).toBe(false);
    expect(mockToast.error).toHaveBeenCalledWith(
      expect.objectContaining({ title: 'Bulk Match Failed', message: 'Bulk match failed: timeout' })
    );
  });
});

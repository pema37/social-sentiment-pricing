// frontend/lib/hooks/__tests__/use-product-sync.test.tsx
//
// BUG-462: the product-sync hooks have to reach the backend at /api/v1/products/...
// (backend/api/v1/routes/product_sync.py: router prefix "/products", mounted under "/api/v1").
// The shared client builds `${base}${endpoint}`, so every endpoint carries the prefix.
//
// Mocks the shared client (not MSW) and asserts the exact URL and body of each call, then
// what each hook makes of every answer the backend gives, the failures included.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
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

vi.mock('sonner', () => ({ toast: mockToast }));

import { ApiError } from '@/lib/api/client';
import { integrationKeys, productKeys } from '@/lib/api/query-keys';
import {
  useAutoSyncAfterCreate,
  useBulkSyncProducts,
  useLinkItemAgain,
  useLinkProduct,
  useProductSyncStatus,
  useSyncProduct,
  useSyncProductToStores,
  useSyncProductWithToast,
  useUnlinkProduct,
  type AvailableIntegration,
  type BulkSyncNoStore,
  type BulkSyncNothingToPush,
  type BulkSyncSummary,
  type LinkProductResult,
  type SyncResult,
  type SyncResultItem,
  type SyncStatus,
  type UnlinkedItem,
  type UnlinkProductResult,
} from '@/lib/hooks/use-product-sync';

// ─────────────────────────────────────────────────────────────────────────────
// Backend answers, as the routes serialize them. Typed with the hook's types so that
// `tsc --noEmit` (CI) fails if the types stop fitting what the backend sends.
// ─────────────────────────────────────────────────────────────────────────────

// GET /sync-status (ProductSyncStatusResponse): a link the store was never read for carries
// null, not a missing key, for external_variant_id, last_synced_at and external_price.
const SYNC_STATUS: SyncStatus = {
  product_id: 'p-1',
  product_name: 'Blue Mug',
  has_links: true,
  links: [
    {
      link_id: 'l-1',
      integration_id: 'int-1',
      platform: 'shopify',
      store_url: 'https://demo.myshopify.com',
      external_product_id: '111',
      external_variant_id: null,
      sync_enabled: true,
      last_synced_at: null,
      external_price: null,
    },
  ],
  available_integrations: [
    { integration_id: 'int-2', platform: 'woocommerce', store_url: 'https://shop.example.com' },
  ],
};

// POST /{id}/sync with an integration_id: one result, push_product_to_store's keys spread in.
const ONE_STORE_SYNCED: SyncResult = {
  product_id: 'p-1',
  product_name: 'Blue Mug',
  results: [
    {
      integration_id: 'int-2',
      platform: 'woocommerce',
      store_url: 'https://shop.example.com/',
      success: true,
      external_product_id: '501',
      link_id: 'l-2',
      action: 'created',
    },
  ],
};

// POST /{id}/link: the route answers only when the link was made (400 otherwise).
const LINKED: LinkProductResult = {
  product_id: 'p-1',
  product_name: 'Blue Mug',
  integration_id: 'int-1',
  platform: 'shopify',
  success: true,
  link_id: 'l-1',
  message: 'Created new link',
};

// POST /sync/bulk, after pushing: counted per product and store.
const BULK_PUSHED: BulkSyncSummary = {
  total_products: 3,
  total_integrations: 1,
  pushed: 2,
  relinked: 1,
  skipped: 0,
  failed: 1,
  details: [
    { product_id: 'p-1', product_name: 'Blue Mug', integration_id: 'int-1', platform: 'shopify', success: true, action: 'created' },
    { product_id: 'p-2', product_name: 'Red Mug', integration_id: 'int-1', platform: 'shopify', success: true, action: 'relinked' },
    {
      product_id: 'p-3',
      product_name: 'Green Mug',
      integration_id: 'int-1',
      platform: 'shopify',
      success: false,
      error: 'Invalid Shopify credentials',
      error_code: 'INVALID_CREDENTIALS',
    },
  ],
};

// POST /sync/bulk when every selected product was already linked.
const BULK_NOTHING_TO_PUSH: BulkSyncNothingToPush = { success: true, message: 'No products to push', pushed: 0 };

// POST /sync/bulk when the user has no store: HTTP 200, no error_code, no counters.
const BULK_NO_STORE: BulkSyncNoStore = { success: false, error: 'No active integrations' };

// ─────────────────────────────────────────────────────────────────────────────
// Helpers
// ─────────────────────────────────────────────────────────────────────────────

function setup() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  const invalidate = vi.spyOn(queryClient, 'invalidateQueries');
  function wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return { invalidate, wrapper };
}

beforeEach(() => {
  vi.resetAllMocks();
});

// ─────────────────────────────────────────────────────────────────────────────
// useProductSyncStatus — GET /api/v1/products/{product_id}/sync-status
// ─────────────────────────────────────────────────────────────────────────────

describe('useProductSyncStatus', () => {
  it('reads GET /api/v1/products/{id}/sync-status and returns the answer as sent', async () => {
    mockApi.get.mockResolvedValue(SYNC_STATUS);
    const { wrapper } = setup();

    const { result } = renderHook(() => useProductSyncStatus('p-1'), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockApi.get).toHaveBeenCalledTimes(1);
    expect(mockApi.get).toHaveBeenCalledWith('/api/v1/products/p-1/sync-status');
    expect(result.current.data).toEqual(SYNC_STATUS);
  });

  it('returns a link the store no longer has as sent: sync_enabled false, status not_found', async () => {
    // BUG-473: every link says "active" or "not_found", and a store whose links to the product
    // are all not_found is offered again. Typed, so that tsc (CI) holds the types to it.
    const notFound: SyncStatus = {
      ...SYNC_STATUS,
      has_active_links: false,
      links: [{ ...SYNC_STATUS.links[0], sync_enabled: false, status: 'not_found' }],
      available_integrations: [
        { integration_id: 'int-1', platform: 'shopify', store_url: 'https://demo.myshopify.com' },
      ],
    };
    mockApi.get.mockResolvedValue(notFound);
    const { wrapper } = setup();

    const { result } = renderHook(() => useProductSyncStatus('p-1'), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(notFound);
  });

  it('asks nothing without a product id', () => {
    const { wrapper } = setup();

    const { result } = renderHook(() => useProductSyncStatus(''), { wrapper });

    expect(result.current.fetchStatus).toBe('idle');
    expect(mockApi.get).not.toHaveBeenCalled();
  });

  it('surfaces a refused request as the query error', async () => {
    mockApi.get.mockRejectedValue(new ApiError(404, 'Product not found'));
    const { wrapper } = setup();

    const { result } = renderHook(() => useProductSyncStatus('p-404'), { wrapper });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(mockApi.get).toHaveBeenCalledWith('/api/v1/products/p-404/sync-status');
    expect(result.current.error?.message).toBe('Product not found');
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// useSyncProduct / useSyncProductWithToast — POST /api/v1/products/{product_id}/sync
// ─────────────────────────────────────────────────────────────────────────────

describe('useSyncProduct', () => {
  it('POSTs /api/v1/products/{id}/sync with the store to sync to (SyncProductRequest)', async () => {
    mockApi.post.mockResolvedValue(ONE_STORE_SYNCED);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useSyncProduct(), { wrapper });

    let answer: unknown;
    await act(async () => {
      answer = await result.current.mutateAsync({ productId: 'p-1', integrationId: 'int-2' });
    });

    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/sync', { integration_id: 'int-2' });
    expect(answer).toEqual(ONE_STORE_SYNCED);
    // What shows the product's links: its card, its page, the product list and the store's page.
    expect(invalidate.mock.calls).toEqual([
      [{ queryKey: productKeys.syncStatusDetail('p-1') }],
      [{ queryKey: productKeys.detail('p-1') }],
      [{ queryKey: productKeys.lists() }],
      [{ queryKey: integrationKeys.linkedProducts('int-2') }],
    ]);
  });

  it('sends integration_id null to sync to every active store', async () => {
    mockApi.post.mockResolvedValue({ product_id: 'p-1', product_name: 'Blue Mug', synced: true, integrations_count: 1, results: [] });
    const { wrapper } = setup();
    const { result } = renderHook(() => useSyncProduct(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync({ productId: 'p-1' });
    });

    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/sync', { integration_id: null });
  });

  it("rejects with the client error when the backend refuses, and refreshes: the store's state has changed", async () => {
    const refused = new ApiError(404, 'Integration not found or not active');
    mockApi.post.mockRejectedValue(refused);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useSyncProduct(), { wrapper });

    await act(async () => {
      await expect(result.current.mutateAsync({ productId: 'p-1', integrationId: 'int-9' })).rejects.toBe(refused);
    });

    expect(invalidate).toHaveBeenCalledWith({ queryKey: productKeys.syncStatusDetail('p-1') });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: integrationKeys.linkedProducts('int-9') });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// useSyncProductToStores — POST /api/v1/products/{product_id}/sync, once per store named
// ─────────────────────────────────────────────────────────────────────────────

const WOO_STORE: AvailableIntegration = {
  integration_id: 'int-2',
  platform: 'woocommerce',
  store_url: 'https://shop.example.com/',
};

const OUTLET_STORE: AvailableIntegration = {
  integration_id: 'int-3',
  platform: 'woocommerce',
  store_url: 'https://outlet.example.com',
};

// A store's result in the answer of POST /{id}/sync with its integration_id.
function createdIn(store: AvailableIntegration): SyncResultItem {
  return {
    integration_id: store.integration_id,
    platform: store.platform,
    store_url: store.store_url,
    success: true,
    external_product_id: '501',
    link_id: `link-${store.integration_id}`,
    action: 'created',
  };
}

function syncedTo(store: AvailableIntegration): SyncResult {
  return { product_id: 'p-1', product_name: 'Blue Mug', results: [createdIn(store)] };
}

describe('useSyncProductToStores', () => {
  it('POSTs /api/v1/products/{id}/sync once per store, in order, naming each, and gathers the results', async () => {
    mockApi.post.mockResolvedValueOnce(syncedTo(WOO_STORE)).mockResolvedValueOnce(syncedTo(OUTLET_STORE));
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useSyncProductToStores(), { wrapper });

    let answer: SyncResult | undefined;
    await act(async () => {
      answer = await result.current.mutateAsync({ productId: 'p-1', stores: [WOO_STORE, OUTLET_STORE] });
    });

    expect(mockApi.post.mock.calls).toEqual([
      ['/api/v1/products/p-1/sync', { integration_id: 'int-2' }],
      ['/api/v1/products/p-1/sync', { integration_id: 'int-3' }],
    ]);
    expect(answer).toEqual({
      product_id: 'p-1',
      product_name: 'Blue Mug',
      results: [createdIn(WOO_STORE), createdIn(OUTLET_STORE)],
    });
    expect(invalidate.mock.calls).toEqual([
      [{ queryKey: productKeys.syncStatusDetail('p-1') }],
      [{ queryKey: productKeys.detail('p-1') }],
      [{ queryKey: productKeys.lists() }],
      [{ queryKey: integrationKeys.linkedProducts('int-2') }],
      [{ queryKey: integrationKeys.linkedProducts('int-3') }],
    ]);
  });

  it('sends one request at a time: the next store waits for the answer of the one before', async () => {
    let answerFirst: (value: SyncResult) => void = () => undefined;
    mockApi.post
      .mockImplementationOnce(
        () =>
          new Promise<SyncResult>((resolve) => {
            answerFirst = resolve;
          })
      )
      .mockResolvedValueOnce(syncedTo(OUTLET_STORE));
    const { wrapper } = setup();
    const { result } = renderHook(() => useSyncProductToStores(), { wrapper });

    let pushes: Promise<SyncResult> | undefined;
    act(() => {
      pushes = result.current.mutateAsync({ productId: 'p-1', stores: [WOO_STORE, OUTLET_STORE] });
    });
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(mockApi.post).toHaveBeenCalledTimes(1);

    await act(async () => {
      answerFirst(syncedTo(WOO_STORE));
      await pushes;
    });
    expect(mockApi.post).toHaveBeenCalledTimes(2);
  });

  it("makes a store's refusal a failed result with the backend's message, and still pushes to the next store", async () => {
    mockApi.post
      .mockRejectedValueOnce(new ApiError(404, 'Integration not found or not active'))
      .mockResolvedValueOnce(syncedTo(OUTLET_STORE));
    const { wrapper } = setup();
    const { result } = renderHook(() => useSyncProductToStores(), { wrapper });

    let answer: SyncResult | undefined;
    await act(async () => {
      answer = await result.current.mutateAsync({ productId: 'p-1', stores: [WOO_STORE, OUTLET_STORE] });
    });

    expect(mockApi.post).toHaveBeenCalledTimes(2);
    expect(answer?.results).toEqual([
      {
        integration_id: 'int-2',
        platform: 'woocommerce',
        store_url: 'https://shop.example.com/',
        success: false,
        error: 'Integration not found or not active',
      },
      createdIn(OUTLET_STORE),
    ]);
  });

  it('stops and rejects when the session is gone, and still reads the status again', async () => {
    const expired = new ApiError(401, 'Your session has expired. Please sign in again.');
    mockApi.post.mockRejectedValue(expired);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useSyncProductToStores(), { wrapper });

    await act(async () => {
      await expect(
        result.current.mutateAsync({ productId: 'p-1', stores: [WOO_STORE, OUTLET_STORE] })
      ).rejects.toBe(expired);
    });

    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: productKeys.syncStatusDetail('p-1') });
  });

  it('sends nothing for no store', async () => {
    const { wrapper } = setup();
    const { result } = renderHook(() => useSyncProductToStores(), { wrapper });

    let answer: SyncResult | undefined;
    await act(async () => {
      answer = await result.current.mutateAsync({ productId: 'p-1', stores: [] });
    });

    expect(mockApi.post).not.toHaveBeenCalled();
    expect(answer).toEqual({ product_id: 'p-1', product_name: '', results: [] });
  });
});

describe('useSyncProductWithToast', () => {
  it('names each store the product reached', async () => {
    mockApi.post.mockResolvedValue(ONE_STORE_SYNCED);
    const { wrapper } = setup();
    const { result } = renderHook(() => useSyncProductWithToast(), { wrapper });

    await act(async () => {
      await result.current.syncWithToast('p-1', 'int-2');
    });

    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/sync', { integration_id: 'int-2' });
    expect(mockToast.success).toHaveBeenCalledWith('Product synced to 1 store(s)', {
      description: 'shop.example.com',
    });
  });

  it('shows the store error when the push failed', async () => {
    mockApi.post.mockResolvedValue({
      product_id: 'p-1',
      product_name: 'Blue Mug',
      results: [
        {
          integration_id: 'int-1',
          platform: 'shopify',
          store_url: 'https://demo.myshopify.com',
          success: false,
          error: 'Invalid Shopify credentials',
          error_code: 'INVALID_CREDENTIALS',
        },
      ],
    });
    const { wrapper } = setup();
    const { result } = renderHook(() => useSyncProductWithToast(), { wrapper });

    await act(async () => {
      await result.current.syncWithToast('p-1', 'int-1');
    });

    expect(mockToast.error).toHaveBeenCalledWith('Sync failed', { description: 'Invalid Shopify credentials' });
  });

  it('tells the user to connect a store when none is active', async () => {
    mockApi.post.mockResolvedValue({
      product_id: 'p-1',
      product_name: 'Blue Mug',
      synced: false,
      reason: 'no_active_integrations',
    });
    const { wrapper } = setup();
    const { result } = renderHook(() => useSyncProductWithToast(), { wrapper });

    await act(async () => {
      await result.current.syncWithToast('p-1');
    });

    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/sync', { integration_id: null });
    expect(mockToast.info).toHaveBeenCalledWith('No stores connected', {
      description: 'Connect a WooCommerce or Shopify store first',
    });
  });

  it('shows the backend message and rethrows the error', async () => {
    const refused = new ApiError(404, 'Product not found');
    mockApi.post.mockRejectedValue(refused);
    const { wrapper } = setup();
    const { result } = renderHook(() => useSyncProductWithToast(), { wrapper });

    await act(async () => {
      await expect(result.current.syncWithToast('p-404')).rejects.toBe(refused);
    });

    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-404/sync', { integration_id: null });
    expect(mockToast.error).toHaveBeenCalledWith('Sync failed', { description: 'Product not found' });
  });
});

describe('useAutoSyncAfterCreate', () => {
  it('pushes the new product through /api/v1 and returns the result', async () => {
    mockApi.post.mockResolvedValue(ONE_STORE_SYNCED);
    const { wrapper } = setup();
    const { result } = renderHook(() => useAutoSyncAfterCreate(), { wrapper });

    let answer: unknown;
    await act(async () => {
      answer = await result.current.autoSync('p-1');
    });

    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/sync', { integration_id: null });
    expect(answer).toEqual(ONE_STORE_SYNCED);
  });

  it('does not throw when the push fails, and says the product was still created', async () => {
    mockApi.post.mockRejectedValue(new ApiError(500, 'Server error. Please try again later.'));
    const logged = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const { wrapper } = setup();
    const { result } = renderHook(() => useAutoSyncAfterCreate(), { wrapper });

    let answer: unknown = 'unset';
    await act(async () => {
      answer = await result.current.autoSync('p-1');
    });

    expect(answer).toBeNull();
    expect(logged).toHaveBeenCalled();
    expect(mockToast.warning).toHaveBeenCalledWith('Product created, but sync failed', {
      description: 'You can manually sync from the product page',
    });
    logged.mockRestore();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// useLinkProduct — POST /api/v1/products/{product_id}/link
// ─────────────────────────────────────────────────────────────────────────────

describe('useLinkProduct', () => {
  it('POSTs /api/v1/products/{id}/link with the LinkProductRequest field names', async () => {
    mockApi.post.mockResolvedValue(LINKED);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useLinkProduct(), { wrapper });

    let answer: unknown;
    await act(async () => {
      answer = await result.current.mutateAsync({
        productId: 'p-1',
        integrationId: 'int-1',
        externalProductId: '111',
        externalVariantId: '222',
      });
    });

    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/link', {
      integration_id: 'int-1',
      external_product_id: '111',
      external_variant_id: '222',
    });
    expect(answer).toEqual(LINKED);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: productKeys.syncStatusDetail('p-1') });
    expect(mockToast.success).toHaveBeenCalledWith('Product linked successfully');
  });

  it('sends no variant when none is given (the backend default is None)', async () => {
    mockApi.post.mockResolvedValue(LINKED);
    const { wrapper } = setup();
    const { result } = renderHook(() => useLinkProduct(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync({ productId: 'p-1', integrationId: 'int-1', externalProductId: '111' });
    });

    const [url, body] = mockApi.post.mock.calls[0];
    expect(url).toBe('/api/v1/products/p-1/link');
    expect(JSON.parse(JSON.stringify(body))).toEqual({ integration_id: 'int-1', external_product_id: '111' });
  });

  it('shows why the backend refused the link', async () => {
    const refused = new ApiError(404, 'Integration not found');
    mockApi.post.mockRejectedValue(refused);
    const { wrapper } = setup();
    const { result } = renderHook(() => useLinkProduct(), { wrapper });

    await act(async () => {
      await expect(
        result.current.mutateAsync({ productId: 'p-1', integrationId: 'int-9', externalProductId: '111' })
      ).rejects.toBe(refused);
    });

    expect(mockToast.error).toHaveBeenCalledWith('Failed to link product', { description: 'Integration not found' });
    expect(mockToast.success).not.toHaveBeenCalled();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// useUnlinkProduct — DELETE /api/v1/products/{product_id}/link/{integration_id}?link_id={link_id}
// ─────────────────────────────────────────────────────────────────────────────

describe('useUnlinkProduct', () => {
  it('DELETEs /api/v1/products/{id}/link/{integration_id} with the link to delete as link_id', async () => {
    // BUG-473: a product has one link per variant to a store. Without link_id the backend
    // deleted whichever it found first, which could be the active link next to a not-found
    // one; it now refuses (409) when the product has several links to the store.
    const unlinked: UnlinkProductResult = {
      success: true,
      message: 'Product unlinked from store',
      product_id: 'p-1',
      integration_id: 'int-1',
      link_id: 'l-8',
    };
    mockApi.delete.mockResolvedValue(unlinked);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useUnlinkProduct(), { wrapper });

    let answer: unknown;
    await act(async () => {
      answer = await result.current.mutateAsync({ productId: 'p-1', integrationId: 'int-1', linkId: 'l-8' });
    });

    expect(mockApi.delete).toHaveBeenCalledTimes(1);
    expect(mockApi.delete).toHaveBeenCalledWith('/api/v1/products/p-1/link/int-1?link_id=l-8');
    expect(answer).toEqual(unlinked);
    // Its page decides from the links whether the price can be applied here (BUG-527).
    expect(invalidate.mock.calls).toEqual([
      [{ queryKey: productKeys.syncStatusDetail('p-1') }],
      [{ queryKey: productKeys.detail('p-1') }],
      [{ queryKey: productKeys.lists() }],
      [{ queryKey: integrationKeys.linkedProducts('int-1') }],
    ]);
    // Not "Product unlinked": another variant's link can still be there.
    expect(mockToast.success).toHaveBeenCalledWith('Link removed');
  });

  it('shows why the backend refused the unlink, and refreshes: the link may be gone already', async () => {
    const refused = new ApiError(404, 'Link not found');
    mockApi.delete.mockRejectedValue(refused);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useUnlinkProduct(), { wrapper });

    await act(async () => {
      await expect(
        result.current.mutateAsync({ productId: 'p-1', integrationId: 'int-1', linkId: 'l-9' })
      ).rejects.toBe(refused);
    });

    expect(mockApi.delete).toHaveBeenCalledWith('/api/v1/products/p-1/link/int-1?link_id=l-9');
    expect(invalidate).toHaveBeenCalledWith({ queryKey: productKeys.syncStatusDetail('p-1') });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: integrationKeys.linkedProducts('int-1') });
    expect(mockToast.error).toHaveBeenCalledWith('Failed to unlink product', { description: 'Link not found' });
    expect(mockToast.success).not.toHaveBeenCalled();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// useBulkSyncProducts — POST /api/v1/products/sync/bulk
// ─────────────────────────────────────────────────────────────────────────────

describe('useBulkSyncProducts', () => {
  it('POSTs /api/v1/products/sync/bulk with the BulkSyncRequest field names', async () => {
    mockApi.post.mockResolvedValue(BULK_PUSHED);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useBulkSyncProducts(), { wrapper });

    let answer: unknown;
    await act(async () => {
      answer = await result.current.mutateAsync({ productIds: ['p-1', 'p-2', 'p-3'], integrationId: 'int-1' });
    });

    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/sync/bulk', {
      product_ids: ['p-1', 'p-2', 'p-3'],
      integration_id: 'int-1',
    });
    expect(answer).toEqual(BULK_PUSHED);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: productKeys.all });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: productKeys.syncStatus() });
    expect(mockToast.success).toHaveBeenCalledWith('Synced 2 products', { description: '1 failed' });
  });

  it('sends nulls to sync every product a store has no link for, to every store', async () => {
    mockApi.post.mockResolvedValue(BULK_PUSHED);
    const { wrapper } = setup();
    const { result } = renderHook(() => useBulkSyncProducts(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync(undefined);
    });

    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/sync/bulk', {
      product_ids: null,
      integration_id: null,
    });
  });

  it('never sends an empty selection: the backend would push every unlinked product', async () => {
    // bulk_push_products tests `if product_ids:`, so [] selects like a missing list.
    mockApi.post.mockResolvedValue(BULK_PUSHED);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useBulkSyncProducts(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync({ productIds: [], integrationId: 'int-1' });
    });

    expect(mockApi.post).not.toHaveBeenCalled();
    expect(invalidate).not.toHaveBeenCalled();
    expect(mockToast.info).toHaveBeenCalledWith('No products to sync');
    expect(mockToast.success).not.toHaveBeenCalled();
  });

  it('says there was nothing to push when every product was already linked', async () => {
    mockApi.post.mockResolvedValue(BULK_NOTHING_TO_PUSH);
    const { wrapper } = setup();
    const { result } = renderHook(() => useBulkSyncProducts(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync({ productIds: ['p-1'] });
    });

    expect(mockToast.info).toHaveBeenCalledWith('No products to sync');
  });

  it('tells the user to connect a store when the backend has none to push to', async () => {
    mockApi.post.mockResolvedValue(BULK_NO_STORE);
    const { wrapper } = setup();
    const { result } = renderHook(() => useBulkSyncProducts(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync(undefined);
    });

    expect(mockToast.info).toHaveBeenCalledWith('No stores connected', {
      description: 'Connect a WooCommerce or Shopify store first',
    });
    expect(mockToast.info).not.toHaveBeenCalledWith('No products to sync');
  });

  it('reports every push failing', async () => {
    mockApi.post.mockResolvedValue({ ...BULK_PUSHED, pushed: 0, relinked: 0, failed: 3 });
    const { wrapper } = setup();
    const { result } = renderHook(() => useBulkSyncProducts(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync(undefined);
    });

    expect(mockToast.error).toHaveBeenCalledWith('3 products failed to sync');
  });

  it('shows why the backend refused the integration', async () => {
    const refused = new ApiError(400, 'Integration is not active. Reconnect the store, then try again.');
    mockApi.post.mockRejectedValue(refused);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useBulkSyncProducts(), { wrapper });

    await act(async () => {
      await expect(result.current.mutateAsync({ integrationId: 'int-9' })).rejects.toBe(refused);
    });

    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/sync/bulk', {
      product_ids: null,
      integration_id: 'int-9',
    });
    expect(invalidate).not.toHaveBeenCalled();
    expect(mockToast.error).toHaveBeenCalledWith('Bulk sync failed', {
      description: 'Integration is not active. Reconnect the store, then try again.',
    });
  });
});

// ─────────────────────────────────────────────────
// useLinkItemAgain — POST /api/v1/integrations/{integration_id}/links
// ─────────────────────────────────────────────────

describe('useLinkItemAgain', () => {
  // A product without variants: the backend sends null, and wants null back.
  const ITEM: UnlinkedItem = {
    integration_id: 'int-2',
    platform: 'woocommerce',
    store_url: 'https://shop.example.com',
    external_product_id: '501',
    external_variant_id: null,
  };
  const REFRESHED = [
    [{ queryKey: productKeys.syncStatusDetail('p-1') }],
    [{ queryKey: productKeys.detail('p-1') }],
    [{ queryKey: productKeys.lists() }],
    [{ queryKey: integrationKeys.linkedProducts('int-2') }],
  ];

  it("links the item to the product, and refreshes the product's stores and the store's links", async () => {
    mockApi.post.mockResolvedValue({ id: 'l-9', external_price: 12.5, last_price_pull_at: '2026-12-30T10:00:00Z' });
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useLinkItemAgain(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync({ productId: 'p-1', item: ITEM });
    });

    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/integrations/int-2/links', {
      product_id: 'p-1',
      external_product_id: '501',
      external_variant_id: null,
    });
    expect(invalidate.mock.calls).toEqual(REFRESHED);
    expect(mockToast.success).toHaveBeenCalledWith('Product linked again', { description: undefined });
  });

  it('says that the price is not known yet when the store could not be asked for it (BUG-674)', async () => {
    mockApi.post.mockResolvedValue({ id: 'l-9', external_price: null, last_price_pull_at: null });
    const { wrapper } = setup();
    const { result } = renderHook(() => useLinkItemAgain(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync({ productId: 'p-1', item: ITEM });
    });

    expect(mockToast.success).toHaveBeenCalledWith('Product linked again', {
      description: 'Its price in the store is not known yet: sync the store before you apply a new one',
    });
  });

  it('shows why the backend refused, and refreshes both all the same', async () => {
    const refused = new ApiError(400, 'This external product variant is already linked');
    mockApi.post.mockRejectedValue(refused);
    const { wrapper, invalidate } = setup();
    const { result } = renderHook(() => useLinkItemAgain(), { wrapper });

    await act(async () => {
      await expect(result.current.mutateAsync({ productId: 'p-1', item: ITEM })).rejects.toBe(refused);
    });

    expect(invalidate.mock.calls).toEqual(REFRESHED);
    expect(mockToast.error).toHaveBeenCalledWith('Failed to link product', {
      description: 'This external product variant is already linked',
    });
    expect(mockToast.success).not.toHaveBeenCalled();
  });
});

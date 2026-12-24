// frontend/components/features/products/__tests__/ProductStoreSync.test.tsx
//
// BUG-462: the store-sync card has to reach the backend at /api/v1/products/...
// (backend/api/v1/routes/product_sync.py, mounted under "/api/v1"). Renders the card over a
// mocked shared client and asserts the exact URL and body of each call it makes, then what
// the card shows for each answer, the failures included.
//
// BUG-473: a link the store no longer has (sync_enabled false, status "not_found") is shown
// as "Not found in store", not as synced, with the push that relinks or recreates the product.
// Each row's Unlink deletes the link of that row (?link_id=), named after it.
//
// BUG-473 follow-up: a store with an active link next to a not-found one is counted once, as
// linked, and its not-found row says the store still has the product. "Sync to All Stores"
// pushes to each store the product has no link to, one request per store naming it: it sent
// integration_id null, which also relinked or re-created the product in every store where it
// was not found, without the warning on that store's row.
//
// BUG-575: a sync leaves the store items the merchant unlinked alone, so the card lists them with a
// way back. "Sync" was the only one offered, and it creates the product in the store a second time.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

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
import { ProductStoreSync } from '@/components/features/products/ProductStoreSync';
import type { AvailableIntegration, SyncLink, UnlinkedItem } from '@/lib/hooks/use-product-sync';

// A link as GET /sync-status serializes it when the store was never read: nulls, not missing keys.
const SHOPIFY_LINK: SyncLink = {
  link_id: 'l-1',
  integration_id: 'int-1',
  platform: 'shopify',
  store_url: 'https://demo.myshopify.com',
  external_product_id: '111',
  external_variant_id: null,
  sync_enabled: true,
  last_synced_at: null,
  external_price: null,
};

const WOO_STORE: AvailableIntegration = {
  integration_id: 'int-2',
  platform: 'woocommerce',
  store_url: 'https://shop.example.com/',
};

function syncStatus(overrides: Record<string, unknown> = {}) {
  return {
    product_id: 'p-1',
    product_name: 'Blue Mug',
    has_links: true,
    links: [SHOPIFY_LINK],
    available_integrations: [WOO_STORE],
    ...overrides,
  };
}

function storeResult(overrides: Record<string, unknown> = {}) {
  return {
    integration_id: 'int-2',
    platform: 'woocommerce',
    store_url: 'https://shop.example.com/',
    success: true,
    external_product_id: '501',
    link_id: 'l-2',
    action: 'created',
    ...overrides,
  };
}

function renderCard(productId = 'p-1') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ProductStoreSync productId={productId} />
    </QueryClientProvider>
  );
}

beforeEach(() => {
  vi.resetAllMocks();
});

describe('ProductStoreSync: status', () => {
  it('loads the status from GET /api/v1/products/{id}/sync-status', async () => {
    mockApi.get.mockResolvedValue(syncStatus());

    renderCard();

    expect(await screen.findByText('demo.myshopify.com')).toBeTruthy();
    expect(mockApi.get).toHaveBeenCalledWith('/api/v1/products/p-1/sync-status');
    expect(screen.getByText('shop.example.com')).toBeTruthy();
    expect(screen.getByText('Linked to 1 store(s)')).toBeTruthy();
    // The backend sends null for a store never read: no date, no price.
    expect(screen.getByText(/Last sync: Never/)).toBeTruthy();
    expect(screen.queryByText(/Price:/)).toBeNull();
  });

  it('shows the price and the time the store was last read', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        links: [{ ...SHOPIFY_LINK, last_synced_at: '2026-12-01T10:30:00+00:00', external_price: 12.5 }],
      })
    );

    renderCard();

    expect(await screen.findByText(/Price: \$12\.50/)).toBeTruthy();
    expect(screen.queryByText(/Last sync: Never/)).toBeNull();
  });

  it('shows an error with a retry when the status cannot be loaded', async () => {
    mockApi.get
      .mockRejectedValueOnce(new ApiError(404, 'Product not found'))
      .mockResolvedValueOnce(syncStatus());

    renderCard();

    expect(await screen.findByText('Failed to load sync status')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(await screen.findByText('demo.myshopify.com')).toBeTruthy();
    expect(mockApi.get).toHaveBeenCalledTimes(2);
    expect(mockApi.get).toHaveBeenNthCalledWith(1, '/api/v1/products/p-1/sync-status');
    expect(mockApi.get).toHaveBeenNthCalledWith(2, '/api/v1/products/p-1/sync-status');
  });

  it('offers to connect a store when the user has none', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ has_links: false, links: [], available_integrations: [] }));

    renderCard();

    expect(await screen.findByText('No store connections available')).toBeTruthy();
    expect(screen.getByText('Not linked to any stores')).toBeTruthy();
    expect(screen.getByRole('link', { name: /Connect a Store/ }).getAttribute('href')).toBe('/integrations');
  });
});

describe('ProductStoreSync: sync', () => {
  it('syncs to an available store with POST /api/v1/products/{id}/sync', async () => {
    mockApi.get.mockResolvedValue(syncStatus());
    mockApi.post.mockResolvedValue({ product_id: 'p-1', product_name: 'Blue Mug', results: [storeResult()] });
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to shop.example.com' }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product synced to 1 store(s)'));
    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/sync', { integration_id: 'int-2' });
    // The status is read again after the push.
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
    expect(mockApi.get).toHaveBeenLastCalledWith('/api/v1/products/p-1/sync-status');
  });

  it('shows the error a store gave for the product', async () => {
    mockApi.get.mockResolvedValue(syncStatus());
    mockApi.post.mockResolvedValue({
      product_id: 'p-1',
      product_name: 'Blue Mug',
      results: [storeResult({ success: false, error: 'Invalid WooCommerce credentials', error_code: 'INVALID_CREDENTIALS' })],
    });
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to shop.example.com' }));

    await waitFor(() => expect(mockToast.error).toHaveBeenCalledWith('Invalid WooCommerce credentials'));
    expect(mockToast.success).not.toHaveBeenCalled();
  });

  it('shows why the backend refused the sync', async () => {
    mockApi.get.mockResolvedValue(syncStatus());
    mockApi.post.mockRejectedValue(new ApiError(404, 'Integration not found or not active'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to shop.example.com' }));

    await waitFor(() => expect(mockToast.error).toHaveBeenCalledWith('Integration not found or not active'));
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/sync', { integration_id: 'int-2' });
  });
});

describe('ProductStoreSync: unlink', () => {
  it('unlinks the link of its row with DELETE /api/v1/products/{id}/link/{integration_id}?link_id=', async () => {
    mockApi.get.mockResolvedValue(syncStatus());
    mockApi.delete.mockResolvedValue({
      success: true,
      message: 'Product unlinked from store',
      product_id: 'p-1',
      integration_id: 'int-1',
      link_id: 'l-1',
    });
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Unlink product 111 from demo.myshopify.com' }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product unlinked from store'));
    expect(mockApi.delete).toHaveBeenCalledTimes(1);
    expect(mockApi.delete).toHaveBeenCalledWith('/api/v1/products/p-1/link/int-1?link_id=l-1');
    // The status is read again after the unlink.
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
  });

  it('shows why the backend refused the unlink', async () => {
    mockApi.get.mockResolvedValue(syncStatus());
    mockApi.delete.mockRejectedValue(new ApiError(404, 'Link not found'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Unlink product 111 from demo.myshopify.com' }));

    await waitFor(() =>
      expect(mockToast.error).toHaveBeenCalledWith('Failed to unlink product', { description: 'Link not found' })
    );
    expect(mockToast.success).not.toHaveBeenCalled();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// BUG-473: links the store no longer has
// ─────────────────────────────────────────────────────────────────────────────

// A link a full sync did not see, or a products/delete webhook named: disabled, "not_found".
const GONE_SHOPIFY_LINK: SyncLink = { ...SHOPIFY_LINK, sync_enabled: false, status: 'not_found' };

// ...and the same store, offered again by the backend: none of its links to the product is enabled.
const SHOPIFY_STORE: AvailableIntegration = {
  integration_id: 'int-1',
  platform: 'shopify',
  store_url: 'https://demo.myshopify.com',
};

const GONE_WOO_LINK: SyncLink = {
  ...GONE_SHOPIFY_LINK,
  link_id: 'l-2',
  integration_id: 'int-2',
  platform: 'woocommerce',
  store_url: 'https://shop.example.com/',
  external_product_id: '501',
};

function notFoundStatus(overrides: Record<string, unknown> = {}) {
  return syncStatus({
    has_active_links: false,
    links: [GONE_SHOPIFY_LINK],
    available_integrations: [SHOPIFY_STORE],
    ...overrides,
  });
}

const STORE_CHECK_FAILED =
  'Could not check whether the store still has this product. Nothing was created: try again later.';

// What a not-found link's row says when the store has an active link to the product next to it.
const VARIANT_NOT_FOUND = 'Variant not found in store; the store still has the product';

describe('ProductStoreSync: links the store no longer has', () => {
  it('shows an active link as synced', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ has_active_links: true, links: [{ ...SHOPIFY_LINK, status: 'active' }] }));

    renderCard();

    expect(await screen.findByText('Synced')).toBeTruthy();
    expect(screen.getByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.queryByText('Not found in store')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Sync to demo.myshopify.com' })).toBeNull();
  });

  it('shows a disabled link as not found in the store, not as synced', async () => {
    mockApi.get.mockResolvedValue(notFoundStatus());

    renderCard();

    expect(await screen.findByText('Not found in store')).toBeTruthy();
    expect(screen.queryByText('Synced')).toBeNull();
    expect(screen.getByText('Not linked to any stores')).toBeTruthy();
    expect(screen.getByText('Not found in 1 store(s)')).toBeTruthy();
    // Listed once, with its push, and not a second time among the stores to push to.
    expect(screen.getAllByText('demo.myshopify.com')).toHaveLength(1);
    expect(screen.queryByText('Available Stores')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Sync to All Stores' })).toBeNull();
  });

  it('names its push after the store, and describes it with the link status', async () => {
    mockApi.get.mockResolvedValue(notFoundStatus());

    renderCard();

    const push = await screen.findByRole('button', { name: 'Sync to demo.myshopify.com' });
    expect(screen.getByRole('button', { name: 'Sync to demo.myshopify.com', description: 'Not found in store' })).toBe(
      push
    );
    expect(push.textContent).toBe('Sync'); // the visible label is part of the name
    expect(
      screen.getByRole('button', { name: 'Unlink product 111 from demo.myshopify.com', description: 'Not found in store' })
    ).toBeTruthy();
  });

  it('pushes the product to that store again, which relinks what the store still has', async () => {
    mockApi.get.mockResolvedValue(notFoundStatus());
    mockApi.post.mockResolvedValue({
      product_id: 'p-1',
      product_name: 'Blue Mug',
      results: [
        storeResult({
          integration_id: 'int-1',
          platform: 'shopify',
          store_url: 'https://demo.myshopify.com',
          external_product_id: '111',
          link_id: 'l-1',
          action: 'relinked',
        }),
      ],
    });
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to demo.myshopify.com' }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product synced to 1 store(s)'));
    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/p-1/sync', { integration_id: 'int-1' });
    // The status is read again: the link is active now.
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
    expect(mockApi.get).toHaveBeenLastCalledWith('/api/v1/products/p-1/sync-status');
  });

  it('shows why nothing was pushed when the store could not be checked', async () => {
    mockApi.get.mockResolvedValue(notFoundStatus());
    mockApi.post.mockResolvedValue({
      product_id: 'p-1',
      product_name: 'Blue Mug',
      results: [
        {
          integration_id: 'int-1',
          platform: 'shopify',
          store_url: 'https://demo.myshopify.com',
          success: false,
          error: STORE_CHECK_FAILED,
          error_code: 'STORE_CHECK_FAILED',
        },
      ],
    });
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to demo.myshopify.com' }));

    await waitFor(() => expect(mockToast.error).toHaveBeenCalledWith(STORE_CHECK_FAILED));
    expect(mockToast.success).not.toHaveBeenCalled();
  });

  it('shows why the backend refused the push', async () => {
    mockApi.get.mockResolvedValue(notFoundStatus());
    mockApi.post.mockRejectedValue(new ApiError(404, 'Integration not found or not active'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to demo.myshopify.com' }));

    await waitFor(() => expect(mockToast.error).toHaveBeenCalledWith('Integration not found or not active'));
    expect(screen.getByText('Not found in store')).toBeTruthy();
  });

  it('shows an active link to one store next to a not-found link to another', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        has_active_links: true,
        links: [{ ...SHOPIFY_LINK, status: 'active' }, GONE_WOO_LINK],
        available_integrations: [WOO_STORE],
      })
    );

    renderCard();

    expect(await screen.findByText('Not found in store')).toBeTruthy();
    expect(screen.getByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.getByText('Not found in 1 store(s)')).toBeTruthy();
    expect(screen.queryByText('Synced')).toBeNull();
    // Only the store that no longer has the product gets a push, on its link.
    expect(screen.getByRole('button', { name: 'Sync to shop.example.com', description: 'Not found in store' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sync to demo.myshopify.com' })).toBeNull();
    expect(screen.getAllByText('shop.example.com')).toHaveLength(1);
    // No "Sync to All Stores": the only store to push to is the one where the product was not
    // found, and its push (a relink, or the product created again) is left to its own row.
    expect(screen.queryByRole('button', { name: 'Sync to All Stores' })).toBeNull();
  });

  it('offers one push per store, however many of its links were not found', async () => {
    // A store product's variants are links of one product: a deleted product leaves one per variant.
    mockApi.get.mockResolvedValue(
      notFoundStatus({
        links: [
          { ...GONE_SHOPIFY_LINK, external_variant_id: '7' },
          { ...GONE_SHOPIFY_LINK, link_id: 'l-8', external_variant_id: '8' },
        ],
      })
    );

    renderCard();

    expect(await screen.findAllByText('Not found in store')).toHaveLength(2);
    expect(screen.getAllByRole('button', { name: 'Sync to demo.myshopify.com' })).toHaveLength(1);
    expect(screen.getByText('Not found in 1 store(s)')).toBeTruthy();
  });

  it('offers no push to a store the backend does not offer: not active, or still linked by another variant', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        has_active_links: true,
        links: [
          { ...SHOPIFY_LINK, external_variant_id: '7', status: 'active' },
          { ...GONE_SHOPIFY_LINK, link_id: 'l-8', external_variant_id: '8' },
        ],
        available_integrations: [],
      })
    );

    renderCard();

    expect(await screen.findByText(VARIANT_NOT_FOUND)).toBeTruthy();
    expect(screen.getByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Sync/ })).toBeNull();
    // Each row unlinks its own link, and says which.
    expect(screen.getByRole('button', { name: 'Unlink variant 7 from demo.myshopify.com' })).toBeTruthy();
    expect(
      screen.getByRole('button', { name: 'Unlink variant 8 from demo.myshopify.com', description: VARIANT_NOT_FOUND })
    ).toBeTruthy();
  });

  it('counts stores, not links', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        has_active_links: true,
        links: [
          { ...SHOPIFY_LINK, external_variant_id: '7', status: 'active' },
          { ...SHOPIFY_LINK, link_id: 'l-8', external_variant_id: '8', status: 'active' },
        ],
        available_integrations: [],
      })
    );

    renderCard();

    expect(await screen.findByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.getByText('Synced')).toBeTruthy();
  });
});

// A store that still has the product through one variant, and no longer has the other one: a
// variant deleted in the store, or the links a push that replaced a lost product leaves behind.
const MIXED_STORE_LINKS: SyncLink[] = [
  { ...SHOPIFY_LINK, external_product_id: '42', external_variant_id: '7', status: 'active' },
  { ...GONE_SHOPIFY_LINK, link_id: 'l-8', external_product_id: '42', external_variant_id: '8' },
];

function mixedStoreStatus() {
  return syncStatus({ has_active_links: true, links: MIXED_STORE_LINKS, available_integrations: [] });
}

function unlinkedAnswer(linkId: string) {
  return {
    success: true,
    message: 'Product unlinked from store',
    product_id: 'p-1',
    integration_id: 'int-1',
    link_id: linkId,
  };
}

describe('ProductStoreSync: unlinking one link of a store', () => {
  it('unlinks only the not-found link, not the active link of the same store next to it', async () => {
    // The backend deleted whichever of the product's links to the store it found first: the
    // active one could go, and then the store was offered again and a push created the product twice.
    mockApi.get.mockResolvedValue(mixedStoreStatus());
    mockApi.delete.mockResolvedValue(unlinkedAnswer('l-8'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Unlink variant 8 from demo.myshopify.com' }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product unlinked from store'));
    expect(mockApi.delete).toHaveBeenCalledTimes(1);
    expect(mockApi.delete).toHaveBeenCalledWith('/api/v1/products/p-1/link/int-1?link_id=l-8');
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
  });

  it('unlinks the active link of its own row, not the not-found one', async () => {
    mockApi.get.mockResolvedValue(mixedStoreStatus());
    mockApi.delete.mockResolvedValue(unlinkedAnswer('l-1'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Unlink variant 7 from demo.myshopify.com' }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product unlinked from store'));
    expect(mockApi.delete).toHaveBeenCalledTimes(1);
    expect(mockApi.delete).toHaveBeenCalledWith('/api/v1/products/p-1/link/int-1?link_id=l-1');
  });

  it("names each row's Unlink after the link the row shows", async () => {
    mockApi.get.mockResolvedValue(mixedStoreStatus());
    renderCard();

    const unlinks = await screen.findAllByRole('button', { name: /^Unlink / });
    expect(unlinks.map((button) => button.getAttribute('aria-label'))).toEqual([
      'Unlink variant 7 from demo.myshopify.com',
      'Unlink variant 8 from demo.myshopify.com',
    ]);
    // Only the not-found one is described by its status.
    expect(unlinks[0].getAttribute('aria-describedby')).toBeNull();
    expect(
      screen.getByRole('button', { name: 'Unlink variant 8 from demo.myshopify.com', description: VARIANT_NOT_FOUND })
    ).toBe(unlinks[1]);
    // Each row shows the variant it links.
    expect(screen.getByText(/ID: 42 • Variant: 7 • Last sync: Never/)).toBeTruthy();
    expect(screen.getByText(/ID: 42 • Variant: 8 • Last sync: Never/)).toBeTruthy();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// BUG-473 follow-up: a store that still has the product, and "Sync to All Stores"
// ─────────────────────────────────────────────────────────────────────────────

describe('ProductStoreSync: a store with an active and a not-found link', () => {
  it('counts the store once, as linked, and says some of its variants were not found', async () => {
    // The header said "Linked to 1 store(s)" and "Not found in 1 store(s)" about the one store.
    mockApi.get.mockResolvedValue(mixedStoreStatus());

    renderCard();

    expect(await screen.findByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.getByText('Some variants not found in 1 store(s)')).toBeTruthy();
    expect(screen.queryByText(/^Not found in \d+ store\(s\)$/)).toBeNull();
    expect(screen.queryByText('Synced')).toBeNull();
  });

  it('says on the not-found row that the variant is not found while the store still has the product', async () => {
    mockApi.get.mockResolvedValue(mixedStoreStatus());

    renderCard();

    expect(await screen.findByText(VARIANT_NOT_FOUND)).toBeTruthy();
    expect(screen.queryByText('Not found in store')).toBeNull();
  });

  it('says the same of a not-found link without a variant', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        has_active_links: true,
        links: [
          { ...SHOPIFY_LINK, status: 'active' },
          { ...GONE_SHOPIFY_LINK, link_id: 'l-9', external_product_id: '999' },
        ],
        available_integrations: [],
      })
    );

    renderCard();

    expect(
      await screen.findByText('Not found in store; the store still has the product through another link')
    ).toBeTruthy();
    expect(screen.getByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.getByText('Some links not found in 1 store(s)')).toBeTruthy();
    expect(screen.queryByText(/^Not found in \d+ store\(s\)$/)).toBeNull();
  });

  it('counts a store without the product apart from a store missing a variant', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        has_active_links: true,
        links: [...MIXED_STORE_LINKS, GONE_WOO_LINK],
        available_integrations: [WOO_STORE],
      })
    );

    renderCard();

    expect(await screen.findByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.getByText('Not found in 1 store(s)')).toBeTruthy();
    expect(screen.getByText('Some variants not found in 1 store(s)')).toBeTruthy();
    // The store without the product: its row says so, and carries the push.
    expect(screen.getByText('Not found in store')).toBeTruthy();
    expect(screen.getByText(VARIANT_NOT_FOUND)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Sync to shop.example.com', description: 'Not found in store' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sync to demo.myshopify.com' })).toBeNull();
  });
});

const NEW_WOO_STORE: AvailableIntegration = {
  integration_id: 'int-3',
  platform: 'woocommerce',
  store_url: 'https://outlet.example.com',
};

function pushedTo(store: AvailableIntegration) {
  return {
    product_id: 'p-1',
    product_name: 'Blue Mug',
    results: [storeResult({ integration_id: store.integration_id, platform: store.platform, store_url: store.store_url })],
  };
}

function postedStores(): unknown[] {
  return mockApi.post.mock.calls.map(([endpoint, body]) => {
    expect(endpoint).toBe('/api/v1/products/p-1/sync');
    return (body as { integration_id: unknown }).integration_id;
  });
}

describe('ProductStoreSync: Sync to All Stores', () => {
  it('pushes to each store the product has no link to, one request per store, naming it', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ available_integrations: [WOO_STORE, NEW_WOO_STORE] }));
    mockApi.post.mockResolvedValueOnce(pushedTo(WOO_STORE)).mockResolvedValueOnce(pushedTo(NEW_WOO_STORE));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to All Stores' }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product synced to 2 store(s)'));
    // Never integration_id null: that pushes to every store, a store without the product included.
    expect(postedStores()).toEqual(['int-2', 'int-3']);
    // Nothing is left out, so nothing is said about it.
    expect(screen.queryByText(/^Leaves out/)).toBeNull();
    // The status is read again after the pushes.
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
    expect(mockApi.get).toHaveBeenLastCalledWith('/api/v1/products/p-1/sync-status');
  });

  it('leaves out a store where the product was not found, and says so', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        has_active_links: true,
        links: [{ ...SHOPIFY_LINK, status: 'active' }, GONE_WOO_LINK],
        available_integrations: [WOO_STORE, NEW_WOO_STORE],
      })
    );
    mockApi.post.mockResolvedValue(pushedTo(NEW_WOO_STORE));
    renderCard();

    const leftOut = 'Leaves out the 1 store(s) where the product was not found: use Sync on their row.';
    const syncAll = await screen.findByRole('button', { name: 'Sync to All Stores', description: leftOut });
    fireEvent.click(syncAll);

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product synced to 1 store(s)'));
    expect(postedStores()).toEqual(['int-3']);
    // The store without the product keeps its own push, with its warning.
    expect(screen.getByRole('button', { name: 'Sync to shop.example.com', description: 'Not found in store' })).toBeTruthy();
  });

  it('pushes to the other stores when one refuses, and says how many failed', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ available_integrations: [WOO_STORE, NEW_WOO_STORE] }));
    mockApi.post
      .mockRejectedValueOnce(new ApiError(404, 'Integration not found or not active'))
      .mockResolvedValueOnce(pushedTo(NEW_WOO_STORE));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to All Stores' }));

    await waitFor(() => expect(mockToast.warning).toHaveBeenCalledWith('Synced to 1 stores, 1 failed'));
    expect(postedStores()).toEqual(['int-2', 'int-3']);
    expect(mockToast.success).not.toHaveBeenCalled();
  });

  it('shows why the backend refused the push when every store refused it', async () => {
    mockApi.get.mockResolvedValue(syncStatus());
    mockApi.post.mockRejectedValue(new ApiError(404, 'Integration not found or not active'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to All Stores' }));

    await waitFor(() => expect(mockToast.error).toHaveBeenCalledWith('Integration not found or not active'));
    expect(postedStores()).toEqual(['int-2']);
    // The status is read again anyway.
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
  });

  it('stops at the first store when the session is gone', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ available_integrations: [WOO_STORE, NEW_WOO_STORE] }));
    mockApi.post.mockRejectedValue(new ApiError(401, 'Your session has expired. Please sign in again.'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sync to All Stores' }));

    await waitFor(() =>
      expect(mockToast.error).toHaveBeenCalledWith('Your session has expired. Please sign in again.')
    );
    expect(postedStores()).toEqual(['int-2']);
  });

  it('leaves out a store the merchant unlinked the product from, and says so', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        available_integrations: [WOO_STORE, NEW_WOO_STORE],
        unlinked_items: [{ ...WOO_STORE, external_product_id: '501', external_variant_id: null }],
      })
    );
    mockApi.post.mockResolvedValue(pushedTo(NEW_WOO_STORE));
    renderCard();

    const leftOut = 'Leaves out the 1 store(s) you unlinked the product from.';
    fireEvent.click(await screen.findByRole('button', { name: 'Sync to All Stores', description: leftOut }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product synced to 1 store(s)'));
    expect(postedStores()).toEqual(['int-3']);
  });

  it('is not offered when the merchant unlinked the product from every other store', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({ unlinked_items: [{ ...WOO_STORE, external_product_id: '501', external_variant_id: null }] })
    );

    renderCard();

    expect(await screen.findByRole('button', { name: 'Sync to shop.example.com' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sync to All Stores' })).toBeNull();
  });

  it('is not offered while the product is linked to no store', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({ has_links: false, links: [], available_integrations: [WOO_STORE, NEW_WOO_STORE] })
    );

    renderCard();

    expect(await screen.findByRole('button', { name: 'Sync to shop.example.com' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Sync to outlet.example.com' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sync to All Stores' })).toBeNull();
  });
});

// ─────────────────────────────────────────────────
// BUG-575: what the merchant unlinked
// ─────────────────────────────────────────────────

const UNLINKED_VARIANT: UnlinkedItem = {
  integration_id: 'int-1',
  platform: 'shopify',
  store_url: 'https://demo.myshopify.com',
  external_product_id: '42',
  external_variant_id: '8',
};

const LINK_AGAIN = 'Link again: variant 8 in demo.myshopify.com';

describe('ProductStoreSync: items the merchant unlinked', () => {
  it('lists each with its ids, next to the links that are left', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        links: [{ ...SHOPIFY_LINK, external_product_id: '42', external_variant_id: '7' }],
        available_integrations: [],
        unlinked_items: [UNLINKED_VARIANT],
      })
    );

    renderCard();

    expect(await screen.findByText('Unlinked by You')).toBeTruthy();
    expect(screen.getByText(/ID: 42 • Variant: 8 • Store syncs leave it unlinked/)).toBeTruthy();
    expect(screen.getByRole('button', { name: LINK_AGAIN }).textContent).toBe('Link again');
    expect(screen.getByText('Linked to 1 store(s)')).toBeTruthy();
  });

  it('shows no such list when there is none, or the backend is older', async () => {
    mockApi.get.mockResolvedValueOnce(syncStatus()).mockResolvedValueOnce(syncStatus({ unlinked_items: [] }));

    const { unmount } = renderCard();
    expect(await screen.findByText('demo.myshopify.com')).toBeTruthy();
    expect(screen.queryByText('Unlinked by You')).toBeNull();
    unmount();
    renderCard();

    expect(await screen.findByText('demo.myshopify.com')).toBeTruthy();
    expect(screen.queryByText('Unlinked by You')).toBeNull();
  });

  it('links the item of its row to the product again', async () => {
    mockApi.get.mockResolvedValueOnce(syncStatus({ unlinked_items: [UNLINKED_VARIANT] })).mockResolvedValue(syncStatus());
    mockApi.post.mockResolvedValue({ id: 'l-9' });
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: LINK_AGAIN }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Product linked again'));
    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/integrations/int-1/links', {
      product_id: 'p-1',
      external_product_id: '42',
      external_variant_id: '8',
    });
    // The status is read again: the item is a link now, no longer an unlinked one.
    await waitFor(() => expect(screen.queryByText('Unlinked by You')).toBeNull());
  });

  it('shows why the backend refused it, and reads the status again', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ unlinked_items: [UNLINKED_VARIANT] }));
    mockApi.post.mockRejectedValue(new ApiError(400, 'This external product variant is already linked'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: LINK_AGAIN }));

    await waitFor(() =>
      expect(mockToast.error).toHaveBeenCalledWith('Failed to link product', {
        description: 'This external product variant is already linked',
      })
    );
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
    expect(mockToast.success).not.toHaveBeenCalled();
  });

  it('says what "Sync" does in a store all of the product was unlinked from', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        has_links: false,
        links: [],
        available_integrations: [SHOPIFY_STORE, WOO_STORE],
        unlinked_items: [UNLINKED_VARIANT],
      })
    );

    renderCard();

    expect(
      await screen.findByText(
        '"Sync" creates a second product in the store. For the one you unlinked, use "Link again".'
      )
    ).toBeTruthy();
    // The other store never had it.
    expect(screen.getAllByText('Click "Sync" to create this product in the store')).toHaveLength(1);
  });
});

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
//
// The product's page shows the card since 2026-12-30. It offers no push there that can create the product
// in a store: offersCreation is off unless a page asks for it.
//
// A store that is disconnected, paused or refuses its credentials keeps its links: the card called such a
// product "Synced".

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';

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

// The same link once a sync has read the item.
const READ_LINK: SyncLink = { ...SHOPIFY_LINK, last_synced_at: '2026-12-01T10:30:00+00:00', external_price: 12.5 };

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

function renderCard(props: { offersCreation?: boolean } = { offersCreation: true }) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ProductStoreSync productId="p-1" {...props} />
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

  it('leads to the integrations page when no store is active: it may only be paused', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ has_links: false, links: [], available_integrations: [] }));

    renderCard();

    expect(await screen.findByText('No active store')).toBeTruthy();
    expect(screen.getByText('Not linked to any stores')).toBeTruthy();
    expect(screen.getByRole('link', { name: /Open Integrations/ }).getAttribute('href')).toBe('/integrations');
  });

  it('is folded and unfolded by the keyboard', async () => {
    mockApi.get.mockResolvedValue(syncStatus());
    renderCard();
    const details = await screen.findByRole('button', { name: 'Store details', expanded: true });

    fireEvent.click(details); // what Enter and the space bar do

    expect(details.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText('demo.myshopify.com')).toBeNull();
    fireEvent.click(details);
    expect(screen.getByText('demo.myshopify.com')).toBeTruthy();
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

describe('ProductStoreSync: a link no sync has read yet', () => {
  // "Link again" makes one when the store cannot be asked for the price. A new price for a product with
  // several variants is refused until all prices are known.
  const NOT_KNOWN = 'Its price in the store is not known yet: sync the store before you apply a new one';

  it('is not called synced, and its row says what to do', async () => {
    const links = [{ ...READ_LINK, external_variant_id: '7' }, { ...SHOPIFY_LINK, link_id: 'l-8', external_variant_id: '8' }];
    mockApi.get.mockResolvedValue(syncStatus({ links, available_integrations: [] }));

    renderCard({});

    expect(await screen.findAllByText(NOT_KNOWN)).toHaveLength(1);
    expect(screen.getByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.queryByText('Synced')).toBeNull();
  });

  it('says nothing of it when the store is not active: it cannot be synced', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ links: [{ ...SHOPIFY_LINK, integration_status: 'disconnected' }] }));

    renderCard({});

    expect(await screen.findByText('Store disconnected: nothing is synced with it')).toBeTruthy();
    expect(screen.queryByText(NOT_KNOWN)).toBeNull();
  });
});

describe('ProductStoreSync: without a connection', () => {
  it('goes on loading instead of saying that the product is linked to no store', async () => {
    mockApi.get.mockResolvedValue(syncStatus());
    onlineManager.setOnline(false);
    try {
      renderCard({});

      expect(await screen.findByText('Loading sync status...')).toBeTruthy();
      expect(mockApi.get).not.toHaveBeenCalled();
    } finally {
      act(() => onlineManager.setOnline(true));
    }
    expect(await screen.findByText('Linked to 1 store(s)')).toBeTruthy();
  });
});

describe('ProductStoreSync: unlink', () => {
  it('shows only the row that was clicked as busy, and takes no click on the others meanwhile', async () => {
    let answer: (result: unknown) => void = () => undefined;
    const links = ['7', '8'].map((variant) => ({ ...READ_LINK, link_id: `l-${variant}`, external_variant_id: variant }));
    mockApi.get.mockResolvedValue(syncStatus({ links }));
    mockApi.delete.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    renderCard({});
    const [first, second] = await screen.findAllByRole<HTMLButtonElement>('button', { name: /^Unlink variant/ });

    fireEvent.click(first);

    await waitFor(() => expect(first.querySelector('.animate-spin')).toBeTruthy());
    expect(second.querySelector('.animate-spin')).toBeNull();
    expect([first.disabled, second.disabled]).toEqual([true, true]);
    answer({ success: true });
    await waitFor(() => expect([first.disabled, second.disabled]).toEqual([false, false]));
  });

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

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Link removed'));
    expect(mockApi.delete).toHaveBeenCalledTimes(1);
    expect(mockApi.delete).toHaveBeenCalledWith('/api/v1/products/p-1/link/int-1?link_id=l-1');
    // The status is read again after the unlink.
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
  });

  it('takes no second click on a row that is still shown', async () => {
    let readAgain: (answer: unknown) => void = () => undefined;
    mockApi.get.mockResolvedValueOnce(syncStatus());
    mockApi.get.mockReturnValueOnce(new Promise((resolve) => (readAgain = resolve)));
    mockApi.delete.mockResolvedValue({ success: true });
    renderCard();
    const button = await screen.findByRole('button', { name: /^Unlink product 111/ });

    fireEvent.click(button);
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 50))); // the first click is over, but for that answer
    fireEvent.click(button);

    expect(mockApi.delete).toHaveBeenCalledTimes(1);
    readAgain(syncStatus({ links: [] }));
    await waitFor(() => expect(screen.queryByRole('button', { name: /^Unlink product 111/ })).toBeNull());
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
    // The status is read again: the link may have been removed elsewhere.
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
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
    mockApi.get.mockResolvedValue(syncStatus({ has_active_links: true, links: [{ ...READ_LINK, status: 'active' }] }));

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
        links: [{ ...READ_LINK, status: 'active' }, GONE_WOO_LINK],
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
          { ...READ_LINK, external_variant_id: '7', status: 'active' },
          { ...READ_LINK, link_id: 'l-8', external_variant_id: '8', status: 'active' },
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

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Link removed'));
    expect(mockApi.delete).toHaveBeenCalledTimes(1);
    expect(mockApi.delete).toHaveBeenCalledWith('/api/v1/products/p-1/link/int-1?link_id=l-8');
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
  });

  it('unlinks the active link of its own row, not the not-found one', async () => {
    mockApi.get.mockResolvedValue(mixedStoreStatus());
    mockApi.delete.mockResolvedValue(unlinkedAnswer('l-1'));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Unlink variant 7 from demo.myshopify.com' }));

    await waitFor(() => expect(mockToast.success).toHaveBeenCalledWith('Link removed'));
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
    const [active, gone] = MIXED_STORE_LINKS;
    mockApi.get.mockResolvedValue({
      ...mixedStoreStatus(),
      links: [{ ...active, last_synced_at: READ_LINK.last_synced_at }, gone],
    });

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
    mockApi.post.mockResolvedValue({ id: 'l-9', external_price: 12.5, last_price_pull_at: '2026-12-30T10:00:00Z' });
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: LINK_AGAIN }));

    await waitFor(() =>
      expect(mockToast.success).toHaveBeenCalledWith('Product linked again', { description: undefined })
    );
    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/integrations/int-1/links', {
      product_id: 'p-1',
      external_product_id: '42',
      external_variant_id: '8',
    });
    // The status is read again: the item is a link now, no longer an unlinked one.
    await waitFor(() => expect(screen.queryByText('Unlinked by You')).toBeNull());
  });

  it('takes no second click on a row that is still shown', async () => {
    let readAgain: (answer: unknown) => void = () => undefined;
    mockApi.get.mockResolvedValueOnce(syncStatus({ unlinked_items: [UNLINKED_VARIANT] }));
    mockApi.get.mockReturnValueOnce(new Promise((resolve) => (readAgain = resolve)));
    mockApi.post.mockResolvedValue({ id: 'l-9' });
    renderCard();
    const button = await screen.findByRole('button', { name: LINK_AGAIN });

    fireEvent.click(button);
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 50))); // the first click is over, but for that answer
    fireEvent.click(button);

    expect(mockApi.post).toHaveBeenCalledTimes(1);
    readAgain(syncStatus());
    await waitFor(() => expect(screen.queryByRole('button', { name: LINK_AGAIN })).toBeNull());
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

describe('ProductStoreSync: a store that is not active', () => {
  const linkIn = (integration_status: SyncLink['integration_status'], link: Partial<SyncLink> = {}): SyncLink => ({
    ...READ_LINK,
    integration_status,
    ...link,
  });

  it.each([
    ['disconnected', 'Store disconnected: nothing is synced with it'],
    ['paused', 'Store paused: no price goes to it'],
    ['error', 'The connection to this store has a problem: check the store under Integrations'],
  ] as const)('is not called synced when it is %s', async (state, text) => {
    mockApi.get.mockResolvedValue(syncStatus({ links: [linkIn(state)], available_integrations: [] }));

    renderCard({});

    const warning = await screen.findByText(text);
    // The product is linked all the same: its price comes from that store.
    expect(screen.getByText('Linked to 1 store(s)')).toBeTruthy();
    expect(screen.getByText('1 store(s) not active')).toBeTruthy();
    expect(screen.queryByText('Synced')).toBeNull();
    const unlinkButton = screen.getByRole('button', { name: 'Unlink product 111 from demo.myshopify.com' });
    expect(unlinkButton.getAttribute('aria-describedby')).toBe(warning.id);
  });

  it('is not synced when another one is active', async () => {
    const woo = linkIn('active', { link_id: 'l-2', integration_id: 'int-2', store_url: 'https://shop.example.com' });
    mockApi.get.mockResolvedValue(syncStatus({ links: [linkIn('paused'), woo], available_integrations: [] }));

    renderCard({});

    expect(await screen.findByText('Linked to 2 store(s)')).toBeTruthy();
    expect(screen.getByText('1 store(s) not active')).toBeTruthy();
    expect(screen.queryByText('Synced')).toBeNull();
  });

  it('is synced when it is active', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ links: [linkIn('active')] }));

    renderCard({});

    expect(await screen.findByText('Synced')).toBeTruthy();
    expect(screen.queryByText(/not active/)).toBeNull();
  });

  it('says of a link it lost before that too', async () => {
    const link = linkIn('disconnected', { sync_enabled: false, status: 'not_found' });
    mockApi.get.mockResolvedValue(syncStatus({ links: [link], available_integrations: [] }));

    renderCard({});

    expect(
      await screen.findByText('Not found in store. Store disconnected: nothing is synced with it')
    ).toBeTruthy();
    expect(screen.queryByText(/not active/)).toBeNull(); // the product is not linked there any more
  });

  describe('and a new store the product is not linked to', () => {
    const helped = () => screen.queryByText(/once you unlink the disconnected store here/);

    it('is what keeps "Fix Now" from linking the new one, so the card says what to do', async () => {
      mockApi.get.mockResolvedValue(syncStatus({ links: [linkIn('disconnected')] }));

      renderCard({});

      expect(await screen.findByText(/^Not linked to shop\.example\.com\./)).toBeTruthy();
      expect(helped()).toBeTruthy();
    });

    it.each([
      ['it is only paused', [linkIn('paused')]],
      ['the product is linked to an active one too', [linkIn('disconnected'), linkIn('active', { link_id: 'l-3', integration_id: 'int-3' })]],
      ['its link is off', [linkIn('disconnected', { sync_enabled: false, status: 'not_found' as const })]],
    ])('is not mentioned when %s', async (_label, links) => {
      mockApi.get.mockResolvedValue(syncStatus({ links }));

      renderCard({});

      expect(await screen.findByText('Not linked to shop.example.com.')).toBeTruthy();
      expect(helped()).toBeNull();
    });
  });
});

describe("ProductStoreSync on the product's page: creates nothing in a store", () => {
  const advice = () => screen.queryByText(/run the diagnostic under/);

  it('says how to link a product no store is linked to, instead of offering to create it there', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ has_links: false, links: [] }));

    renderCard({});

    expect(await screen.findByText(/^Not linked to shop\.example\.com\./)).toBeTruthy();
    expect(advice()).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Integrations' }).getAttribute('href')).toBe('/integrations');
    expect(screen.queryByText('Available Stores')).toBeNull();
    expect(screen.queryByRole('button', { name: /sync/i })).toBeNull();
  });

  it('only names the other store of a product that is linked to one: "Fix Now" is not offered for it', async () => {
    mockApi.get.mockResolvedValue(syncStatus());

    renderCard({});

    expect(await screen.findByText('Not linked to shop.example.com.')).toBeTruthy();
    expect(advice()).toBeNull();
    expect(screen.queryByRole('button', { name: /sync/i })).toBeNull();
  });

  it('offers no push for a product the store lost: it would create the product there again', async () => {
    mockApi.get.mockResolvedValue(notFoundStatus());

    renderCard({});

    expect(
      await screen.findByText(
        'If the store gets this item back, its next sync links it. If you added the product there anew, ' +
          'unlink it here, then use "Fix Now" under Integrations.'
      )
    ).toBeTruthy();
    expect(screen.queryByRole('button', { name: /sync/i })).toBeNull();
    expect(screen.queryByText(/Click "Sync"/)).toBeNull();
    expect(screen.queryByText(/^Not linked to demo/)).toBeNull();
  });

  it('does not send a lost product to "Fix Now" when another store has it: it is left alone there', async () => {
    const elsewhere = { ...READ_LINK, link_id: 'l-9', integration_id: 'int-9' };
    mockApi.get.mockResolvedValue(notFoundStatus({ links: [GONE_SHOPIFY_LINK, elsewhere] }));

    renderCard({});

    expect(await screen.findByText('If the store gets this item back, its next sync links it.')).toBeTruthy();
    expect(screen.queryByText(/Fix Now/)).toBeNull();
  });

  it('leaves the store the merchant unlinked it from to "Link again"', async () => {
    mockApi.get.mockResolvedValue(
      syncStatus({
        has_links: false,
        links: [],
        available_integrations: [SHOPIFY_STORE],
        unlinked_items: [UNLINKED_VARIANT],
      })
    );

    renderCard({});

    expect(await screen.findByRole('button', { name: /^Link again/ })).toBeTruthy();
    expect(screen.queryByText(/^Not linked to demo/)).toBeNull();
  });
});

describe('ProductStoreSync: a product with many variants', () => {
  const unlinkButtons = () => screen.getAllByRole('button', { name: /^Unlink variant/ });
  const variants = (count: number) =>
    Array.from({ length: count }, (_, n) => ({ ...READ_LINK, link_id: `l-${n}`, external_variant_id: `v${n}` }));

  it.each([
    ['of a paused store', { integration_id: 'int-9', integration_status: 'paused' }, 'Store paused: no price goes to it'],
    ['no sync has read yet', { last_synced_at: null }, /^Its price in the store is not known yet/],
  ] as const)('shows a link %s among the first ten: the header counts it', async (_case, change, text) => {
    const links = variants(12);
    links[11] = { ...links[11], ...change };
    mockApi.get.mockResolvedValue(syncStatus({ links, available_integrations: [] }));

    renderCard({});

    expect(await screen.findByText(text)).toBeTruthy();
    expect(unlinkButtons()).toHaveLength(10);
    expect(new Set(unlinkButtons().map((button) => button.getAttribute('aria-label'))).size).toBe(10);
    expect(screen.queryByText('Synced')).toBeNull();
  });

  it('shows ten links, those the store lost first, and the rest on request', async () => {
    const links = variants(12);
    links[11] = { ...links[11], sync_enabled: false, status: 'not_found' };
    mockApi.get.mockResolvedValue(syncStatus({ links, available_integrations: [] }));
    renderCard();

    const showAll = await screen.findByRole('button', { name: 'Show all 12 links' });
    expect(unlinkButtons()).toHaveLength(10);
    expect(unlinkButtons()[0]).toBe(screen.getByRole('button', { name: 'Unlink variant v11 from demo.myshopify.com' }));

    const before = unlinkButtons().map((button) => button.getAttribute('aria-label'));

    fireEvent.click(showAll);

    expect(unlinkButtons()).toHaveLength(12);
    expect(screen.queryByRole('button', { name: /^Show all/ })).toBeNull();
    // The rows shown stay where they were, and the keyboard goes on at the first one added.
    expect(unlinkButtons().slice(0, 10).map((button) => button.getAttribute('aria-label'))).toEqual(before);
    expect(document.activeElement?.contains(unlinkButtons()[10])).toBe(true);
    expect(document.activeElement?.contains(unlinkButtons()[9])).toBe(false);
  });

  it('shows all of ten', async () => {
    mockApi.get.mockResolvedValue(syncStatus({ links: variants(10), available_integrations: [] }));
    renderCard();

    expect(await screen.findByText('Synced')).toBeTruthy();
    expect(unlinkButtons()).toHaveLength(10);
    expect(screen.queryByRole('button', { name: /^Show all/ })).toBeNull();
  });
});

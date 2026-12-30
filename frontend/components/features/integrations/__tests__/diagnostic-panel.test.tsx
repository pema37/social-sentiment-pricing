// frontend/components/features/integrations/__tests__/diagnostic-panel.test.tsx
//
// BUG-489: "Fix Now" on BULK_PRODUCTS_UNLINKED posts to POST /api/v1/product-sync/sync/bulk,
// a full sync of ONE store (backend/api/v1/routes/product_sync.py). The panel sent no body, and
// the backend synced whichever active store it found first. It now names the store: the one the
// issue names, or the only active one; with several, one button per store. A refusal shows the
// backend's own text (a sync already running, several stores and none chosen, no store, the
// queue down) instead of "Failed to queue sync".
//
// Follow-up (2026-12-14): the sync is the merchant's relink of the store's products. It links
// each item of the store to the merchant's product with the same SKU, products the merchant
// unlinked included, so the panel says so before the sync is started. Follow-up (2026-12-23): it
// says that a further variant's SKU is not linked on its own.
//
// BUG-502 (2026-12-16): the relink was offered only on BULK_PRODUCTS_UNLINKED, which the backend
// raises from 10 unlinked products; a merchant with fewer had no "Fix Now", and the advice sent
// them to a routine sync that links none of those products. The panel now offers it, once, on
// the first PRODUCT_NOT_LINKED issue when there is no BULK_PRODUCTS_UNLINKED issue. With several
// stores each button is "Fix Now for <store>", the name the diagnostic's advice uses.
// R8-G: the panel ran the diagnostic again as soon as the sync was queued, while the sync still
// ran, so the unlinked count looked unchanged. It now says the sync is running and where its
// progress shows (the store's card: its list is refreshed, so the card sees "syncing"), and
// leaves the next run to the merchant.
//
// BUG-657 (2026-12-29): a sync leaves out the items of a product the merchant deleted, like those they
// unlinked. The panel says how many, and offers the relink: the only way back for a deleted product.
//
// Renders the panel over a mocked shared client and asserts the exact calls it makes.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { integrationKeys } from '@/lib/api/query-keys';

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

import { ApiError } from '@/lib/api/client';
import { DiagnosticPanel } from '@/components/features/integrations/diagnostic-panel';

const DIAGNOSTIC = '/api/v1/diagnostic/integration-health';
const STORE_SYNC = '/api/v1/product-sync/sync/bulk';

// The backend's texts (product_sync.py, services/integration/sync_service.py).
const ALREADY_RUNNING = 'Sync already in progress';
const SEVERAL_STORES = 'Several stores are connected: choose the store to sync (integration_id).';
const NO_STORE = 'No active integration found. Connect a store first.';
const NOT_QUEUED = 'The sync could not be started. Try again in a few minutes.';
const RELINK_QUEUED =
  "Sync queued. The store's items will be linked to your products with the same SKU in the background.";

// What the panel says the sync does, next to its button(s).
const WHAT_THE_SYNC_LINKS =
  'The sync links the items of the store to your products with the same SKU, including products you unlinked, ' +
  'and a Shopify item without a SKU to the product an earlier sync made for it. ' +
  'A product can stay unlinked when no item of the store has its SKU, or when its SKU is on another variant ' +
  'of an item that is already linked. Products you deleted here are imported again if the store has them.';
// ...on a single product's issue: the relink is the whole store's.
const WHOLE_STORE = 'Fix Now relinks every item of the store, not only this product.';
// ...once the sync is queued.
const SYNC_RUNNING =
  "The sync is running: its progress shows on the store's card under Connected Stores. " +
  'Run the diagnostic again when it has finished to see the new count.';

interface Store {
  id: string;
  platform: string;
  store_url: string;
  status: string;
  is_active: boolean;
  last_sync_at: string | null;
}

const SHOPIFY: Store = {
  id: 'int-1',
  platform: 'shopify',
  store_url: 'demo.myshopify.com',
  status: 'ACTIVE',
  is_active: true,
  last_sync_at: null,
};

const WOO: Store = {
  id: 'int-2',
  platform: 'woocommerce',
  store_url: 'https://shop.example.com/',
  status: 'ACTIVE',
  is_active: true,
  last_sync_at: null,
};

const DISCONNECTED_WOO: Store = { ...WOO, id: 'int-3', store_url: 'https://old.example.com', status: 'DISCONNECTED', is_active: false };

// GET /diagnostic/integration-health with a BULK_PRODUCTS_UNLINKED issue (diagnostic.py names no store in it).
function diagnostic(integrations: Store[], issue: Record<string, unknown> = {}) {
  return {
    user_id: 'u-1',
    summary: {
      total_integrations: integrations.length,
      active_integrations: integrations.filter((store) => store.is_active).length,
      total_products: 40,
      total_links: 5,
      issues_found: 1,
    },
    integrations,
    products: {},
    issues: [
      {
        type: 'BULK_PRODUCTS_UNLINKED',
        severity: 'HIGH',
        message: '35 products have no store link',
        suggestion: 'Many products have no link to your store. Use Fix Now below.',
        ...issue,
      },
    ],
  };
}

/** A PRODUCT_NOT_LINKED issue as diagnostic.py makes it (fewer than 10 unlinked products: no bulk issue). */
function notLinked(name: string, unlinkedCount: number) {
  return {
    type: 'PRODUCT_NOT_LINKED',
    severity: 'MEDIUM',
    message: `Product '${name}' is not linked to any platform`,
    product_id: `p-${name}`,
    suggestion: 'This product has no link to your store. If the store has an item with the same SKU, use Fix Now.',
    unlinked_count: unlinkedCount,
  };
}

/** The diagnostic's answer with exactly these issues. */
function diagnosticWith(integrations: Store[], issues: Record<string, unknown>[]) {
  return { ...diagnostic(integrations), issues, summary: { ...diagnostic(integrations).summary, issues_found: issues.length } };
}

function queued(store: Store) {
  return {
    queued: true,
    integration_id: store.id,
    platform: store.platform,
    sync_log_id: `log-${store.id}`,
    message: RELINK_QUEUED,
  };
}

async function openPanel(firstIssueText = '35 products have no store link') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  const invalidated = vi.spyOn(queryClient, 'invalidateQueries');
  render(
    <QueryClientProvider client={queryClient}>
      <DiagnosticPanel />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole('button', { name: 'Run Diagnostic' }));
  await screen.findByText(firstIssueText);
  return { invalidated };
}

/** The body of each POST to the store sync, in order (undefined: none sent). */
function storeSyncBodies(): unknown[] {
  return mockApi.post.mock.calls.map(([endpoint, body]) => {
    expect(endpoint).toBe(STORE_SYNC);
    return body;
  });
}

beforeEach(() => {
  vi.resetAllMocks();
});

describe('DiagnosticPanel: Fix Now for products without a store link', () => {
  it('says what the sync links, products the merchant unlinked included, before it is started', async () => {
    mockApi.get.mockResolvedValue(diagnostic([SHOPIFY]));
    await openPanel();

    expect(screen.getByRole('button', { name: 'Fix Now' })).toBeTruthy();
    expect(screen.getByText(WHAT_THE_SYNC_LINKS)).toBeTruthy();
    expect(mockApi.post).not.toHaveBeenCalled();
  });

  it('syncs the only active store, naming it, and says the sync is running instead of re-counting at once', async () => {
    mockApi.get.mockResolvedValue(diagnostic([SHOPIFY, DISCONNECTED_WOO]));
    mockApi.post.mockResolvedValue(queued(SHOPIFY));
    const { invalidated } = await openPanel();

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now' }));

    expect(await screen.findByText('Sync queued ✓')).toBeTruthy();
    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-1' }]);
    expect(screen.getByText(SYNC_RUNNING)).toBeTruthy();
    // It ran the diagnostic again here, while the sync still ran: the same count, as if nothing changed.
    expect(mockApi.get).toHaveBeenCalledTimes(1);
    expect(mockApi.get).toHaveBeenLastCalledWith(DIAGNOSTIC);
    // The stores and their sync states are read again: the card takes "syncing" from its state, and the
    // page reads the products again when the sync it has seen running ends.
    expect(invalidated.mock.calls).toEqual([
      [{ queryKey: integrationKeys.lists() }],
      [{ queryKey: integrationKeys.allSyncStatus() }],
    ]);

    // The merchant runs it again when the sync has finished: nothing is said of that sync any more.
    fireEvent.click(screen.getByRole('button', { name: 'Run Diagnostic' }));
    await vi.waitFor(() => expect(screen.queryByText(SYNC_RUNNING)).toBeNull());
    expect(mockApi.get).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('button', { name: 'Fix Now' })).toBeTruthy();
  });

  it('syncs the store the issue names, even with several active stores', async () => {
    mockApi.get.mockResolvedValue(diagnostic([SHOPIFY, WOO], { integration_id: 'int-2' }));
    mockApi.post.mockResolvedValue(queued(WOO));
    await openPanel();

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now' }));

    expect(await screen.findByText('Sync queued ✓')).toBeTruthy();
    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-2' }]);
  });

  it('offers one button per active store when there are several, and syncs the one chosen', async () => {
    // Without a store named, the backend refuses to choose among several (it took the first one).
    mockApi.get.mockResolvedValue(diagnostic([SHOPIFY, WOO, DISCONNECTED_WOO]));
    mockApi.post.mockResolvedValue(queued(WOO));
    await openPanel();

    expect(screen.queryByRole('button', { name: 'Fix Now' })).toBeNull();
    expect(screen.getAllByText(WHAT_THE_SYNC_LINKS)).toHaveLength(1);
    expect(screen.getByText('Several stores are connected: sync the store whose products are unlinked.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Fix Now for demo.myshopify.com' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Fix Now for old.example.com' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now for shop.example.com' }));

    expect(await screen.findByText('Sync queued ✓')).toBeTruthy();
    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-2' }]);
  });

  it("sends no store when it knows of no active one, and shows the backend's answer", async () => {
    mockApi.get.mockResolvedValue(diagnostic([DISCONNECTED_WOO]));
    mockApi.post.mockRejectedValue(new ApiError(404, NO_STORE));
    await openPanel();

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now' }));

    expect((await screen.findByRole('alert')).textContent).toBe(NO_STORE);
    expect(storeSyncBodies()).toEqual([undefined]);
    expect(screen.queryByText('Sync queued ✓')).toBeNull();
  });

  it.each([
    ['a sync of the store is already running', 400, ALREADY_RUNNING],
    ['the backend will not choose among several stores', 400, SEVERAL_STORES],
    ['the queue did not take the sync', 503, NOT_QUEUED],
  ])("shows the backend's text when %s", async (_case, status, text) => {
    mockApi.get.mockResolvedValue(diagnostic([SHOPIFY]));
    mockApi.post.mockRejectedValue(new ApiError(status, text));
    await openPanel();

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now' }));

    expect((await screen.findByRole('alert')).textContent).toBe(text);
    expect(screen.queryByText('Failed to queue sync')).toBeNull();
    expect(screen.queryByText('Sync queued ✓')).toBeNull();
    // The diagnostic is not run again for a sync that did not start.
    expect(mockApi.get).toHaveBeenCalledTimes(1);
  });

  it("shows each store's outcome next to its own button", async () => {
    mockApi.get.mockResolvedValue(diagnostic([SHOPIFY, WOO]));
    mockApi.post
      .mockRejectedValueOnce(new ApiError(400, ALREADY_RUNNING))
      .mockResolvedValueOnce(queued(WOO));
    await openPanel();

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now for demo.myshopify.com' }));
    expect((await screen.findByRole('alert')).textContent).toBe(ALREADY_RUNNING);

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now for shop.example.com' }));
    expect(await screen.findByText('Sync queued ✓')).toBeTruthy();

    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-1' }, { integration_id: 'int-2' }]);
    // The refusal stays with the store that refused.
    expect(screen.getAllByRole('alert')).toHaveLength(1);
  });
});

describe('DiagnosticPanel: the relink below 10 unlinked products (BUG-502)', () => {
  it('offers Fix Now once, on the first unlinked product, and says it relinks the whole store', async () => {
    mockApi.get.mockResolvedValue(
      diagnosticWith([SHOPIFY], [notLinked('Mug', 3), notLinked('Cap', 3), notLinked('Tee', 3)])
    );
    mockApi.post.mockResolvedValue(queued(SHOPIFY));
    await openPanel("Product 'Mug' is not linked to any platform");

    expect(screen.getAllByRole('button', { name: 'Fix Now' })).toHaveLength(1);
    expect(screen.getAllByText(WHAT_THE_SYNC_LINKS)).toHaveLength(1);
    expect(screen.getByText(WHOLE_STORE)).toBeTruthy();
    // On the first product's issue.
    const firstIssue = screen.getByText("Product 'Mug' is not linked to any platform").parentElement;
    expect(firstIssue?.querySelector('button')?.textContent).toBe('Fix Now');

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now' }));

    expect(await screen.findByText('Sync queued ✓')).toBeTruthy();
    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-1' }]);
    expect(screen.getByText(SYNC_RUNNING)).toBeTruthy();
  });

  it('offers it on the bulk issue only when there is one', async () => {
    mockApi.get.mockResolvedValue(
      diagnosticWith([SHOPIFY], [diagnostic([SHOPIFY]).issues[0], notLinked('Mug', 35), notLinked('Cap', 35)])
    );
    await openPanel();

    expect(screen.getAllByRole('button', { name: 'Fix Now' })).toHaveLength(1);
    expect(screen.queryByText(WHOLE_STORE)).toBeNull();
    const bulkIssue = screen.getByText('35 products have no store link').parentElement;
    expect(bulkIssue?.querySelector('button')?.textContent).toBe('Fix Now');
  });

  it('offers one button per active store on a product issue too', async () => {
    mockApi.get.mockResolvedValue(diagnosticWith([SHOPIFY, WOO], [notLinked('Mug', 1)]));
    mockApi.post.mockResolvedValue(queued(SHOPIFY));
    await openPanel("Product 'Mug' is not linked to any platform");

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now for demo.myshopify.com' }));

    expect(await screen.findByText('Sync queued ✓')).toBeTruthy();
    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-1' }]);
  });

  it('offers no relink when no store is connected at all', async () => {
    mockApi.get.mockResolvedValue(diagnosticWith([], [notLinked('Mug', 1)]));
    await openPanel("Product 'Mug' is not linked to any platform");

    expect(screen.queryByRole('button', { name: 'Fix Now' })).toBeNull();
    expect(screen.queryByText(WHAT_THE_SYNC_LINKS)).toBeNull();
  });

  it('offers no relink for an issue of another kind', async () => {
    mockApi.get.mockResolvedValue(
      diagnosticWith(
        [SHOPIFY],
        [
          {
            type: 'NO_ACTIVE_PUSH_TARGET',
            severity: 'HIGH',
            message: "Product 'Mug' is linked but has no active push targets",
            product_id: 'p-Mug',
            suggestion: 'Check sync_enabled and integration status',
          },
        ]
      )
    );
    await openPanel("Product 'Mug' is linked but has no active push targets");

    expect(screen.queryByRole('button', { name: 'Fix Now' })).toBeNull();
  });
});

describe('DiagnosticPanel: items left out of syncs (BUG-657)', () => {
  const leftOut = (...stores: [Store, number][]) => ({
    ...diagnosticWith([SHOPIFY, WOO], []),
    left_out: stores.map(([store, count]) => ({ integration_id: store.id, store_url: store.store_url, count })),
  });
  const HEALTHY = 'All integrations healthy!';

  it('counts them for each store, and imports those of the store chosen again', async () => {
    mockApi.get.mockResolvedValue(leftOut([SHOPIFY, 3], [WOO, 1]));
    mockApi.post.mockResolvedValue(queued(WOO));
    await openPanel(HEALTHY); // the merchant wanted it so: no issue

    expect(screen.getByText('demo.myshopify.com: 3 items')).toBeTruthy();
    expect(screen.getByText('shop.example.com: 1 item')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Import again for demo.myshopify.com' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Import again for shop.example.com' }));

    expect(await screen.findByText(SYNC_RUNNING)).toBeTruthy();
    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-2' }]);
  });

  it('says what "Import again" cannot link, and starts afresh with the next diagnostic', async () => {
    mockApi.get.mockResolvedValue(leftOut([WOO, 1])); // its product is linked to another store: counted again
    mockApi.post.mockResolvedValue(queued(WOO));
    await openPanel(HEALTHY);

    expect(screen.getByText(/linked to another store: if you unlinked it yourself, use "Link again" on/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Import again' }));
    expect(await screen.findByText(SYNC_RUNNING)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Run Diagnostic' }));

    await vi.waitFor(() => expect(screen.queryByText(SYNC_RUNNING)).toBeNull());
    expect(screen.getByText('shop.example.com: 1 item')).toBeTruthy();
  });

  it.each([['none', leftOut()], ['an older backend', diagnosticWith([SHOPIFY], [])]])(
    'says nothing with %s',
    async (_, answer) => {
      mockApi.get.mockResolvedValue(answer);
      await openPanel(HEALTHY);

      expect(screen.queryByText('Left Out of Syncs')).toBeNull();
      expect(screen.queryByRole('button', { name: 'Import again' })).toBeNull();
    }
  );
});

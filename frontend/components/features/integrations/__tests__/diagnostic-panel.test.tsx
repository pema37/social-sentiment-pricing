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
// unlinked included, so the panel says so before the sync is started.
//
// Renders the panel over a mocked shared client and asserts the exact calls it makes.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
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
  'The sync links each item of the store to your product with the same SKU, including products you unlinked. ' +
  'Products whose SKU no item of the store has stay unlinked.';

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
        suggestion: 'Run a full sync: POST /api/v1/product-sync/sync/bulk',
        ...issue,
      },
    ],
  };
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

async function openPanel() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <DiagnosticPanel />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole('button', { name: 'Run Diagnostic' }));
  await screen.findByText('35 products have no store link');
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

  it('syncs the only active store, naming it, and runs the diagnostic again', async () => {
    mockApi.get.mockResolvedValue(diagnostic([SHOPIFY, DISCONNECTED_WOO]));
    mockApi.post.mockResolvedValue(queued(SHOPIFY));
    await openPanel();

    fireEvent.click(screen.getByRole('button', { name: 'Fix Now' }));

    expect(await screen.findByText('Sync queued ✓')).toBeTruthy();
    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-1' }]);
    expect(mockApi.get).toHaveBeenCalledTimes(2);
    expect(mockApi.get).toHaveBeenLastCalledWith(DIAGNOSTIC);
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
    expect(screen.getByRole('button', { name: 'Sync demo.myshopify.com' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sync old.example.com' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Sync shop.example.com' }));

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

    fireEvent.click(screen.getByRole('button', { name: 'Sync demo.myshopify.com' }));
    expect((await screen.findByRole('alert')).textContent).toBe(ALREADY_RUNNING);

    fireEvent.click(screen.getByRole('button', { name: 'Sync shop.example.com' }));
    expect(await screen.findByText('Sync queued ✓')).toBeTruthy();

    expect(storeSyncBodies()).toEqual([{ integration_id: 'int-1' }, { integration_id: 'int-2' }]);
    // The refusal stays with the store that refused.
    expect(screen.getAllByRole('alert')).toHaveLength(1);
  });
});

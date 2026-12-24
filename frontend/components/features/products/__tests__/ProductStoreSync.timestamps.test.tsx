// frontend/components/features/products/__tests__/ProductStoreSync.timestamps.test.tsx
//
// BUG-505: the store-sync card's formatDate guarded only an empty value, so a non-empty
// last_synced_at that does not parse printed "Last sync: Invalid Date". It now prints
// "Last sync: Date unknown". An empty value still reads "Never", and a readable one prints
// exactly what toLocaleDateString('en-US', the same options) printed before.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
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

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() } }));

import { ProductStoreSync } from '@/components/features/products/ProductStoreSync';

// A link as GET /sync-status serializes it; last_synced_at is typed loosely for off-contract values.
function syncStatusWithLastSync(lastSyncedAt: unknown) {
  return {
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
        last_synced_at: lastSyncedAt,
        external_price: null,
      },
    ],
    available_integrations: [],
  };
}

function renderCard() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ProductStoreSync productId="p-1" />
    </QueryClientProvider>
  );
}

/** The "Last sync: …" part of the link's detail line ("ID: 111 • Last sync: …"). */
async function lastSyncLine(): Promise<string> {
  const line = await screen.findByText(/Last sync: /);
  return /Last sync: .*$/.exec(line.textContent ?? '')?.[0] ?? '';
}

beforeEach(() => {
  vi.resetAllMocks();
});

describe('ProductStoreSync last sync date (BUG-505)', () => {
  it('prints a readable time as toLocaleDateString did before', async () => {
    const value = '2026-12-01T10:30:00+00:00';
    mockApi.get.mockResolvedValue(syncStatusWithLastSync(value));

    renderCard();

    const expected = new Date(value).toLocaleDateString('en-US', {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
    expect(await lastSyncLine()).toBe(`Last sync: ${expected}`);
    // A date and a time, e.g. "Dec 1, 02:30 AM" (the day and hour depend on the runner's zone).
    expect(expected).toMatch(/^[A-Z][a-z]{2} \d{1,2},\s\d{2}:\d{2}\s[AP]M$/);
  });

  it.each([
    ['null', null],
    ['an empty string', ''],
  ])('keeps "Never" for %s', async (_label, value) => {
    mockApi.get.mockResolvedValue(syncStatusWithLastSync(value));

    renderCard();

    expect(await lastSyncLine()).toBe('Last sync: Never');
  });

  it.each([
    ['an unparseable string', 'garbage'],
    ['a blank string', '   '],
    ['an out-of-range ISO string', '2026-13-45T99:00:00Z'],
  ])('prints "Date unknown" for %s, never "Invalid Date"', async (_label, value) => {
    mockApi.get.mockResolvedValue(syncStatusWithLastSync(value));

    renderCard();

    const text = await lastSyncLine();
    expect(text).toBe('Last sync: Date unknown');
    expect(text).not.toMatch(/invalid/i);
  });
});

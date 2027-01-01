// frontend/components/features/integrations/__tests__/IntegrationCard.missing-products.test.tsx
//
// BUG-574: a full sync unlinks nothing when most of a store's linked products are missing, and says so.
// A merchant who had replaced them read "Check the store connection and try again", and every sync
// ended the same way. The card now lets them say that the products are gone: the request carries their
// number. The real card, hooks and API client; fetch is the stand-in.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { Integration } from '@/types/integration';
import { IntegrationCard } from '@/components/features/integrations/IntegrationCard';

vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span>{alt}</span>;
  },
}));

const REFUSAL =
  '450 of the 490 linked store items (each variant of a product is one) were not in what the store returned. Nothing was unlinked: that many at once is more likely an incomplete fetch than products deleted from the store. Check the store connection and try again.';

const store: Integration = {
  id: 'int-1',
  user_id: 'user-1',
  platform: 'shopify',
  store_url: 'demo.myshopify.com',
  store_name: 'Demo Store',
  status: 'active',
  error_message: REFUSAL,
  scopes: [],
  last_sync_at: null,
  sync_status: 'error',
  products_synced: 490,
  settings: {},
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

/** What GET .../sync/status answers, and the bodies POST .../sync got. */
let syncStatus: string;
let started: unknown[];

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

beforeEach(() => {
  syncStatus = 'error';
  started = [];
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    const answer = { integration_id: store.id, sync_status: syncStatus, last_sync_at: null, products_synced: 490 };
    if (url.endsWith(`/integrations/${store.id}/sync`)) {
      started.push(JSON.parse(String(init?.body)));
      syncStatus = 'syncing';
      return json({ ...answer, sync_status: syncStatus });
    }
    if (url.endsWith('/sync/status')) return json(answer);
    return json({ links: [], total: 0 });
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function show(integration: Partial<Integration> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <IntegrationCard integration={{ ...store, ...integration }} />
    </QueryClientProvider>
  );
}

const replaced = () => screen.queryByRole('button', { name: 'I removed or replaced these products' });
const unlink = () => screen.queryByRole('button', { name: 'Unlink and sync' });

describe('a store most of whose products are missing', () => {
  it('starts a sync that unlinks them once the merchant confirmed twice', async () => {
    show();
    screen.getByText(REFUSAL);
    expect(unlink()).toBeNull();

    fireEvent.click(replaced()!);

    expect(screen.getByText(/^Unlink 450 store items/).textContent).toBe(
      'Unlink 450 store items and sync again? Each variant of a product counts as one. Your products stay in ActualPrice, but price changes no longer reach these items. A new item with the same SKU is linked instead where possible.'
    );
    expect(started).toEqual([]);

    fireEvent.click(unlink()!);

    await waitFor(() => expect(started).toEqual([{ sync_type: 'full', confirm_missing: 450 }]));
    // The sync runs: nothing to confirm until it has ended
    await screen.findByRole('button', { name: 'Syncing...' });
    expect([replaced(), unlink()]).toEqual([null, null]);
  });

  it('starts nothing when the merchant cancels', () => {
    show();
    fireEvent.click(replaced()!);

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(replaced()).not.toBeNull();
    expect(unlink()).toBeNull();
    expect(started).toEqual([]);
  });

  it('keeps Sync Now an ordinary sync, for a fetch that was incomplete', async () => {
    show();

    fireEvent.click(screen.getByRole('button', { name: 'Sync Now' }));

    await waitFor(() => expect(started).toEqual([{ sync_type: 'full' }]));
  });
});

describe('nothing to confirm', () => {
  it.each([
    ['another error', { error_message: 'Sync was interrupted. Please try again.' }],
    [
      'a fetch that found no product at all',
      {
        error_message:
          'The store returned no products, but 12 store items (each variant of a product is one) are linked. Nothing was unlinked. Check the store connection and try again.',
      },
    ],
    ['no error', { error_message: null, sync_status: 'idle' as const }],
    ['a paused store, which does not sync', { status: 'paused' as const }],
    ['a disconnected store', { status: 'disconnected' as const }],
  ])('%s', (_name, integration) => {
    show(integration);

    expect(replaced()).toBeNull();
  });
});

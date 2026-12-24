// frontend/app/(dashboard)/integrations/__tests__/sync-end.test.tsx
//
// What the integrations page says when a sync ends. It said "Sync complete! Your products are up to
// date." whatever had happened: the page only looked at whether a store was still syncing.

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { integrationKeys } from '@/lib/api/query-keys';

const mocks = vi.hoisted(() => ({ status: { any_syncing: false, integrations: [] as object[] } }));

vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams() }));
vi.mock('@/lib/context/shopify-embedded', () => ({ useShopifyEmbedded: () => ({ isEmbedded: true }) }));
vi.mock('@/lib/api/integrations', () => ({ getAllSyncStatus: () => Promise.resolve(mocks.status) }));
vi.mock('@/lib/hooks/use-integrations', () => ({
  useIntegrations: () => ({ data: { integrations: [], total: 0 }, isLoading: false, error: null }),
}));
vi.mock('@/components/features/integrations/IntegrationsList', () => ({ IntegrationsList: () => null }));
vi.mock('@/components/features/integrations/ConnectPlatformCard', () => ({ ConnectPlatformCard: () => null }));
vi.mock('@/components/features/integrations/diagnostic-panel', () => ({ DiagnosticPanel: () => null }));

import IntegrationsPage from '../page';

const WIDGETS = { integration_id: 'int-1', platform: 'shopify', store_name: 'Widgets', products_synced: 3 };
const GADGETS = { integration_id: 'int-2', platform: 'woocommerce', store_name: 'Gadgets', products_synced: 5 };

function statusOf(...integrations: Array<{ sync_status: string }>) {
  const stores = integrations.map((store) => ({ ...store, is_syncing: store.sync_status === 'syncing' }));
  return { integrations: stores, any_syncing: stores.some((store) => store.is_syncing) };
}
const syncing = { sync_status: 'syncing', status: 'active' };
const done = { sync_status: 'idle', status: 'active' };
const failed = { sync_status: 'error', status: 'active' };

let client: QueryClient;

/** `work`, and the page drawn after it: React Query tells the page in a timer. */
const drawn = (work: () => void) =>
  act(async () => {
    work();
    await new Promise((resolve) => setTimeout(resolve, 20));
  });

/** The page that has shown `first`, and what gives it the next poll's answer. */
async function pageAt(first: ReturnType<typeof statusOf>) {
  mocks.status = first;
  render(
    <QueryClientProvider client={client}>
      <IntegrationsPage />
    </QueryClientProvider>
  );
  await vi.waitFor(() => expect(client.getQueryData(integrationKeys.allSyncStatus())).toEqual(first));
  await drawn(() => {});
  return (next: ReturnType<typeof statusOf>) => {
    mocks.status = next;
    return drawn(() => client.setQueryData(integrationKeys.allSyncStatus(), next));
  };
}

const said = () => screen.queryByRole('alert')?.querySelector('p')?.textContent ?? null;

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

describe('when a sync ends', () => {
  it('says so when it went well', async () => {
    const poll = await pageAt(statusOf({ ...WIDGETS, ...syncing }));
    expect(said()).toBeNull();

    await poll(statusOf({ ...WIDGETS, ...done }));

    expect(said()).toBe('Sync complete! Your products are up to date.');
  });

  it.each([
    ['failed', failed],
    ['ended because the store refused the credentials', { sync_status: 'idle', status: 'error' }],
  ])('names the store when it %s', async (_label, state) => {
    const poll = await pageAt(statusOf({ ...WIDGETS, ...syncing }));

    await poll(statusOf({ ...WIDGETS, ...state }));

    expect(said()).toBe("Sync failed for Widgets. The reason is on the store's card below.");
  });

  it('waits for the last one, and still tells of one that failed before', async () => {
    const poll = await pageAt(statusOf({ ...WIDGETS, ...syncing }, { ...GADGETS, ...syncing }));

    await poll(statusOf({ ...WIDGETS, ...failed }, { ...GADGETS, ...syncing }));
    expect(said()).toBeNull();
    await poll(statusOf({ ...WIDGETS, ...failed }, { ...GADGETS, ...done }));

    expect(said()).toBe("Sync failed for Widgets. The reason is on the store's card below.");
  });

  it('says nothing of a store that failed before and was not syncing', async () => {
    const poll = await pageAt(statusOf({ ...WIDGETS, ...failed }, { ...GADGETS, ...syncing }));
    expect(said()).toBeNull();

    await poll(statusOf({ ...WIDGETS, ...failed }, { ...GADGETS, ...done }));

    expect(said()).toBe('Sync complete! Your products are up to date.');
  });

  it('reads the products and the stores again, whichever way it ended', async () => {
    const refresh = vi.spyOn(client, 'invalidateQueries');
    const poll = await pageAt(statusOf({ ...WIDGETS, ...syncing }));
    expect(refresh).not.toHaveBeenCalled();

    await poll(statusOf({ ...WIDGETS, ...failed }));

    expect(refresh.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([['products'], ['integrations']]);
  });
});

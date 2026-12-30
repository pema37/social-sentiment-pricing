// frontend/lib/hooks/__tests__/use-integrations.products.test.tsx

/**
 * A change of a store's connection refreshes the products too (2026-12-23).
 *
 * Every product carries its store links with the store's state (Product.platforms_linked), and the
 * screens offer or hide "Apply" by it (lib/domain/product-store-link.ts). Connecting,
 * disconnecting, pausing and updating a store refreshed only the integrations, so a product read in
 * the last 30 seconds kept the store's old state.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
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

import { integrationKeys, productKeys } from '@/lib/api/query-keys';
import {
  useConnectWooCommerce,
  useDisconnectIntegration,
  useSyncStatus,
  useUpdateIntegration,
} from '@/lib/hooks/use-integrations';

const LIST = productKeys.list({ page: 1, page_size: 20 });
const DETAIL = productKeys.detail('p-1');

let queryClient: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);

const isStale = (key: readonly unknown[]) => queryClient.getQueryState(key)?.isInvalidated;

beforeEach(() => {
  vi.clearAllMocks();
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  for (const key of [LIST, DETAIL, integrationKeys.lists()]) queryClient.setQueryData(key, {});
});

/** Each hook with one change to make: useChange() -> make it. */
function useConnect() {
  const { mutateAsync } = useConnectWooCommerce();
  return () => mutateAsync({ store_url: 'https://demo.example', consumer_key: 'ck_test', consumer_secret: 'cs_test' });
}

function useDisconnect() {
  const { mutateAsync } = useDisconnectIntegration();
  return () => mutateAsync('int-1');
}

function usePause() {
  const { mutateAsync } = useUpdateIntegration();
  return () => mutateAsync({ id: 'int-1', data: { status: 'paused' } });
}

async function run(useChange: () => () => Promise<unknown>) {
  const { result } = renderHook(useChange, { wrapper });
  await act(() => result.current());
}

describe.each([
  ['connecting a WooCommerce store', useConnect],
  ['disconnecting a store', useDisconnect],
  ['pausing a store', usePause],
])('%s', (_name, change) => {
  it('refreshes the products and the integrations', async () => {
    for (const method of [mockApi.post, mockApi.patch, mockApi.delete]) method.mockResolvedValue({ id: 'int-1' });

    await run(change);

    await waitFor(() => expect([LIST, DETAIL, integrationKeys.lists()].map(isStale)).toEqual([true, true, true]));
  });

  it('refreshes nothing when it fails', async () => {
    for (const method of [mockApi.post, mockApi.patch, mockApi.delete]) method.mockRejectedValue(new Error('refused'));

    await expect(run(change)).rejects.toThrow('refused');

    expect([LIST, DETAIL, integrationKeys.lists()].map(isStale)).toEqual([false, false, false]);
  });
});

describe("the end of a store's sync", () => {
  // "Fix Now" is on the integrations page: a product's page kept saying "Not linked to any stores" after it.
  it.each(['idle', 'error'])('refreshes the products and the integrations (%s)', async (sync_status) => {
    const card = productKeys.syncStatusDetail('p-1');
    // The store's own page lists its linked products: it went on saying "No products synced yet".
    const linked = integrationKeys.linkedProducts('int-1');
    for (const key of [card, linked]) queryClient.setQueryData(key, {});
    mockApi.get.mockResolvedValue({ sync_status });

    renderHook(() => useSyncStatus('int-1', { polling: true }), { wrapper });

    await waitFor(() =>
      expect([LIST, DETAIL, card, linked, integrationKeys.lists()].map(isStale)).toEqual([true, true, true, true, true])
    );
  });

  it('refreshes nothing while the sync runs', async () => {
    mockApi.get.mockResolvedValue({ sync_status: 'syncing' });

    const { result } = renderHook(() => useSyncStatus('int-1', { polling: true }), { wrapper });

    await waitFor(() => expect(result.current.data).toEqual({ sync_status: 'syncing' }));
    expect([LIST, DETAIL, integrationKeys.lists()].map(isStale)).toEqual([false, false, false]);
  });
});

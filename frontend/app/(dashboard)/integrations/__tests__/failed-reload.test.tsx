// frontend/app/(dashboard)/integrations/__tests__/failed-reload.test.tsx
//
// A reload of the stores that fails (2026-12-31). An error took the place of the list, and with it of
// the open form for new API keys: a merchant who came back from the store's window with the keys
// found the page saying "Failed to load integrations", and what they had typed was gone.

import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const mocks = vi.hoisted(() => ({
  stores: { data: undefined, isLoading: false, error: null } as {
    data?: { integrations: object[]; total: number };
    isLoading: boolean;
    error: Error | null;
  },
  refetch: vi.fn(),
}));

vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams() }));
vi.mock('@/lib/context/shopify-embedded', () => ({ useShopifyEmbedded: () => ({ isEmbedded: false }) }));
vi.mock('@/lib/api/integrations', () => ({
  getAllSyncStatus: () => Promise.resolve({ any_syncing: false, integrations: [] }),
}));
vi.mock('@/lib/hooks/use-integrations', () => ({
  useIntegrations: () => ({ ...mocks.stores, refetch: mocks.refetch }),
}));
vi.mock('@/components/features/integrations/IntegrationsList', () => ({
  IntegrationsList: () => <input aria-label="Consumer key" />,
}));
vi.mock('@/components/features/integrations/ConnectPlatformCard', () => ({ ConnectPlatformCard: () => null }));
vi.mock('@/components/features/integrations/diagnostic-panel', () => ({ DiagnosticPanel: () => null }));

import IntegrationsPage from '../page';

const page = () => (
  <QueryClientProvider client={new QueryClient()}>
    <IntegrationsPage />
  </QueryClientProvider>
);
const NOT_LOADED = 'Failed to load integrations. Please try again.';

beforeEach(() => mocks.refetch.mockClear());

it('leaves what is being typed on a card, and says that the page could not be updated', () => {
  const data = { integrations: [{ id: 'int-1', platform: 'woocommerce', status: 'error' }], total: 1 };
  mocks.stores = { data, isLoading: false, error: null };
  const { rerender } = render(page());
  fireEvent.change(screen.getByLabelText('Consumer key'), { target: { value: 'ck_typed' } });

  mocks.stores = { data, isLoading: false, error: new Error('Failed to fetch') };
  rerender(page());

  expect(screen.getByLabelText<HTMLInputElement>('Consumer key').value).toBe('ck_typed');
  expect(screen.queryByText(NOT_LOADED)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  expect(mocks.refetch).toHaveBeenCalledTimes(1);
});

it('says that nothing could be loaded when there is nothing to show', () => {
  mocks.stores = { data: undefined, isLoading: false, error: new Error('Failed to fetch') };
  render(page());

  expect(screen.getByText(NOT_LOADED)).toBeTruthy();
  expect(screen.queryByLabelText('Consumer key')).toBeNull();
});

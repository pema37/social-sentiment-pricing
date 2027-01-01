// frontend/app/(dashboard)/integrations/__tests__/platforms-in-the-admin.test.tsx
//
// Inside the Shopify admin the integrations page has no "Connect Shopify" card (2026-12-23): the
// card asks for a myshopify.com address. A store in error made it appear, since only an active
// store takes its platform off the list. Outside the admin the page is as before.

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const mocks = vi.hoisted(() => ({
  isEmbedded: false,
  integrations: [] as Array<{ id: string; platform: string; status: string }>,
}));

vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams() }));
vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span role="img" aria-label={alt} />;
  },
}));
vi.mock('@/lib/context/shopify-embedded', () => ({ useShopifyEmbedded: () => ({ isEmbedded: mocks.isEmbedded }) }));
vi.mock('@/lib/api/integrations', () => ({
  getAllSyncStatus: () => Promise.resolve({ any_syncing: false, integrations: [] }),
}));
vi.mock('@/lib/hooks/use-integrations', () => ({
  useIntegrations: () => ({
    data: { integrations: mocks.integrations, total: mocks.integrations.length },
    isLoading: false,
    error: null,
  }),
  useInitOAuth: () => ({ mutate: vi.fn(), isPending: false, isError: false, error: null }),
}));
vi.mock('@/components/features/integrations/IntegrationsList', () => ({
  IntegrationsList: () => <div>the stores</div>,
}));
vi.mock('@/components/features/integrations/diagnostic-panel', () => ({ DiagnosticPanel: () => null }));
vi.mock('@/components/features/integrations/sync-progress-banner', () => ({ SyncProgressBanner: () => null }));

import IntegrationsPage from '../page';

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <IntegrationsPage />
    </QueryClientProvider>
  );
}

beforeEach(() => {
  mocks.isEmbedded = false;
  mocks.integrations = [{ id: 'int-1', platform: 'shopify', status: 'error' }];
});

describe('the platforms the integrations page offers', () => {
  it('leaves Shopify out inside the Shopify admin', () => {
    mocks.isEmbedded = true;
    renderPage();

    expect(screen.getByText('the stores')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Connect Shopify' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Connect WooCommerce' })).toBeTruthy();
  });

  it('offers both outside it', () => {
    renderPage();

    expect(screen.getByRole('button', { name: 'Connect Shopify' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Connect WooCommerce' })).toBeTruthy();
  });

  it.each([
    [true, 'WooCommerce'],
    [false, 'Shopify or WooCommerce'],
  ])('asks an account without a store for one it offers (in the admin: %s)', (isEmbedded, platforms) => {
    mocks.isEmbedded = isEmbedded;
    mocks.integrations = [];
    renderPage();

    expect(
      screen.getByText(`Connect your ${platforms} store to sync products and send approved prices to it.`)
    ).toBeTruthy();
  });
});

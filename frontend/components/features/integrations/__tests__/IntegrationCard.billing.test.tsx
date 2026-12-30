// frontend/components/features/integrations/__tests__/IntegrationCard.billing.test.tsx
//
// BUG-986: Shopify bills the account's plan in one of the account's stores. Neither disconnecting
// that store here nor deleting it ends the charge, and nothing said so. The card of a Shopify store
// now does, while the merchant is asked to confirm either.

import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { Integration } from '@/types/integration';

vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span role="img" aria-label={alt} />;
  },
}));

vi.mock('@/lib/hooks/use-integrations', () => ({
  useDisconnectIntegration: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTriggerSync: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncStatus: () => ({ data: undefined }),
  useInitOAuth: () => ({ mutate: vi.fn(), isPending: false }),
  useProductLinks: () => ({ data: undefined }),
}));

import { IntegrationCard } from '../IntegrationCard';

const STILL_BILLED =
  'If you pay for ActualPrice in this store, Shopify goes on billing it until you uninstall ActualPrice there.';

function store(platform: Integration['platform'], status: Integration['status']): Integration {
  return {
    id: 'int-1',
    user_id: 'user-1',
    platform,
    store_url: 'demo-store.example',
    store_name: 'Demo Store',
    status,
    error_message: null,
    scopes: [],
    last_sync_at: null,
    sync_status: 'idle',
    products_synced: 3,
    settings: {},
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  };
}

function click(button: string): void {
  fireEvent.click(screen.getByRole('button', { name: button }));
}

describe('What the card says of the billing before a store is removed (BUG-986)', () => {
  it.each([
    ['Disconnect', 'active'],
    ['Delete', 'disconnected'],
  ] as const)('%s of a Shopify store: says that Shopify goes on billing it, only while confirming', (button, status) => {
    render(<IntegrationCard integration={store('shopify', status)} />);
    expect(screen.queryByText(STILL_BILLED)).toBeNull();

    click(button);
    expect(screen.getByRole('button', { name: 'Confirm' })).toBeTruthy();
    expect(screen.getByText(STILL_BILLED)).toBeTruthy();

    click('Cancel');
    expect(screen.queryByText(STILL_BILLED)).toBeNull();
  });

  it.each([
    ['Disconnect', 'active'],
    ['Delete', 'disconnected'],
  ] as const)('%s of a WooCommerce store: says nothing of Shopify', (button, status) => {
    render(<IntegrationCard integration={store('woocommerce', status)} />);

    click(button);

    expect(screen.getByRole('button', { name: 'Confirm' })).toBeTruthy();
    expect(screen.queryByText(/Shopify goes on billing/)).toBeNull();
  });
});

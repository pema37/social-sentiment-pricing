// frontend/components/features/integrations/__tests__/IntegrationCard.embedded.test.tsx
//
// "Reconnect this store" inside the Shopify admin (2026-12-23). For the store the app is open in,
// the card asks the embedded sign-in to connect it (session.connectStore(), as the Reconnect banner
// does): Shopify then sends the merchant back into the admin. POST /oauth/init, which every other
// store still uses, ends on the integrations page outside the admin, where an embedded merchant is
// not signed in. The start's progress and failure show on the card: the banner may not be there yet.

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { ShopifyEmbeddedState } from '@/lib/context/shopify-embedded';
import type { InstallProgress } from '@/lib/domain/embedded-session';
import type { Integration } from '@/types/integration';

const mocks = vi.hoisted(() => ({
  embedded: {} as unknown,
  connectStore: vi.fn(),
  initOAuth: { mutate: vi.fn(), isPending: false, isError: false, error: null as unknown },
}));

vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span role="img" aria-label={alt} />;
  },
}));

vi.mock('@/lib/context/shopify-embedded', () => ({ useShopifyEmbedded: () => mocks.embedded }));

vi.mock('@/lib/hooks/use-integrations', () => ({
  useDisconnectIntegration: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTriggerSync: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncStatus: () => ({ data: undefined }),
  useInitOAuth: () => mocks.initOAuth,
  useProductLinks: () => ({ data: undefined }),
  useConnectWooCommerce: () => ({ mutate: vi.fn(), isPending: false, isError: false, error: null }),
}));

import { IntegrationCard } from '../IntegrationCard';

const THE_ADMINS_STORE = 'int-1';

function storeInError(overrides: Partial<Integration> = {}): Integration {
  return {
    id: THE_ADMINS_STORE,
    user_id: 'user-1',
    platform: 'shopify',
    store_url: 'demo.myshopify.com',
    store_name: 'Demo Store',
    status: 'error',
    error_message: 'Stored credentials are invalid. Please reconnect.',
    scopes: [],
    last_sync_at: null,
    sync_status: 'idle',
    products_synced: 3,
    settings: {},
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  };
}

function inTheAdmin(install: InstallProgress = { phase: 'idle', failure: null }): void {
  const session: Partial<ShopifyEmbeddedState['session']> = {
    status: 'ready',
    shop: 'demo.myshopify.com',
    session: {
      shop: 'demo.myshopify.com',
      integrationId: THE_ADMINS_STORE,
      integrationStatus: 'error',
      needsReconnect: true,
      claimIntegrationId: null,
    },
    install,
    connectStore: mocks.connectStore,
  };
  mocks.embedded = { mode: 'embedded', isEmbedded: true, shopDomain: 'demo.myshopify.com', session };
}

function reconnectButton(): HTMLButtonElement {
  return screen.getByRole('button', { name: /Reconnect this store|Redirecting to/ }) as HTMLButtonElement;
}

beforeEach(() => {
  mocks.connectStore.mockReset();
  mocks.initOAuth.mutate.mockReset();
  mocks.initOAuth.isPending = false;
  mocks.initOAuth.isError = false;
  mocks.initOAuth.error = null;
  inTheAdmin();
});

describe('Reconnect in the Shopify admin', () => {
  it('connects the store the app is open in through the embedded sign-in', () => {
    render(<IntegrationCard integration={storeInError()} />);

    fireEvent.click(reconnectButton());

    expect(mocks.connectStore).toHaveBeenCalledTimes(1);
    expect(mocks.initOAuth.mutate).not.toHaveBeenCalled();
  });

  it("starts the OAuth of the account's other Shopify store as before", () => {
    render(<IntegrationCard integration={storeInError({ id: 'int-2', store_url: 'other.myshopify.com' })} />);

    fireEvent.click(reconnectButton());

    expect(mocks.connectStore).not.toHaveBeenCalled();
    expect(mocks.initOAuth.mutate).toHaveBeenCalledWith({ platform: 'shopify', store_url: 'other.myshopify.com' });
  });

  it('asks for new keys for a WooCommerce store, as before', () => {
    render(
      <IntegrationCard
        integration={storeInError({ id: 'int-3', platform: 'woocommerce', store_url: 'https://shop.example.com' })}
      />
    );

    fireEvent.click(reconnectButton());

    expect(screen.getByRole('dialog', { name: 'Reconnect WooCommerce' })).toBeTruthy();
    expect(mocks.connectStore).not.toHaveBeenCalled();
    expect(mocks.initOAuth.mutate).not.toHaveBeenCalled();
  });

  it('says that Shopify is being opened, and takes no second click', () => {
    inTheAdmin({ phase: 'starting', failure: null });
    render(<IntegrationCard integration={storeInError()} />);

    expect(reconnectButton().textContent).toBe('Redirecting to Shopify…');
    expect(reconnectButton().disabled).toBe(true);
  });

  it('shows why it did not start, with the button for another try', () => {
    inTheAdmin({ phase: 'failed', failure: 'rate_limited' });
    render(<IntegrationCard integration={storeInError()} />);

    expect(screen.getByRole('alert').textContent).toBe(
      'Could not reconnect this store: Too many attempts. Wait a minute, then try again.'
    );
    expect(reconnectButton().disabled).toBe(false);
  });

  it("does not show the admin store's progress on another store's card", () => {
    inTheAdmin({ phase: 'failed', failure: 'rate_limited' });
    render(<IntegrationCard integration={storeInError({ id: 'int-2', store_url: 'other.myshopify.com' })} />);

    expect(screen.queryByRole('alert')).toBeNull();
    expect(reconnectButton().textContent).toBe('↻ Reconnect this store');
  });
});

describe('A disconnected store inside the admin', () => {
  const disconnected = { status: 'disconnected' as const, error_message: null };

  it("offers Connect again for a WooCommerce store, and not for Shopify's: that leads out of the admin", () => {
    const { rerender } = render(<IntegrationCard integration={storeInError(disconnected)} />);
    expect(screen.queryByRole('button', { name: 'Connect again' })).toBeNull();

    rerender(
      <IntegrationCard
        integration={storeInError({ ...disconnected, platform: 'woocommerce', store_url: 'https://shop.example.com' })}
      />
    );
    expect(screen.getByRole('button', { name: 'Connect again' })).toBeTruthy();
  });
});

describe('Reconnect outside the admin', () => {
  it('starts the OAuth, whatever the session of the context holds', () => {
    inTheAdmin();
    mocks.embedded = { ...(mocks.embedded as ShopifyEmbeddedState), mode: 'standalone', isEmbedded: false };
    render(<IntegrationCard integration={storeInError()} />);

    fireEvent.click(reconnectButton());

    expect(mocks.connectStore).not.toHaveBeenCalled();
    expect(mocks.initOAuth.mutate).toHaveBeenCalledTimes(1);
  });
});

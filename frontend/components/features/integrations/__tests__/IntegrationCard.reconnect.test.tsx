// frontend/components/features/integrations/__tests__/IntegrationCard.reconnect.test.tsx
//
// BUG-493: an integration in "error" status shows its error and a "↻ Reconnect this store"
// button, which starts the platform's OAuth (POST /api/v1/integrations/oauth/init). Three
// problems with it:
// - It was offered for a platform the frontend does not know (getPlatformConfig null, BUG-476).
//   The backend's OAuthInitRequest only takes shopify or woocommerce, so the click got a 422.
// - A failed init request showed nothing on the card: useInitOAuth has no onError, the card
//   never read isError, and the app-wide mutation toast goes through sonner, whose <Toaster />
//   is not mounted. The click looked like it did nothing.
// - Its pending label said "Redirecting to Shopify…" for every platform.
// The button is now offered only for a known platform, a failed request shows its message on
// the card, and the pending label names the integration's platform.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import type { Integration } from '@/types/integration';
import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';

// The API may send a platform outside the EcommercePlatform union, so the fixture types it loosely.
type IntegrationFromApi = Omit<Integration, 'platform'> & { platform: unknown };

const mocks = vi.hoisted(() => ({
  initOAuth: {
    mutate: vi.fn(),
    isPending: false,
    isError: false,
    error: null as unknown,
  },
}));

vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span role="img" aria-label={alt} />;
  },
}));

vi.mock('@/lib/hooks/use-integrations', () => ({
  useDisconnectIntegration: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTriggerSync: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncStatus: () => ({ data: undefined }),
  useInitOAuth: () => mocks.initOAuth,
  useProductLinks: () => ({ data: undefined }),
}));

import { IntegrationCard } from '../IntegrationCard';

const STORE_ERROR = 'Your store refused the saved credentials.';

function integrationOn(platform: unknown, overrides: Partial<Omit<Integration, 'platform'>> = {}): Integration {
  const fromApi: IntegrationFromApi = {
    id: 'int-1',
    user_id: 'user-1',
    platform,
    store_url: 'demo.myshopify.com',
    store_name: 'Demo Store',
    status: 'error',
    error_message: STORE_ERROR,
    scopes: [],
    last_sync_at: null,
    sync_status: 'idle',
    products_synced: 3,
    settings: {},
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  };
  // The card's prop type promises an EcommercePlatform; the API response does not.
  return fromApi as Integration;
}

function reconnectButton(): HTMLElement | null {
  return screen.queryByRole('button', { name: /Reconnect this store|Redirecting to/ });
}

beforeEach(() => {
  mocks.initOAuth.mutate.mockReset();
  mocks.initOAuth.isPending = false;
  mocks.initOAuth.isError = false;
  mocks.initOAuth.error = null;
});

describe('IntegrationCard reconnect (BUG-493)', () => {
  it.each([
    ['shopify', 'demo.myshopify.com'],
    ['woocommerce', 'https://shop.example.com'],
  ])('offers to reconnect a %s store in error, and starts its OAuth', (platform, storeUrl) => {
    render(<IntegrationCard integration={integrationOn(platform, { store_url: storeUrl })} />);

    const button = reconnectButton();
    expect(button?.textContent).toBe('↻ Reconnect this store');
    fireEvent.click(button as HTMLElement);

    expect(mocks.initOAuth.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.initOAuth.mutate).toHaveBeenCalledWith({ platform, store_url: storeUrl });
  });

  it.each([
    ['a platform the frontend does not know yet', 'bigcommerce'],
    ['an empty string', ''],
    ['null', null],
    ['the inherited key "constructor"', 'constructor'],
  ])('does not offer to reconnect an unknown platform: %s', (_case, platform) => {
    render(<IntegrationCard integration={integrationOn(platform)} />);

    expect(reconnectButton()).toBeNull();
    // The store's error and the card's other actions are still there.
    expect(screen.getByText(STORE_ERROR)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Disconnect' })).toBeTruthy();
    expect(mocks.initOAuth.mutate).not.toHaveBeenCalled();
  });

  it.each([
    ['shopify', 'Redirecting to Shopify…'],
    ['woocommerce', 'Redirecting to WooCommerce…'],
  ])('names the %s platform while the request is pending', (platform, label) => {
    mocks.initOAuth.isPending = true;
    render(<IntegrationCard integration={integrationOn(platform)} />);

    const button = reconnectButton();
    expect(button?.textContent).toBe(label);
    expect(button?.hasAttribute('disabled')).toBe(true);
  });

  it.each(['shopify', 'woocommerce'])('shows why the reconnect request failed, for %s', (platform) => {
    mocks.initOAuth.isError = true;
    mocks.initOAuth.error = new ApiError(400, 'This store is already connected', ErrorCodes.VALIDATION_ERROR, {
      detail: 'This store is already connected',
    });
    render(<IntegrationCard integration={integrationOn(platform)} />);

    expect(screen.getByRole('alert').textContent).toBe('Could not reconnect this store: This store is already connected');
    // The button is back, for another try.
    expect(reconnectButton()?.textContent).toBe('↻ Reconnect this store');
  });

  it('shows a failure without a server message too (no answer from the server)', () => {
    mocks.initOAuth.isError = true;
    mocks.initOAuth.error = new ApiError(0, '');
    render(<IntegrationCard integration={integrationOn('shopify')} />);

    expect(screen.getByRole('alert').textContent).toBe('Could not reconnect this store: Unable to connect to the server');
  });

  it('shows no failure before a reconnect is tried, or while one is pending', () => {
    const view = render(<IntegrationCard integration={integrationOn('shopify')} />);
    expect(screen.queryByRole('alert')).toBeNull();

    mocks.initOAuth.isPending = true;
    view.rerender(<IntegrationCard integration={integrationOn('shopify')} />);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('offers no reconnect for a store that is not in error, as before', () => {
    render(<IntegrationCard integration={integrationOn('shopify', { status: 'active', error_message: null })} />);
    expect(reconnectButton()).toBeNull();
  });
});

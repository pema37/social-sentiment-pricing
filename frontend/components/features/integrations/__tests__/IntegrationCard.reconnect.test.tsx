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
//
// BUG-503 (R8-F1, 2026-12-16): for WooCommerce (an API-key platform) the button called the same
// OAuth init, which sets the integration to "disconnected" and sends the browser to the store's
// WP admin with no way back. It now opens WooCommerceConnectModal with the store's URL filled in
// (read-only) and its name, and the modal's submit stores the new keys on this integration.
// Shopify still starts its OAuth. These tests asserted the old WooCommerce OAuth call, its
// "Redirecting to WooCommerce…" label and its init failure; those rows are now Shopify only.
//
// R8-F1: the card shows the stored error through integrationErrorText, so the fixture's
// error_message is one of the backend's merchant sentences (shown as it is); a code and an
// unknown text are tested at the end.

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
  connectWoo: {
    mutate: vi.fn(),
    isPending: false,
    isError: false,
    error: null as Error | null,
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
  useConnectWooCommerce: () => mocks.connectWoo,
}));

import { IntegrationCard } from '../IntegrationCard';

const STORE_ERROR = 'Stored credentials are invalid. Please reconnect.';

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
  mocks.connectWoo.mutate.mockReset();
  mocks.connectWoo.isPending = false;
  mocks.connectWoo.isError = false;
  mocks.connectWoo.error = null;
});

// Beside another active store of its platform a disconnected one could only be deleted (2026-12-31):
// the page offers no platform that has an active store.
describe('IntegrationCard of a disconnected store', () => {
  const disconnected = { status: 'disconnected' as const, error_message: null };
  const again = () => screen.queryByRole('button', { name: 'Connect again' });

  it('connects a Shopify store again, and says why when that fails', () => {
    const { rerender } = render(<IntegrationCard integration={integrationOn('shopify', disconnected)} />);

    fireEvent.click(again() as HTMLElement);
    expect(mocks.initOAuth.mutate).toHaveBeenCalledExactlyOnceWith({
      platform: 'shopify',
      store_url: 'demo.myshopify.com',
    });
    expect(screen.queryByRole('alert')).toBeNull();

    mocks.initOAuth.isError = true;
    mocks.initOAuth.error = new Error('Too many stores');
    rerender(<IntegrationCard integration={integrationOn('shopify', { ...disconnected })} />);
    expect(screen.getByRole('alert').textContent).toMatch(/^Could not connect this store: /);
  });

  it('asks for the keys of a WooCommerce store', () => {
    render(<IntegrationCard integration={integrationOn('woocommerce', disconnected)} />);

    fireEvent.click(again() as HTMLElement);
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(mocks.initOAuth.mutate).not.toHaveBeenCalled();
  });

  it('offers it neither for a platform the app does not know nor for a connected store', () => {
    render(<IntegrationCard integration={integrationOn('bigcommerce', disconnected)} />);
    render(<IntegrationCard integration={integrationOn('shopify')} />);

    expect(again()).toBeNull();
  });
});

describe('IntegrationCard reconnect (BUG-493)', () => {
  it.each([
    ['shopify', 'demo.myshopify.com'],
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
  ])('names the %s platform while the request is pending', (platform, label) => {
    mocks.initOAuth.isPending = true;
    render(<IntegrationCard integration={integrationOn(platform)} />);

    const button = reconnectButton();
    expect(button?.textContent).toBe(label);
    expect(button?.hasAttribute('disabled')).toBe(true);
  });

  it.each(['shopify'])('shows why the reconnect request failed, for %s', (platform) => {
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

describe('IntegrationCard reconnect for WooCommerce (BUG-503)', () => {
  const WOO_URL = 'https://shop.example.com';

  function wooInError(overrides: Partial<Omit<Integration, 'platform'>> = {}): Integration {
    return integrationOn('woocommerce', { store_url: WOO_URL, store_name: 'Example Shop', ...overrides });
  }

  it('opens the WooCommerce form for this store instead of starting an OAuth', () => {
    render(<IntegrationCard integration={wooInError()} />);
    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.click(reconnectButton() as HTMLElement);

    expect(mocks.initOAuth.mutate).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog', { name: 'Reconnect WooCommerce' });
    expect(dialog).toBeTruthy();
    const url = screen.getByLabelText('Store URL') as HTMLInputElement;
    expect(url.value).toBe(WOO_URL);
    expect(url.readOnly).toBe(true);
    expect((screen.getByLabelText(/Store Name/) as HTMLInputElement).value).toBe('Example Shop');
    // Never a "Redirecting to WooCommerce…" label: nothing leaves the app.
    expect(reconnectButton()?.textContent).toBe('↻ Reconnect this store');
  });

  it('sends the new keys for the same store, which updates this integration', () => {
    render(<IntegrationCard integration={wooInError()} />);
    fireEvent.click(reconnectButton() as HTMLElement);

    fireEvent.change(screen.getByLabelText('Consumer Key'), { target: { value: 'ck_0123456789abcdef' } });
    fireEvent.change(screen.getByLabelText('Consumer Secret'), { target: { value: 'cs_0123456789abcdef' } });
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect Store' }));

    expect(mocks.connectWoo.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.connectWoo.mutate.mock.calls[0][0]).toEqual({
      store_url: WOO_URL,
      store_name: 'Example Shop',
      consumer_key: 'ck_0123456789abcdef',
      consumer_secret: 'cs_0123456789abcdef',
    });
    expect(mocks.initOAuth.mutate).not.toHaveBeenCalled();
  });

  it('keeps an unnamed store unnamed', () => {
    render(<IntegrationCard integration={wooInError({ store_name: null })} />);
    fireEvent.click(reconnectButton() as HTMLElement);
    expect((screen.getByLabelText(/Store Name/) as HTMLInputElement).value).toBe('');
  });

  it('closes the form on Cancel, and the card is as it was', () => {
    render(<IntegrationCard integration={wooInError()} />);
    fireEvent.click(reconnectButton() as HTMLElement);
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByText(STORE_ERROR)).toBeTruthy();
    expect(mocks.connectWoo.mutate).not.toHaveBeenCalled();
  });

  it('shows a refused reconnect in the form', () => {
    mocks.connectWoo.isError = true;
    mocks.connectWoo.error = new Error('Invalid API credentials. Please verify your consumer key and secret.');
    render(<IntegrationCard integration={wooInError()} />);
    fireEvent.click(reconnectButton() as HTMLElement);

    expect(screen.getByText('Invalid API credentials. Please verify your consumer key and secret.')).toBeTruthy();
  });
});

describe('IntegrationCard stored error text (R8-F1)', () => {
  it('turns the refused-credentials code into a sentence, and keeps the reconnect action', () => {
    render(
      <IntegrationCard
        integration={integrationOn('shopify', { error_message: 'CREDENTIALS_INVALID_RECONNECT_REQUIRED' })}
      />
    );

    expect(screen.queryByText('CREDENTIALS_INVALID_RECONNECT_REQUIRED')).toBeNull();
    expect(screen.getByText(/ActualPrice can't use the saved credentials of your store\. Reconnect this store/)).toBeTruthy();
    expect(reconnectButton()?.textContent).toBe('↻ Reconnect this store');
  });

  it('shows a generic sentence for an exception text', () => {
    const raw = 'IntegrityError: duplicate key value violates unique constraint "uq_links"';
    render(<IntegrationCard integration={integrationOn('shopify', { error_message: raw })} />);

    expect(screen.queryByText(raw)).toBeNull();
    expect(
      screen.getByText('Something went wrong with this store connection. Try again; if it keeps happening, contact support.')
    ).toBeTruthy();
    expect(reconnectButton()).not.toBeNull();
  });

  it('shows no error box for a blank stored error', () => {
    render(<IntegrationCard integration={integrationOn('shopify', { error_message: '  ' })} />);
    expect(reconnectButton()).toBeNull();
  });
});

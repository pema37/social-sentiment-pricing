// frontend/components/features/integrations/__tests__/IntegrationCard.platform.test.tsx
//
// BUG-476: IntegrationCard looked the platform up in PLATFORM_CONFIGS and read config.logo /
// config.name straight away. For a platform the frontend does not know (one the backend adds
// before the frontend does) the lookup was undefined and the card threw "Cannot read properties
// of undefined (reading 'logo')" while rendering. IntegrationsList renders one card per
// integration, so one such integration took down the whole /integrations page. An inherited
// Object key ('constructor', 'toString', '__proto__') did not throw, but showed "Object" /
// "toString" / nothing as the platform name, with a logo that has no src. The card now shows a
// generic icon and "Unknown platform" for any platform without a config, like the detail page.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import type { Integration } from '@/types/integration';

// The API may send a platform outside the EcommercePlatform union, so the fixture types it loosely.
type IntegrationFromApi = Omit<Integration, 'platform'> & { platform: unknown };

const mocks = vi.hoisted(() => ({
  syncMutate: vi.fn(),
  disconnectMutateAsync: vi.fn(),
}));

vi.mock('next/image', () => ({
  default: function MockImage({ src, alt }: { src: string; alt: string }) {
    return <span role="img" aria-label={alt} data-src={src} data-testid="next-image" />;
  },
}));

vi.mock('@/lib/hooks/use-integrations', () => ({
  useDisconnectIntegration: () => ({ mutateAsync: mocks.disconnectMutateAsync, isPending: false }),
  useTriggerSync: () => ({ mutate: mocks.syncMutate, isPending: false }),
  useSyncStatus: () => ({ data: undefined }),
  useInitOAuth: () => ({ mutate: vi.fn(), isPending: false }),
  useProductLinks: () => ({ data: undefined }),
}));

import { ErrorBoundary } from '@/components/ui';
import { IntegrationCard } from '../IntegrationCard';
import { IntegrationsList } from '../IntegrationsList';

function integrationOn(
  platform: unknown,
  overrides: Partial<Omit<Integration, 'platform'>> = {},
): Integration {
  const fromApi: IntegrationFromApi = {
    id: 'int-1',
    user_id: 'user-1',
    platform,
    store_url: 'demo-store.example',
    store_name: 'Demo Store',
    status: 'active',
    error_message: null,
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

/** The platform name line under the store name in a card header. */
function platformNameText(storeName = 'Demo Store'): string | null {
  const heading = screen.getByRole('heading', { level: 3, name: storeName });
  return heading.nextElementSibling?.textContent ?? null;
}

const UNKNOWN_PLATFORMS: ReadonlyArray<readonly [string, unknown]> = [
  ['a platform the frontend does not know yet', 'bigcommerce'],
  ['an empty string', ''],
  ['null', null],
  ['a number', 42],
  ['the inherited key "constructor"', 'constructor'],
  ['the inherited key "toString"', 'toString'],
  ['the inherited key "__proto__"', '__proto__'],
];

describe('IntegrationCard platform display (BUG-476)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it.each([
    ['shopify', 'Shopify', '/logos/shopify.svg'],
    ['woocommerce', 'WooCommerce', '/logos/woocommerce.svg'],
  ])('shows the %s logo and name', (platform, name, logo) => {
    render(<IntegrationCard integration={integrationOn(platform)} />);

    expect(screen.getByRole('img', { name }).getAttribute('data-src')).toBe(logo);
    expect(platformNameText()).toBe(name);
    expect(screen.queryByRole('img', { name: 'Unknown platform' })).toBeNull();
  });

  it.each(UNKNOWN_PLATFORMS)('shows a generic name and icon instead of crashing for %s', (_label, platform) => {
    render(<IntegrationCard integration={integrationOn(platform)} />);

    expect(platformNameText()).toBe('Unknown platform');
    expect(screen.getByRole('img', { name: 'Unknown platform' }).tagName.toLowerCase()).toBe('svg');
    // No next/image is rendered with an undefined logo.
    expect(screen.queryByTestId('next-image')).toBeNull();
  });

  it('keeps the rest of the card working for an unknown platform', async () => {
    mocks.disconnectMutateAsync.mockResolvedValue(undefined);
    render(<IntegrationCard integration={integrationOn('bigcommerce')} />);

    expect(screen.getByText('active').textContent).toBe('active');
    expect(screen.getByText('Products Synced').nextElementSibling?.textContent).toBe('3');
    expect(screen.getByText('Last Sync').nextElementSibling?.textContent).toBe('Never');

    fireEvent.click(screen.getByRole('button', { name: 'Sync Now' }));
    expect(mocks.syncMutate).toHaveBeenCalledTimes(1);
    expect(mocks.syncMutate).toHaveBeenCalledWith({ integrationId: 'int-1', syncType: 'full' });

    fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    expect(mocks.disconnectMutateAsync).toHaveBeenCalledTimes(1);
    expect(mocks.disconnectMutateAsync).toHaveBeenCalledWith('int-1');
    // The confirm step closes once the removal settles.
    expect(await screen.findByRole('button', { name: 'Disconnect' })).toBeTruthy();
  });

  it('keeps the other cards in the list when one integration has an unknown platform', () => {
    // As on /integrations: the dashboard layout wraps every page in this ErrorBoundary, and a
    // card that throws replaces the whole page with its "Something went wrong" box.
    render(
      <ErrorBoundary>
        <IntegrationsList
          integrations={[
            integrationOn('shopify', { id: 'int-1', store_name: 'Shopify Store' }),
            integrationOn('bigcommerce', { id: 'int-2', store_name: 'Mystery Store' }),
            integrationOn('woocommerce', { id: 'int-3', store_name: 'Woo Store' }),
          ]}
        />
      </ErrorBoundary>,
    );

    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getAllByRole('article')).toHaveLength(3);
    expect(platformNameText('Shopify Store')).toBe('Shopify');
    expect(platformNameText('Mystery Store')).toBe('Unknown platform');
    expect(platformNameText('Woo Store')).toBe('WooCommerce');
  });
});

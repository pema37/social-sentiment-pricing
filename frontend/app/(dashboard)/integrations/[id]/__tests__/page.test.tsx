// frontend/app/(dashboard)/integrations/[id]/__tests__/page.test.tsx
//
// BUG-099: the integration detail page looked the platform up in PLATFORM_CONFIGS and read
// config.logo / config.name straight away. For a platform the frontend does not know (one the
// backend adds before the frontend does, or a bad stored value) the lookup is undefined and the
// whole page crashed with "Cannot read properties of undefined (reading 'logo')". A value that is
// an inherited Object key ('constructor', 'toString', '__proto__') did not crash, but showed
// "Object" / "toString" / nothing as the platform name with no logo. The page now shows a generic
// name and icon for any platform it has no config for, and the rest of the page keeps working.
//
// BUG-617 follow-up (2026-12-21): the error box printed integration.error_message as stored, so a
// merchant could read "CREDENTIALS_INVALID_RECONNECT_REQUIRED" or an exception's text. It now shows
// the sentence lib/domain/integration-errors.ts gives, as the integration card does.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import type { Integration } from '@/types/integration';
import {
  GENERIC_INTEGRATION_ERROR,
  RECONNECT_REQUIRED_SENTENCE,
} from '@/lib/domain/integration-errors';

// The API may send a platform outside the EcommercePlatform union, so the fixture types it loosely.
type IntegrationFromApi = Omit<Integration, 'platform'> & { platform: unknown };

const mocks = vi.hoisted(() => ({
  integration: undefined as unknown,
  push: vi.fn(),
  syncMutate: vi.fn(),
  disconnectMutate: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useParams: () => ({ id: 'int-1' }),
  useRouter: () => ({ push: mocks.push }),
}));

vi.mock('next/image', () => ({
  default: function MockImage({ src, alt }: { src: string; alt: string }) {
    return <span role="img" aria-label={alt} data-src={src} data-testid="next-image" />;
  },
}));

vi.mock('@/lib/hooks/use-integrations', () => ({
  useIntegration: () => ({ data: mocks.integration, isLoading: false, error: null }),
  useSyncStatus: () => ({ data: undefined }),
  useSyncLogs: () => ({ data: undefined }),
  useProductLinks: () => ({ data: undefined }),
  useTriggerSync: () => ({ mutate: mocks.syncMutate, isPending: false }),
  useDisconnectIntegration: () => ({ mutate: mocks.disconnectMutate, isPending: false }),
}));

import IntegrationDetailPage from '../page';

function integrationOn(platform: unknown): IntegrationFromApi {
  return {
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
  };
}

/** The platform name line under the store name in the header card. */
function platformNameText(): string | null {
  const heading = screen.getByRole('heading', { level: 1, name: 'Demo Store' });
  return heading.nextElementSibling?.textContent ?? null;
}

describe('IntegrationDetailPage platform display (BUG-099)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.integration = undefined;
  });

  it.each([
    ['shopify', 'Shopify', '/logos/shopify.svg'],
    ['woocommerce', 'WooCommerce', '/logos/woocommerce.svg'],
  ])('shows the %s logo and name', (platform, name, logo) => {
    mocks.integration = integrationOn(platform);
    render(<IntegrationDetailPage />);

    expect(screen.getByRole('img', { name }).getAttribute('data-src')).toBe(logo);
    expect(platformNameText()).toBe(name);
  });

  it.each([
    ['a platform the frontend does not know yet', 'bigcommerce'],
    ['an empty string', ''],
    ['null', null],
    ['a number', 42],
    ['the inherited key "constructor"', 'constructor'],
    ['the inherited key "toString"', 'toString'],
    ['the inherited key "__proto__"', '__proto__'],
  ])('shows a generic name and icon instead of crashing for %s', (_label, platform) => {
    mocks.integration = integrationOn(platform);
    render(<IntegrationDetailPage />);

    expect(platformNameText()).toBe('Unknown platform');
    expect(screen.getByRole('img', { name: 'Unknown platform' }).tagName.toLowerCase()).toBe('svg');
    // No next/image is rendered with an undefined logo.
    expect(screen.queryByTestId('next-image')).toBeNull();
  });

  it('keeps the rest of the page working for an unknown platform', () => {
    mocks.integration = integrationOn('bigcommerce');
    render(<IntegrationDetailPage />);

    expect(screen.getByText('active').textContent).toBe('active');
    expect(screen.getByText('Products Synced').nextElementSibling?.textContent).toBe('3');
    expect(screen.getByText('Last Sync').nextElementSibling?.textContent).toBe('Never');

    fireEvent.click(screen.getByRole('button', { name: /sync now/i }));
    expect(mocks.syncMutate).toHaveBeenCalledTimes(1);
    expect(mocks.syncMutate).toHaveBeenCalledWith({ integrationId: 'int-1', syncType: 'full' });

    fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));
    expect(screen.getByRole('heading', { name: 'Disconnect Demo Store?' })).toBeTruthy();
  });
});

describe('IntegrationDetailPage error text', () => {
  /** The red error box: the last paragraph of the header card, or null when there is none. */
  function errorBoxText(): string | null {
    const box = document.querySelector('.bg-red-50');
    return box?.textContent ?? null;
  }

  it('says what to do when the store refused the saved credentials', () => {
    mocks.integration = { ...integrationOn('shopify'), error_message: 'CREDENTIALS_INVALID_RECONNECT_REQUIRED' };
    render(<IntegrationDetailPage />);

    expect(errorBoxText()).toBe(RECONNECT_REQUIRED_SENTENCE);
    expect(document.body.textContent).not.toContain('CREDENTIALS_INVALID');
  });

  it('never shows an exception text', () => {
    mocks.integration = {
      ...integrationOn('woocommerce'),
      error_message: 'Failed for https://shop.example/wp-json: SSLError(CERTIFICATE_VERIFY_FAILED)',
    };
    render(<IntegrationDetailPage />);

    expect(errorBoxText()).toBe(GENERIC_INTEGRATION_ERROR);
    expect(document.body.textContent).not.toContain('SSLError');
  });

  it('shows a sentence the backend writes for the merchant as it is', () => {
    mocks.integration = { ...integrationOn('shopify'), error_message: 'Sync was interrupted. Please try again.' };
    render(<IntegrationDetailPage />);

    expect(errorBoxText()).toBe('Sync was interrupted. Please try again.');
  });

  it('shows no box without an error', () => {
    mocks.integration = integrationOn('shopify');
    render(<IntegrationDetailPage />);

    expect(errorBoxText()).toBeNull();
  });
});

// frontend/components/features/integrations/__tests__/IntegrationCard.last-sync.test.tsx
//
// BUG-505: the card's "Last Sync" printed lib/utils formatRelativeTime's literal 'Invalid date'
// for a last_sync_at that does not parse. The call site is now guarded: a missing value still
// reads "Never", an unreadable one "Date unknown", and a readable one prints as before.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { Integration } from '@/types/integration';

// The API may send an off-contract last_sync_at, so the fixture types it loosely.
type IntegrationFromApi = Omit<Integration, 'last_sync_at'> & { last_sync_at: unknown };

vi.mock('next/image', () => ({
  default: function MockImage({ src, alt }: { src: string; alt: string }) {
    return <span role="img" aria-label={alt} data-src={src} />;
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

const NOW = new Date('2026-12-10T12:00:00Z');

function integrationSyncedAt(lastSyncAt: unknown): Integration {
  const fromApi: IntegrationFromApi = {
    id: 'int-1',
    user_id: 'user-1',
    platform: 'shopify',
    store_url: 'demo-store.myshopify.com',
    store_name: 'Demo Store',
    status: 'active',
    error_message: null,
    scopes: [],
    last_sync_at: lastSyncAt,
    sync_status: 'idle',
    products_synced: 3,
    settings: {},
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  };
  // The card's prop type promises a string or null; the API response does not.
  return fromApi as Integration;
}

function lastSyncText(): string | null {
  return screen.getByText('Last Sync').nextElementSibling?.textContent ?? null;
}

describe('IntegrationCard Last Sync (BUG-505)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('prints a readable time as before', () => {
    render(<IntegrationCard integration={integrationSyncedAt('2026-12-10T10:00:00Z')} />);
    expect(lastSyncText()).toBe('2h ago');
  });

  it.each([
    ['null', null],
    ['undefined', undefined],
    ['an empty string', ''],
  ])('keeps "Never" for %s', (_label, value) => {
    render(<IntegrationCard integration={integrationSyncedAt(value)} />);
    expect(lastSyncText()).toBe('Never');
  });

  it.each([
    ['an unparseable string', 'garbage'],
    ['a blank string', '   '],
    ['an out-of-range ISO string', '2026-13-45T99:00:00Z'],
    // A number would print a 1970 date through new Date(n); an API timestamp is never a number.
    ['a number', 1765000000],
  ])('shows "Date unknown" for %s, never "Invalid date" or 1970', (_label, value) => {
    render(<IntegrationCard integration={integrationSyncedAt(value)} />);
    const text = lastSyncText();
    expect(text).toBe('Date unknown');
    expect(text).not.toMatch(/invalid|1970/i);
  });
});

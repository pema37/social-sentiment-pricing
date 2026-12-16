// frontend/app/(dashboard)/competitors/[id]/__tests__/page.timestamps.test.tsx
//
// BUG-481 on the competitor detail page. Its footer showed
// "Added {formatDistanceToNow(new Date(competitor.created_at))}": a missing, empty or unparseable
// created_at threw RangeError "Invalid time value" (date-fns 4) and the page crashed; a null one
// showed "Added almost 57 years ago" (the 1970 epoch). Each tracked product's card did the same
// with a non-empty last_price_update that does not parse. Both now show text instead.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { Competitor, CompetitorProduct } from '@/types';

// The API can send these dates as anything whatever the types say, so the fixtures allow it.
type CompetitorFromApi = Omit<Competitor, 'created_at'> & { created_at: unknown };
type CompetitorProductFromApi = Omit<CompetitorProduct, 'last_price_update'> & {
  last_price_update: unknown;
};

const mocks = vi.hoisted(() => ({
  competitor: undefined as unknown,
  products: [] as unknown[],
}));

vi.mock('next/navigation', () => ({
  useParams: () => ({ id: 'comp-1' }),
}));

vi.mock('@/lib/hooks/use-competitors', () => ({
  useCompetitor: () => ({ data: mocks.competitor, isLoading: false, error: null }),
  useCompetitorProducts: () => ({ data: { items: mocks.products }, isLoading: false }),
  useUpdateCompetitor: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateCompetitorProduct: () => ({ mutateAsync: vi.fn(), isPending: false }),
  // CompetitorProductCard's actions.
  useDeleteCompetitorProduct: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useScrapeCompetitorPrice: () => ({ mutate: vi.fn(), isPending: false }),
}));

import CompetitorDetailPage from '../page';

const NOW = new Date('2026-12-11T18:00:00Z');
const CREATED = '2026-12-10T09:30:00Z'; // a day and a half before NOW

function competitorWith(createdAt: unknown): CompetitorFromApi {
  return {
    id: 'comp-1',
    user_id: 'user-1',
    name: 'Acme',
    website: null,
    description: null,
    scraping_config: null,
    is_active: true,
    scrape_frequency_minutes: 60,
    last_scraped_at: null,
    consecutive_failures: 0,
    created_at: createdAt,
    updated_at: '2026-12-10T09:30:00Z',
  };
}

function trackedProduct(id: string, name: string, lastPriceUpdate: unknown): CompetitorProductFromApi {
  return {
    id,
    product_id: 'prod-1',
    competitor_id: 'comp-1',
    competitor_product_name: name,
    competitor_product_url: 'https://acme.example/widget',
    competitor_sku: null,
    currency: 'USD',
    match_confidence: '1.0',
    notes: null,
    is_active: true,
    current_price: '18.50',
    last_price_update: lastPriceUpdate,
    price_available: true,
    created_at: CREATED,
    updated_at: CREATED,
  };
}

/** The page still shows the competitor itself. */
function expectCompetitorShown() {
  screen.getByRole('heading', { level: 1, name: 'Acme' });
  screen.getByRole('heading', { level: 2, name: 'Tracked Products' });
}

describe('CompetitorDetailPage dates (BUG-481)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
    mocks.competitor = competitorWith(CREATED);
    mocks.products = [];
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ['null', null],
    ['missing', undefined],
    ['an empty string', ''],
    ['not a date', 'garbage'],
    ['an ISO string with out-of-range fields', '2026-13-45T99:00:00Z'],
  ])('shows "Added on an unknown date" when created_at is %s', (_case, createdAt) => {
    mocks.competitor = competitorWith(createdAt);

    render(<CompetitorDetailPage />);

    expectCompetitorShown();
    screen.getByText('Added on an unknown date');
    expect(screen.queryByText(/^Added .* ago$/)).toBeNull();
  });

  it('shows how long ago a valid created_at was', () => {
    render(<CompetitorDetailPage />);

    expectCompetitorShown();
    screen.getByText('Added 1 day ago');
  });

  it('lists every tracked product when one has a last_price_update that does not parse', () => {
    mocks.products = [
      trackedProduct('cp-bad', 'Widget with a bad date', 'garbage'),
      trackedProduct('cp-good', 'Widget with a good date', '2026-12-11T15:00:00Z'),
      trackedProduct('cp-never', 'Widget never updated', null),
    ];

    render(<CompetitorDetailPage />);

    expectCompetitorShown();
    screen.getByText('Widget with a bad date');
    screen.getByText('Widget with a good date');
    screen.getByText('Widget never updated');
    screen.getByText('Price updated at an unknown time');
    screen.getByText('Price updated about 3 hours ago');
    expect(screen.getAllByText(/^Price updated/)).toHaveLength(2);
  });
});

// frontend/components/features/competitors/__tests__/CompetitorProductCard.timestamps.test.tsx
//
// BUG-481: the card showed "Price updated {formatDistanceToNow(new Date(last_price_update))}"
// whenever last_price_update was truthy. A non-empty value that does not parse threw RangeError
// "Invalid time value" (date-fns 4) while rendering, which took down the competitor page that
// lists the cards. Such a value now reads "Price updated at an unknown time". A null or empty
// last_price_update (never updated) still shows no line.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { CompetitorProduct } from '@/types';

// The API can send last_price_update as anything whatever the type says, so the fixture allows it.
type CompetitorProductFromApi = Omit<CompetitorProduct, 'last_price_update'> & {
  last_price_update: unknown;
};

vi.mock('@/lib/hooks/use-competitors', () => ({
  useDeleteCompetitorProduct: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useScrapeCompetitorPrice: () => ({ mutate: vi.fn(), isPending: false }),
}));

import { CompetitorProductCard } from '../CompetitorProductCard';

const NOW = new Date('2026-12-11T18:00:00Z');

function productWith(lastPriceUpdate: unknown): CompetitorProduct {
  const fromApi: CompetitorProductFromApi = {
    id: 'cp-1',
    product_id: 'prod-1',
    competitor_id: 'comp-1',
    competitor_product_name: 'Acme Widget XL',
    competitor_product_url: 'https://acme.example/widget-xl',
    competitor_sku: null,
    currency: 'USD',
    match_confidence: '1.0',
    notes: null,
    is_active: true,
    current_price: '18.50',
    last_price_update: lastPriceUpdate,
    price_available: true,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  };
  // The card's prop type promises a string or null; the API response does not.
  return fromApi as CompetitorProduct;
}

function renderCard(lastPriceUpdate: unknown) {
  return render(
    <CompetitorProductCard competitorProduct={productWith(lastPriceUpdate)} competitorName="Acme" />
  );
}

describe('CompetitorProductCard last_price_update (BUG-481)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ['not a date', 'garbage'],
    ['an ISO string with out-of-range fields', '2026-13-45T99:00:00Z'],
    ['blank', '   '],
  ])('shows "Price updated at an unknown time" when last_price_update is %s', (_case, value) => {
    renderCard(value);

    screen.getByText('Acme Widget XL');
    screen.getByText('USD 18.50');
    screen.getByText('Price updated at an unknown time');
    expect(screen.queryByText(/^Price updated .* ago$/)).toBeNull();
  });

  it.each([
    ['null', null],
    ['missing', undefined],
    ['an empty string', ''],
  ])('shows no update line when last_price_update is %s', (_case, value) => {
    renderCard(value);

    screen.getByText('Acme Widget XL');
    expect(screen.queryByText(/^Price updated/)).toBeNull();
  });

  it('shows how long ago a valid last_price_update was', () => {
    renderCard('2026-12-11T15:00:00Z');

    screen.getByText('Price updated about 3 hours ago');
  });
});

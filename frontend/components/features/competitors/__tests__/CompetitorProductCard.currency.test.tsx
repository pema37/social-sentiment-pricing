// frontend/components/features/competitors/__tests__/CompetitorProductCard.currency.test.tsx
//
// BUG-625: a price in euros was subtracted from one in Canadian dollars, and "your price" always had
// a "$". The two are compared only in one currency, or when the store's is not known.

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { CompetitorProduct } from '@/types';

vi.mock('@/lib/hooks/use-competitors', () => ({
  useDeleteCompetitorProduct: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useScrapeCompetitorPrice: () => ({ mutate: vi.fn(), isPending: false }),
}));

import { CompetitorProductCard } from '../CompetitorProductCard';

function show(currency: string, storeCurrency?: string | null, yourPrice?: string) {
  const product: CompetitorProduct = {
    id: 'cp-1',
    product_id: 'prod-1',
    competitor_id: 'comp-1',
    competitor_product_name: 'Acme Mug',
    competitor_product_url: 'https://acme.example/mug',
    competitor_sku: null,
    currency,
    match_confidence: '1.0',
    notes: null,
    is_active: true,
    current_price: '8.00',
    last_price_update: null,
    price_available: true,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    store_currency: storeCurrency,
  };
  return render(<CompetitorProductCard competitorProduct={product} yourPrice={yourPrice} />);
}

const NOT_COMPARED = /^Not compared with your price/;

describe('CompetitorProductCard and currencies (BUG-625)', () => {
  it('compares two prices in one currency', () => {
    show('CAD', 'CAD', '10.00');

    screen.getByText('CAD 8.00');
    screen.getByText('CAD 10.00');
    expect(screen.getByText('Difference').parentElement?.textContent).toBe('Difference+2.00(+25.0%)');
    expect(screen.queryByText(NOT_COMPARED)).toBeNull();
  });

  it('does not compare prices in two currencies, and says so', () => {
    const { unmount } = show('EUR', 'CAD', '10.00');

    screen.getByText('EUR 8.00');
    screen.getByText('CAD 10.00');
    expect(screen.getByText(NOT_COMPARED).textContent).toBe('Not compared with your price: your store sells in CAD.');
    expect(screen.queryByText('Difference')).toBeNull();

    // The competitor's page lists its products without the merchant's price.
    unmount();
    show('EUR', 'CAD');
    screen.getByText(NOT_COMPARED);
  });

  it.each([null, undefined])('compares as before while the store has not said its currency (%s)', (unknown) => {
    show('EUR', unknown, '10.00');

    screen.getByText('$10.00');
    screen.getByText('Difference');
    expect(screen.queryByText(NOT_COMPARED)).toBeNull();
  });

  it('shows a price whose currency nobody has said as a number, and compares it', () => {
    show('', 'CAD', '10.00');

    screen.getByText('8.00');
    screen.getByText('Difference');
    expect(screen.queryByText(NOT_COMPARED)).toBeNull();
  });
});

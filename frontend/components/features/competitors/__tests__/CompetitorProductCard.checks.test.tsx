// frontend/components/features/competitors/__tests__/CompetitorProductCard.checks.test.tsx
//
// BUG-1146: each linked page is read once a day. The card says when that failed and why, and that a price which could
// not be read again for a week is left out of recommendations. The merchant can type in today's price.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import type { CompetitorProduct } from '@/types';

const update = vi.hoisted(() => ({ mutate: vi.fn(), isPending: false }));

vi.mock('@/lib/hooks/use-competitors', () => ({
  useDeleteCompetitorProduct: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useScrapeCompetitorPrice: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateCompetitorProduct: () => update,
}));

import { CompetitorProductCard } from '../CompetitorProductCard';

function renderCard(looks: Partial<CompetitorProduct>) {
  const product: CompetitorProduct = {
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
    last_price_update: null,
    price_available: true,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...looks,
  };
  return render(<CompetitorProductCard competitorProduct={product} competitorName="Acme" />);
}

describe('CompetitorProductCard and the daily look at the page (BUG-1146)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-12-31T18:00:00Z'));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('says when a look failed, and why', () => {
    renderCard({ last_checked_at: '2026-12-31T15:00:00Z', last_check_error: 'HTTP 403' });

    screen.getByText('Its page gave no price about 3 hours ago: HTTP 403');
    expect(screen.queryByText(/recommendations/)).toBeNull();
  });

  it('says that a price which is too old is left out of recommendations', () => {
    renderCard({ last_checked_at: null, last_check_error: 'HTTP 403', price_too_old: true });

    screen.getByText('Its page gave no price at an unknown time: HTTP 403');
    screen.getByText(
      "Not read again for more than 7 days: recommendations leave this price out. Refresh it, or type in today's price."
    );
  });

  it('says nothing after a look that went well, or before the first one', () => {
    renderCard({ last_checked_at: '2026-12-31T15:00:00Z', last_check_error: null, price_too_old: false });
    renderCard({});

    expect(screen.queryByText(/gave no price|Not read again/)).toBeNull();
  });
});

describe("typing in today's price", () => {
  const field = () => screen.queryByLabelText<HTMLInputElement>('Their price today (USD)');

  beforeEach(() => {
    update.mutate.mockReset();
    renderCard({});
    expect(field()).toBeNull();
    fireEvent.click(screen.getByTitle('Type in the price'));
  });

  it('sends the price, and closes once it is stored', () => {
    fireEvent.change(field()!, { target: { value: '19.95' } });
    fireEvent.submit(field()!.form!); // not a click: happy-dom takes 19.95 for no multiple of 0.01

    expect(update.mutate).toHaveBeenCalledExactlyOnceWith(
      { id: 'cp-1', data: { current_price: '19.95' } },
      { onSuccess: expect.any(Function) }
    );
    expect(field()).not.toBeNull(); // still there: a price that is refused can be corrected

    act(() => update.mutate.mock.calls[0][1].onSuccess());
    expect(field()).toBeNull();
  });

  it.each(['', '0', '-3', '1.999'])('does not send %j', (value) => {
    fireEvent.change(field()!, { target: { value } });
    fireEvent.click(screen.getByText('Save'));

    expect(update.mutate).not.toHaveBeenCalled();
  });

  it('closes without sending anything', () => {
    fireEvent.click(screen.getByText('Cancel'));

    expect(field()).toBeNull();
    expect(update.mutate).not.toHaveBeenCalled();
  });
});

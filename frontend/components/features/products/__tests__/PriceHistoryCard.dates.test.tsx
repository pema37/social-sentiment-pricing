// frontend/components/features/products/__tests__/PriceHistoryCard.dates.test.tsx

/**
 * BUG-505: the card's formatDate was `new Date(value).toLocaleDateString(...)`. It prints
 * through formatLocaleDate (lib/domain/dates.ts) now. A change with no date, or one the card
 * cannot read, shows the card's dash for a missing value (lib/domain/price-history.ts already
 * left such a date out of its rows), and a readable date, with its time, exactly as the old call
 * printed it.
 */

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

const mocks = vi.hoisted(() => ({ entries: [] as unknown[] }));

vi.mock('@/lib/hooks/use-products', () => ({
  usePriceHistory: () => ({ data: mocks.entries, isLoading: false }),
}));

import { PriceHistoryCard } from '@/components/features/products/PriceHistoryCard';

const CREATED_AT = '2026-12-10T09:30:00Z';

/** What the card printed for a readable date before BUG-505 (its old formatDate). */
function printedBefore(value: string): string {
  return new Date(value).toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

/** Text as testing-library's default normalizer reads it (white space collapsed). */
function collapsed(text: string): string {
  return text.replace(/\s+/g, ' ').trim();
}

/** One change as the API sends it (Decimals as text), with `dates` as its timestamp (left out: missing). */
function apiEntry(dates: Record<string, unknown>) {
  return {
    id: 'ph-1',
    product_id: 'p-1',
    old_price: '24.99',
    new_price: '29.99',
    change_percent: '20.01',
    change_reason: 'manual',
    ...dates,
  };
}

describe('PriceHistoryCard change dates (BUG-505)', () => {
  it.each([
    ['no date', '—', { created_at: null }],
    ['a missing date', '—', {}],
    ['an empty date', '—', { created_at: '' }],
    ['a date it cannot read', '—', { created_at: 'not a date' }],
    ['a readable date', printedBefore(CREATED_AT), { created_at: CREATED_AT }],
  ])('prints %s as "%s"', (_label, expected, dates) => {
    mocks.entries = [apiEntry(dates)];
    const view = render(<PriceHistoryCard productId="p-1" currency={undefined} />);

    expect(screen.getByText('$29.99')).toBeTruthy();
    expect(screen.getByText(collapsed(expected)).textContent).toBe(expected);
    expect(view.container.textContent).not.toMatch(/Invalid Date|1969|1970/);
  });

  it('still prints the time of a readable date', () => {
    mocks.entries = [apiEntry({ created_at: CREATED_AT })];
    render(<PriceHistoryCard productId="p-1" currency={undefined} />);

    const shown = screen.getByText(collapsed(printedBefore(CREATED_AT))).textContent ?? '';
    expect(shown).toMatch(/\d{2}:\d{2}/);
  });
});

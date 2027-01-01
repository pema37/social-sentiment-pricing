// frontend/components/features/products/__tests__/AutoPricingCard.timestamps.test.tsx
//
// BUG-492: the card's "Last Updated" row printed product.updated_at with
// new Date(value).toLocaleDateString('en-US', ...), unguarded: "Invalid Date" for a value that
// does not parse, and the 1970 epoch ("Dec 31, 1969" west of UTC) for null. It now
// shows "Unknown". A valid timestamp reads exactly as before.

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { Product } from '@/types/product';

vi.mock('@/lib/hooks/use-products', () => ({
  useToggleAutoPricing: () => ({ mutate: vi.fn(), isPending: false }),
}));

import { AutoPricingCard } from '../AutoPricingCard';

// The API may send anything in place of a timestamp, so the fixture types it loosely.
type ProductFromApi = Omit<Product, 'updated_at'> & { updated_at?: unknown };

function product(updatedAt: unknown): Product {
  const fromApi: ProductFromApi = {
    id: 'p-1',
    user_id: 'u-1',
    name: 'Blue Mug',
    is_active: true,
    base_price: 20,
    current_price: 24,
    sentiment_multiplier: 0.2,
    auto_pricing_enabled: true,
    keywords: [],
    created_at: '2026-01-05T12:00:00Z',
    updated_at: updatedAt,
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as Product;
}

function lastUpdated(): string | null {
  return screen.getByText('Last Updated').nextElementSibling?.textContent ?? null;
}

// BUG-1160: "Prices will automatically adjust based on sentiment analysis": they follow the recommendations.
it('says what Auto-Pricing does, while it is on', () => {
  const on = product('2026-12-10T12:00:00Z');
  const { container, rerender } = render(<AutoPricingCard product={on} />);
  expect(container.textContent).toContain('Price recommendations for this product can be applied without asking you');
  rerender(<AutoPricingCard product={{ ...on, auto_pricing_enabled: false }} />);
  expect(container.textContent).not.toContain('without asking you');
});

describe('AutoPricingCard "Last Updated"', () => {
  it('prints a valid timestamp exactly as before', () => {
    // Noon on Dec 10 in the runner's time zone, as the API sends it (UTC ISO 8601): its local day
    // is Dec 10 in every zone, so the literal holds wherever the test runs.
    const value = new Date(2026, 11, 10, 12).toISOString();
    render(<AutoPricingCard product={product(value)} />);

    expect(lastUpdated()).toBe(
      new Date(value).toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' })
    );
    expect(lastUpdated()).toBe('Dec 10, 2026');
  });

  it.each([
    ['"garbage" (it showed "Invalid Date")', 'garbage'],
    ['an empty string (it showed "Invalid Date")', ''],
    ['null (it showed "Dec 31, 1969")', null],
    ['a missing updated_at (it showed "Invalid Date")', undefined],
  ])('shows "Unknown" for %s', (_case, value) => {
    render(<AutoPricingCard product={product(value)} />);
    expect(lastUpdated()).toBe('Unknown');
  });
});

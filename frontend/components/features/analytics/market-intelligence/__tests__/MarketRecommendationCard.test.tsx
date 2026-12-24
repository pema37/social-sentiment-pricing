// frontend/components/features/analytics/market-intelligence/__tests__/MarketRecommendationCard.test.tsx
//
// 2026-12-21: a recommendation without a risk level (the backend sends "unknown") was shown in
// the amber of a medium risk.
// 2026-12-23 (BUG-653): its prices were printed with "$" whatever the merchant's currency.

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MarketRecommendationCard } from '@/components/features/analytics/market-intelligence/MarketIntelligencePanels';
import type { MarketRecommendation } from '@/lib/api/market-intelligence';

function recommendation(risk_level: string, currency = 'USD'): MarketRecommendation {
  return {
    recommended_price: 1104.5,
    currency,
    confidence: 0.8,
    price_range_low: 990,
    price_range_high: 1210,
    risk_level,
    strategy: 'Premium hold',
    reasoning: '',
    key_factors: [],
    price_change_percent: 4.5,
    sources_used: 2,
  };
}

describe('MarketRecommendationCard', () => {
  it.each([
    ['unknown', 'text-muted-foreground'],
    ['moderate', 'text-muted-foreground'],
    ['low', 'text-emerald-600'],
    ['medium', 'text-amber-600'],
    ['high', 'text-red-600'],
  ])('shows a %s risk in the colour %s', (risk, colour) => {
    render(<MarketRecommendationCard recommendation={recommendation(risk)} />);

    expect(screen.getByText(risk).className).toContain(colour);
  });

  it.each([
    ['USD', '$1,104.50', '$990.00', '$1,210.00'],
    ['EUR', '€1,104.50', '€990.00', '€1,210.00'],
    ['GBP', '£1,104.50', '£990.00', '£1,210.00'],
    ['CAD', 'CA$1,104.50', 'CA$990.00', 'CA$1,210.00'],
  ])('prints the price and its range in %s', (currency, price, low, high) => {
    render(<MarketRecommendationCard recommendation={recommendation('low', currency)} />);

    expect(screen.getByText(price)).toBeTruthy();
    expect(screen.getByText(low)).toBeTruthy();
    expect(screen.getByText(high)).toBeTruthy();
  });
});

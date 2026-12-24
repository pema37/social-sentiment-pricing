// frontend/components/features/pricing/visual/__tests__/RecommendationCard.test.tsx
//
// 2026-12-21: a recommendation without a risk level (the backend sends "unknown") was shown in
// the yellow of a medium risk.

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { RecommendationCard } from '@/components/features/pricing/visual/RecommendationCard';
import type { PricingRecommendation } from '@/components/features/pricing/visual/types';

function recommendation(risk_level: string): PricingRecommendation {
  return {
    recommended_price: 26.99,
    currency: 'USD',
    confidence: 0.8,
    reasoning: '',
    price_change_percent: -10,
    strategy: 'decrease',
    risk_level,
    key_factors: [],
  };
}

describe('RecommendationCard', () => {
  it.each([
    ['unknown', 'text-muted-foreground'],
    ['moderate', 'text-muted-foreground'],
    ['low', 'text-emerald-600'],
    ['medium', 'text-yellow-600'],
    ['high', 'text-red-600'],
  ])('shows a %s risk in the colour %s', (risk, colour) => {
    render(<RecommendationCard recommendation={recommendation(risk)} />);

    expect(screen.getByText(`${risk.toUpperCase()} RISK`).className).toContain(colour);
  });
});

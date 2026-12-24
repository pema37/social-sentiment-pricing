// frontend/components/features/payments/__tests__/CurrentPlan.test.tsx

/**
 * The plan card names every subscription status the backend stores.
 *
 * The Shopify billing webhook stores 'frozen' when Shopify puts the app subscription on hold
 * (backend models/subscription.py SubscriptionStatus.FROZEN). The card showed it as "Inactive",
 * with no word on why (2026-12-10).
 */

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { Subscription, SubscriptionStatus } from '@/types/payment';

const mocks = vi.hoisted(() => ({ subscription: null as Subscription | null }));

vi.mock('@/lib/hooks/use-payments', () => ({
  useSubscription: () => ({ data: mocks.subscription, isLoading: false }),
}));

import { CurrentPlan } from '@/components/features/payments/CurrentPlan';

function renderWithStatus(status: SubscriptionStatus) {
  mocks.subscription = {
    tier: 'starter',
    name: 'Starter',
    status,
    monthly_price: '29',
    current_period_start: '2026-12-01T00:00:00Z',
    current_period_end: '2026-12-31T00:00:00Z',
    limits: { products: 100, competitors: 5, api_calls: 1000 },
    features: ['Daily price checks'],
  };
  render(<CurrentPlan />);
}

describe('CurrentPlan', () => {
  it('shows a subscription Shopify put on hold as on hold, and says why', () => {
    renderWithStatus('frozen');

    expect(screen.getByText('On Hold')).toBeTruthy();
    expect(screen.getByText('Subscription On Hold')).toBeTruthy();
    expect(screen.queryByText('Inactive')).toBeNull();
  });

  it('still shows a past-due subscription as past due', () => {
    renderWithStatus('past_due');

    expect(screen.getByText('Past Due')).toBeTruthy();
    expect(screen.getByText('Payment Past Due')).toBeTruthy();
    expect(screen.queryByText('Subscription On Hold')).toBeNull();
  });

  it.each([
    // Noon UTC: the same day from UTC-11 to UTC+11.
    ['readable', '2026-12-20T12:00:00Z', 'Dec 10, 2026 - Dec 20, 2026'],
    ['unreadable', 'not a date', 'Dec 10, 2026 - Date unknown'],
  ])('prints a %s period end as BUG-505 says', (_label, end, shown) => {
    renderWithStatus('active');
    mocks.subscription = {
      ...(mocks.subscription as Subscription),
      current_period_start: '2026-12-10T12:00:00Z',
      current_period_end: end,
    };
    const { container } = render(<CurrentPlan />);

    expect(container.textContent).toContain(shown);
    expect(container.textContent).not.toMatch(/Invalid Date|1969/);
  });
});

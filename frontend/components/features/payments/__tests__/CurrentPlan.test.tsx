// frontend/components/features/payments/__tests__/CurrentPlan.test.tsx

/**
 * The plan card says how the subscription stands.
 *
 * When Shopify puts the app subscription on hold, the backend answers with the free plan, and with
 * on_hold_tier (BUG-1114). Before, it answered with the free plan alone, and the card read "Free" and
 * "Active", with no word on why: its text for the status 'frozen' was never reached.
 */

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { Subscription, SubscriptionStatus } from '@/types/payment';

const mocks = vi.hoisted(() => ({ subscription: null as Subscription | null }));

vi.mock('@/lib/hooks/use-payments', () => ({
  useSubscription: () => ({ data: mocks.subscription, isLoading: false }),
}));

import { CurrentPlan } from '@/components/features/payments/CurrentPlan';

function renderWithStatus(status: SubscriptionStatus, fields: Partial<Subscription> = {}) {
  mocks.subscription = {
    tier: 'starter',
    name: 'Starter',
    status,
    monthly_price: '29',
    current_period_start: '2026-12-01T00:00:00Z',
    current_period_end: '2026-12-31T00:00:00Z',
    limits: { products: 100, competitors: 5, api_calls: 1000 },
    features: ['Daily price checks'],
    ...fields,
  };
  render(<CurrentPlan />);
}

describe('CurrentPlan', () => {
  it('shows a subscription Shopify put on hold as on hold, and says why', () => {
    renderWithStatus('active', {
      tier: 'free',
      current_period_start: null,
      billed_through: 'store',
      on_hold_tier: 'professional',
    });

    expect(screen.getByText('On Hold')).toBeTruthy();
    expect(screen.getByText('Subscription On Hold')).toBeTruthy();
    expect(screen.getByText(/^Shopify has put your Professional plan on hold/)).toBeTruthy();
    expect(screen.queryByText('Active')).toBeNull();
  });

  it.each<[string, Partial<Subscription>, string]>([
    ['a plan Shopify bills', { billed_through: 'store' }, 'Billed through Shopify'],
    ['the free plan while Shopify bills a store', { tier: 'free', billed_through: 'store' }, 'Billed through Shopify'],
    ['the free plan', { tier: 'free' }, 'Free plan - no billing'],
    ['a plan from an older backend', {}, 'No active billing period'],
  ])('says who bills %s that has no period', (_plan, fields, billing) => {
    renderWithStatus('active', { current_period_start: null, ...fields });

    expect(screen.getByText(billing)).toBeTruthy();
    expect(screen.getByText('Active')).toBeTruthy();
    expect(screen.queryByText('Subscription On Hold')).toBeNull();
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

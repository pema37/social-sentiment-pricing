// frontend/components/features/payments/__tests__/CurrentPlan.dates.test.tsx

/**
 * BUG-505: the billing period printed `new Date(value).toLocaleDateString(...)`, so a period date
 * that could not be read showed "Invalid Date". It prints through formatLocaleDate
 * (lib/domain/dates.ts) now: "N/A" for no date, "Date unknown" for one it cannot read, and a
 * readable date exactly as the old call printed it.
 */

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { Subscription } from '@/types/payment';

const mocks = vi.hoisted(() => ({ subscription: null as Subscription | null }));

vi.mock('@/lib/hooks/use-payments', () => ({
  useSubscription: () => ({ data: mocks.subscription, isLoading: false }),
}));

import { CurrentPlan } from '@/components/features/payments/CurrentPlan';

// Noon UTC: the same calendar day from UTC-11 to UTC+11.
const START = '2026-12-10T12:00:00Z';
const END = '2026-12-20T12:00:00Z';

/** What the card printed for a readable date before BUG-505 (its old formatDate). */
function printedBefore(value: string): string {
  return new Date(value).toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' });
}

/** Text as testing-library's default normalizer reads it (white space collapsed). */
function collapsed(text: string): string {
  return text.replace(/\s+/g, ' ').trim();
}

/** Renders the card for a subscription whose period fields are `period` (a field left out is missing). */
function renderPeriod(period: Record<string, unknown>) {
  mocks.subscription = {
    tier: 'starter',
    name: 'Starter',
    status: 'active',
    monthly_price: '29',
    limits: { products: 100, competitors: 5, api_calls: 1000 },
    features: [],
    ...period,
  } as unknown as Subscription;
  return render(<CurrentPlan />);
}

describe('CurrentPlan billing period dates (BUG-505)', () => {
  it.each([
    ['no end date', 'N/A', { current_period_start: START, current_period_end: null }],
    ['a missing end date', 'N/A', { current_period_start: START }],
    ['an empty end date', 'N/A', { current_period_start: START, current_period_end: '' }],
    ['an end date it cannot read', 'Date unknown', { current_period_start: START, current_period_end: 'not a date' }],
    ['a readable end date', printedBefore(END), { current_period_start: START, current_period_end: END }],
  ])('prints %s as "%s"', (_label, end, period) => {
    const view = renderPeriod(period);

    const expected = `${printedBefore(START)} - ${end}`;
    expect(screen.getByText(collapsed(expected)).textContent).toBe(expected);
    expect(view.container.textContent).not.toMatch(/Invalid Date|1969|1970/);
  });

  it('prints a start date it cannot read as "Date unknown", and the readable end as before', () => {
    const view = renderPeriod({ current_period_start: 'not a date', current_period_end: END });

    const expected = `Date unknown - ${printedBefore(END)}`;
    expect(screen.getByText(collapsed(expected)).textContent).toBe(expected);
    expect(view.container.textContent).not.toMatch(/Invalid Date|1969|1970/);
  });

  it('shows no period, and no 1969, when the subscription has no start date', () => {
    const view = renderPeriod({ current_period_start: null, current_period_end: null });

    expect(screen.getByText('No active billing period')).toBeTruthy();
    expect(view.container.textContent).not.toMatch(/Invalid Date|1969|1970|N\/A/);
  });
});

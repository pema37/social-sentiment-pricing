// frontend/components/features/payments/__tests__/PaymentHistory.dates.test.tsx

/**
 * BUG-505: each payment printed `new Date(created_at).toLocaleDateString(...)`, so a payment
 * with no date showed the 1970 epoch ("Dec 31, 1969" west of UTC) and one with a date that could
 * not be read showed "Invalid Date". It prints through formatLocaleDate (lib/domain/dates.ts)
 * now: "Date unknown" for both, and a readable date, with its time, exactly as the old call
 * printed it.
 */

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { Payment } from '@/types/payment';

const mocks = vi.hoisted(() => ({ payments: [] as Payment[] }));

vi.mock('@/lib/hooks/use-payments', () => ({
  usePaymentHistory: () => ({
    data: { payments: mocks.payments, total: mocks.payments.length },
    isLoading: false,
  }),
}));

import { PaymentHistory } from '@/components/features/payments/PaymentHistory';

const CREATED_AT = '2026-12-01T10:00:00Z';

/** What the list printed for a readable date before BUG-505 (its old formatDate). */
function printedBefore(value: string): string {
  return new Date(value).toLocaleDateString('en-US', {
    year: 'numeric',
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

/** A confirmed payment with `dates` as its timestamps (a field left out is missing). */
function payment(dates: Record<string, unknown>): Payment {
  return {
    id: 'pay-1',
    user_id: '',
    subscription_id: null,
    amount: '29.00',
    amount_raw: 2900000,
    currency: 'MNEE',
    status: 'confirmed',
    payment_type: 'subscription',
    txid: null,
    from_address: null,
    to_address: null,
    memo: null,
    description: null,
    expires_at: null,
    confirmed_at: null,
    ...dates,
  } as unknown as Payment;
}

describe('PaymentHistory payment dates (BUG-505)', () => {
  it.each([
    ['no date', 'Date unknown', { created_at: null, updated_at: null }],
    ['a missing date', 'Date unknown', {}],
    ['an empty date', 'Date unknown', { created_at: '', updated_at: '' }],
    ['a date it cannot read', 'Date unknown', { created_at: 'not a date', updated_at: 'not a date' }],
    ['a readable date', printedBefore(CREATED_AT), { created_at: CREATED_AT, updated_at: CREATED_AT }],
  ])('prints %s as "%s"', (_label, expected, dates) => {
    mocks.payments = [payment(dates)];
    const view = render(<PaymentHistory />);

    expect(screen.getByText(collapsed(expected)).textContent).toBe(expected);
    expect(view.container.textContent).not.toMatch(/Invalid Date|1969|1970/);
  });

  it('still prints the time of a readable date', () => {
    mocks.payments = [payment({ created_at: CREATED_AT, updated_at: CREATED_AT })];
    render(<PaymentHistory />);

    const shown = screen.getByText(collapsed(printedBefore(CREATED_AT))).textContent ?? '';
    expect(shown).toMatch(/\d{2}:\d{2}/);
  });
});

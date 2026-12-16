// frontend/components/features/payments/__tests__/PaymentHistory.test.tsx

/**
 * BUG-112: a payment whose status the list does not know is shown with a neutral label and
 * style. The API types `status` as any string (PaymentInfo in api-generated.ts); a status
 * missing from the list's table crashed the whole payment history.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { PaymentHistory } from '@/components/features/payments/PaymentHistory';

/** One payment as GET /api/v1/payments/history lists it (backend PaymentInfo). */
function apiPayment(id: string, status: unknown) {
  return {
    id,
    amount: '29.00',
    status,
    payment_type: 'subscription',
    created_at: '2026-12-01T10:00:00Z',
    transaction_hash: null,
    network: 'ethereum',
  };
}

function serveHistory(payments: ReturnType<typeof apiPayment>[]) {
  server.use(
    http.get('http://localhost:8000/api/v1/payments/history', () =>
      HttpResponse.json({ payments, total: payments.length, limit: 10, offset: 0 })
    )
  );
}

function renderHistory() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <PaymentHistory />
    </QueryClientProvider>
  );
}

/** The status badge that shows `label`. */
const badge = (label: string) => screen.getByText(label).closest('span') as HTMLElement;

describe('PaymentHistory payment statuses', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('shows a status it does not know with a neutral label and style, and the other payments', async () => {
    serveHistory([apiPayment('pay-1', 'chargeback'), apiPayment('pay-2', 'confirmed')]);
    renderHistory();

    expect(await screen.findByText('Chargeback')).toBeTruthy();
    expect(badge('Chargeback').className).toContain('bg-gray-100');
    expect(badge('Confirmed').className).toContain('bg-green-100');
  });

  it('shows a status with underscores as words', async () => {
    serveHistory([apiPayment('pay-1', 'partially_refunded')]);
    renderHistory();

    expect(await screen.findByText('Partially refunded')).toBeTruthy();
    expect(badge('Partially refunded').className).toContain('bg-gray-100');
  });

  it.each([
    ['an Object property name', 'constructor', 'Constructor'],
    ['another Object property name', '__proto__', 'Proto'],
    ['an empty status', '', 'Unknown'],
    ['no status', null, 'Unknown'],
  ])('shows %s as a neutral status', async (_label, status, expected) => {
    serveHistory([apiPayment('pay-1', status), apiPayment('pay-2', 'pending')]);
    renderHistory();

    expect(await screen.findByText(expected)).toBeTruthy();
    expect(badge(expected).className).toContain('bg-gray-100');
    expect(badge('Pending').className).toContain('bg-yellow-100');
  });

  it('still shows the statuses it knows with their own label and style', async () => {
    serveHistory([
      apiPayment('pay-1', 'pending'),
      apiPayment('pay-2', 'processing'),
      apiPayment('pay-3', 'confirmed'),
      apiPayment('pay-4', 'failed'),
      apiPayment('pay-5', 'expired'),
      apiPayment('pay-6', 'refunded'),
    ]);
    renderHistory();

    await screen.findByText('Pending');
    expect(badge('Processing').className).toContain('bg-blue-100');
    expect(badge('Failed').className).toContain('bg-red-100');
    expect(badge('Expired').className).toContain('bg-gray-100');
    expect(badge('Refunded').className).toContain('bg-purple-100');
  });
});

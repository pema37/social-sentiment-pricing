// frontend/components/features/payments/__tests__/PaymentHistory-check.test.tsx

/**
 * BUG-549: a merchant who closed the page before the payment was confirmed can ask for it again
 * in the payment history.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { PaymentHistory } from '@/components/features/payments/PaymentHistory';

const API = 'http://localhost:8000/api/v1/payments';
const TX = `0x${'ab'.repeat(32)}`;
const WAITING = {
  id: 'pay-1',
  amount: '29.00037',
  status: 'processing',
  payment_type: 'subscription',
  created_at: '2026-12-01T10:00:00Z',
  transaction_hash: TX as string | null,
  network: 'ethereum' as string | null,
};

let payment: typeof WAITING;
let questions: unknown[];

/** The server's answer to a confirmation; `status`: the payment's afterwards. */
function answerWith(status: string, message: string) {
  server.use(
    http.post(`${API}/pay-1/confirm`, async ({ request }) => {
      questions.push(await request.json());
      payment = { ...payment, status };
      return HttpResponse.json({ success: status === 'confirmed', message, payment_id: 'pay-1', payment_status: status });
    })
  );
}

async function renderHistory(change: Partial<typeof WAITING> = {}) {
  payment = { ...WAITING, ...change };
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <PaymentHistory />
    </QueryClientProvider>
  );
  await screen.findByText('29.00037 MNEE');
}

describe('PaymentHistory "Check again"', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    questions = [];
    server.use(
      http.get(`${API}/history`, () => HttpResponse.json({ payments: [payment], total: 1, limit: 10, offset: 0 }))
    );
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it.each([
    ['confirmed', 'Confirmed', 'Payment confirmed! Your Starter subscription is now active.'],
    ['failed', 'Failed', 'The transaction failed on Ethereum, so it transferred no MNEE.'],
  ])('confirms the payment with its transaction, and keeps the answer when it is then %s', async (status, label, text) => {
    answerWith(status, text);
    await renderHistory();

    fireEvent.click(screen.getByRole('button', { name: 'Check again' }));

    expect(await screen.findByText(label)).toBeTruthy();
    expect(screen.getByText(text)).toBeTruthy();
    expect(questions).toEqual([{ transaction_hash: TX, network: 'ethereum' }]);
    expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull();
  });

  it('can be asked again while the payment still waits', async () => {
    const text = 'Payment not confirmed yet. Try again in a few minutes.';
    answerWith('processing', text);
    await renderHistory();

    fireEvent.click(screen.getByRole('button', { name: 'Check again' }));

    expect(await screen.findByText(text)).toBeTruthy();
    expect(await screen.findByRole('button', { name: 'Check again' })).toBeTruthy();
  });

  it.each([
    ['a payment without a transaction', { transaction_hash: null }],
    ['a payment on BSV', { network: 'bsv' }],
    ['a payment on an unknown network', { network: null }],
    ['a confirmed payment', { status: 'confirmed' }],
    ['a failed payment', { status: 'failed' }],
  ])('is not offered for %s', async (_what, change) => {
    await renderHistory(change);
    expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull();
  });
});

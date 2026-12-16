// frontend/components/features/payments/__tests__/PaymentHistory-explorer.test.tsx

/**
 * FE-R2-5: the payment history linked every transaction to whatsonchain.com, a BSV explorer,
 * so an Ethereum payment's link led nowhere. A transaction now links to the explorer of its
 * payment's network (Etherscan for Ethereum), and to none when the network is not known: the
 * hash is shown without a link.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { PaymentHistory } from '@/components/features/payments/PaymentHistory';

const ETH_TX = `0x${'ab'.repeat(32)}`;
const SHOWN = `${ETH_TX.slice(0, 8)}...${ETH_TX.slice(-8)}`;

/** One payment as GET /api/v1/payments/history lists it (backend PaymentInfo). */
function apiPayment(network: unknown, transaction_hash: string | null = ETH_TX) {
  return {
    id: 'pay-1',
    amount: '29.00',
    status: 'confirmed',
    payment_type: 'subscription',
    created_at: '2026-12-01T10:00:00Z',
    transaction_hash,
    network,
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

describe('PaymentHistory transaction links', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('links an Ethereum transaction to Etherscan', async () => {
    serveHistory([apiPayment('ethereum')]);
    renderHistory();

    const link = (await screen.findByText(SHOWN)).closest('a');

    expect(link?.getAttribute('href')).toBe(`https://etherscan.io/tx/${ETH_TX}`);
    expect(link?.getAttribute('target')).toBe('_blank');
    expect(link?.getAttribute('rel')).toBe('noopener noreferrer');
  });

  it.each([
    ['no network', null],
    ['an unknown network', 'solana'],
  ])('shows the transaction without a link for %s', async (_label, network) => {
    serveHistory([apiPayment(network)]);
    renderHistory();

    const hash = await screen.findByText(SHOWN);

    expect(hash.closest('a')).toBeNull();
    expect(document.querySelector('a[href*="whatsonchain.com"]')).toBeNull();
    expect(screen.getByText('Transaction:')).toBeTruthy();
  });

  it('shows no transaction row for a payment without a transaction', async () => {
    serveHistory([apiPayment('ethereum', null)]);
    renderHistory();

    expect(await screen.findByText('Confirmed')).toBeTruthy();
    expect(screen.queryByText('Transaction:')).toBeNull();
    expect(document.querySelector('a')).toBeNull();
  });
});

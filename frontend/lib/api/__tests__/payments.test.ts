// frontend/lib/api/__tests__/payments.test.ts

/**
 * The MNEE payments API (lib/api/payments.ts): the network of a payment request, and the
 * network of a payment in the history, which says where its transaction can be looked up.
 *
 * - FE-R2-1 (auth-rv-5): a payment request named the network "bsv" when the caller named none,
 *   and came with HandCash/RelayX instructions; the backend accepts Ethereum only (BUG-337).
 * - FE-R2-5: the payment history linked every transaction to whatsonchain.com, a BSV explorer;
 *   the network of the payment (PaymentInfo.network) was dropped on the way.
 * - FE-R2-3 follow-up: what a confirmation's answer means for the transaction that was sent
 *   (confirmationOutcome).
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import {
  confirmationOutcome,
  downgradeToFree,
  getPayment,
  getPaymentHistory,
  getSubscription,
  paymentNetworkOf,
  subscribe,
  transactionExplorerUrl,
  type ConfirmationOutcome,
  type ConfirmPaymentResult,
} from '@/lib/api/payments';

const API = 'http://localhost:8000';
const ETH_TX = `0x${'ab'.repeat(32)}`;
const BSV_TX = 'cd'.repeat(32);

/** The body of every POST /api/v1/payments/subscribe the test sent. */
let subscribeBodies: unknown[] = [];

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  subscribeBodies = [];
  server.use(
    http.post(`${API}/api/v1/payments/subscribe`, async ({ request }) => {
      subscribeBodies.push(await request.json());
      return HttpResponse.json({
        payment_id: 'pay-1',
        amount: '29.00037',
        amount_raw: 2900037,
        recipient_address: '0x1111111111111111111111111111111111111111',
        memo: 'SSP-pay-1',
        expires_at: '2026-12-12T10:00:00Z',
        network: 'ethereum',
      });
    })
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('subscribe', () => {
  it('asks for an Ethereum payment when no network is named, with the MetaMask instructions', async () => {
    const request = await subscribe({ tier: 'starter' });

    expect(subscribeBodies).toEqual([{ tier: 'starter', billing_cycle: 'monthly', network: 'ethereum' }]);
    expect(request.instructions.step1).toBe('Click "Pay" to open MetaMask');
    expect(JSON.stringify(request.instructions)).not.toMatch(/BSV|HandCash|RelayX/);
  });

  it('sends the network the caller named', async () => {
    await subscribe({ tier: 'professional', network: 'ethereum' });

    expect(subscribeBodies).toEqual([{ tier: 'professional', billing_cycle: 'monthly', network: 'ethereum' }]);
  });
});

it('gives the amount of a payment request as the server sent it, in both forms', async () => {
  expect(await subscribe({ tier: 'starter' })).toMatchObject({ amount: '29.00037', amount_raw: 2900037 });
});

it('hands on what the merchant still has to do after a change to Free', async () => {
  const message = 'Your plan is Free now. Uninstall ActualPrice there to end the charge.';
  server.use(
    http.post(`${API}/api/v1/payments/downgrade-to-free`, () =>
      HttpResponse.json({ tier: 'free', status: 'active', product_limit: 5, products_used: 3, message })
    )
  );

  expect(await downgradeToFree()).toMatchObject({ tier: 'free', message });
});

it('hands on who bills the plan, and the plan that is on hold (BUG-1114)', async () => {
  const billing = { billed_through: 'store', on_hold_tier: 'professional' };
  server.use(
    http.get(`${API}/api/v1/payments/subscription`, () =>
      HttpResponse.json({ tier: 'free', status: 'active', product_limit: 5, products_used: 3, ...billing })
    )
  );

  expect(await getSubscription()).toMatchObject({ tier: 'free', ...billing });
});

it('reads a payment from its own path (it asked /payments/payments/{id}, a 404)', async () => {
  server.use(
    http.get(`${API}/api/v1/payments/pay-1`, () =>
      HttpResponse.json({
        id: 'pay-1',
        amount: '29.00037',
        status: 'processing',
        payment_type: 'subscription',
        created_at: '2026-12-01T10:00:00Z',
        transaction_hash: ETH_TX,
        network: 'ethereum',
      })
    )
  );

  expect(await getPayment('pay-1')).toMatchObject({ id: 'pay-1', amount: '29.00037', txid: ETH_TX });
});

describe('the network of a payment in the history', () => {
  function serveHistory(payments: Array<Record<string, unknown>>) {
    server.use(
      http.get(`${API}/api/v1/payments/history`, () =>
        HttpResponse.json({ payments, total: payments.length, limit: 20, offset: 0 })
      )
    );
  }

  const payment = (network: unknown) => ({
    id: 'pay-1',
    amount: '29.00',
    status: 'confirmed',
    payment_type: 'subscription',
    created_at: '2026-12-01T10:00:00Z',
    transaction_hash: ETH_TX,
    network,
  });

  it('is kept: the payment says which network its transaction was sent on', async () => {
    serveHistory([payment('ethereum')]);

    const { payments } = await getPaymentHistory();

    expect(paymentNetworkOf(payments[0])).toBe('ethereum');
    expect(payments[0].txid).toBe(ETH_TX);
  });

  it.each([
    ['not named', null],
    ['missing', undefined],
    ['not a text', 7],
    ['blank', '  '],
  ])('is null when it is %s', async (_label, network) => {
    serveHistory([payment(network)]);

    const { payments } = await getPaymentHistory();

    expect(paymentNetworkOf(payments[0])).toBeNull();
  });
});

describe('transactionExplorerUrl', () => {
  it('links an Ethereum transaction to Etherscan', () => {
    expect(transactionExplorerUrl(ETH_TX, 'ethereum')).toBe(`https://etherscan.io/tx/${ETH_TX}`);
    expect(transactionExplorerUrl(ETH_TX, ' Ethereum ')).toBe(`https://etherscan.io/tx/${ETH_TX}`);
  });

  it('links a BSV transaction to WhatsOnChain', () => {
    expect(transactionExplorerUrl(BSV_TX, 'bsv')).toBe(`https://whatsonchain.com/tx/${BSV_TX}`);
  });

  it.each([
    ['no network', null],
    ['an unknown network', 'solana'],
    ['an empty network', ''],
  ])('has no link for %s', (_label, network) => {
    expect(transactionExplorerUrl(ETH_TX, network)).toBeNull();
  });

  it('has no link without a transaction', () => {
    expect(transactionExplorerUrl('', 'ethereum')).toBeNull();
  });

  it('keeps the transaction inside the path', () => {
    expect(transactionExplorerUrl('a/b?c=d#e', 'ethereum')).toBe('https://etherscan.io/tx/a%2Fb%3Fc%3Dd%23e');
  });
});

/**
 * What a confirmation's answer (POST /api/v1/payments/{id}/confirm) means for the transaction
 * that was sent: the texts are the backend's (backend/services/payment/subscription_service.py).
 */
describe('confirmationOutcome', () => {
  const answer = (fields: Omit<ConfirmPaymentResult, 'payment_id'>): ConfirmPaymentResult => ({
    payment_id: 'pay-1',
    ...fields,
  });

  it.each<[string, ConfirmPaymentResult, ConfirmationOutcome]>([
    [
      'a confirmed payment',
      answer({ success: true, message: 'Payment confirmed! Your Starter subscription is now active.', payment_status: 'confirmed' }),
      'activated',
    ],
    [
      'a repeat with the transaction that confirmed it (an answer that was lost)',
      answer({ success: true, message: 'This payment is already confirmed with this transaction.', payment_status: 'confirmed' }),
      'activated',
    ],
    [
      'a payment confirmed with another transaction',
      answer({ success: false, message: 'Payment already confirmed', payment_status: 'confirmed' }),
      'confirmed-by-another',
    ],
    [
      'a transaction that cannot be checked yet',
      answer({ success: false, message: 'Payment not confirmed yet. Try again in a few minutes.', payment_status: 'processing' }),
      'pending',
    ],
    [
      'a "processing" answer with a text it does not know (it can still be confirmed again)',
      answer({ success: false, message: 'Still checking the transaction.', payment_status: 'processing' }),
      'pending',
    ],
    [
      'a transaction other than the one a processing payment waits for',
      answer({
        success: false,
        message:
          'This payment waits for another transaction, and this one cannot be checked yet. Try again in a few minutes.',
        payment_status: 'processing',
      }),
      'pending',
    ],
    [
      'a transaction that cannot pay the payment it waited for',
      answer({ success: false, message: 'The transaction does not pay this payment.', payment_status: 'failed' }),
      'refused',
    ],
    [
      'a transaction another payment used',
      answer({
        success: false,
        message: 'This transaction has already been used to confirm another payment.',
        payment_status: 'pending',
      }),
      'refused',
    ],
    ['an answer without a payment status', { success: false, message: 'Payment not found' }, 'refused'],
  ])('%s', (_label, result, outcome) => {
    expect(confirmationOutcome(result)).toBe(outcome);
  });
});

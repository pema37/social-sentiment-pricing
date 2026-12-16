// frontend/components/features/payments/__tests__/SubscriptionPlans-confirm.test.tsx

/**
 * FE-R2-3: what SubscriptionPlans shows once the merchant's MNEE transaction is sent and the
 * backend is asked to confirm it (POST /api/v1/payments/{id}/confirm).
 *
 * It showed a green "Payment Received!" when the confirmation said success false, "Transaction
 * confirmed. Subscription will activate shortly." when the confirmation failed, and dropped the
 * payment either way, with no way to confirm the transaction again. Now:
 *   - success true: the plan is active (the only success shown);
 *   - "processing" (the backend cannot check the transaction yet): pending, with the server's
 *     message and an action that confirms the same transaction again;
 *   - any other answer: the server's message, as an error;
 *   - no answer (the request failed): the error's message, and the same action, since the
 *     transaction was sent.
 *
 * Follow-up (skeptic review, 2026-12-14):
 *   - a payment already confirmed, but not with this transaction (success false, "confirmed"),
 *     was called "Payment not confirmed": it is a warning now, and the plan is fetched again;
 *   - a "processing" payment also answers refusals that leave it as it is, e.g. when it waits
 *     for another transaction: confirming this one again cannot help, so it is a refusal;
 *   - a sent transaction that is not confirmed could only be left by reloading the page: it can
 *     be dismissed now.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import type { SubscriptionPlan } from '@/types/payment';

const TX = `0x${'ab'.repeat(32)}`;
// The backend's texts (backend/services/payment/subscription_service.py)
const NOT_CONFIRMED_YET = 'Payment not confirmed yet. Try again in a few minutes.';
const ALREADY_CONFIRMED_WITH_IT = 'This payment is already confirmed with this transaction.';
const WAITS_FOR_ANOTHER_TRANSACTION =
  "This payment is being verified with another transaction. Confirm it with that transaction's hash.";

const mocks = vi.hoisted(() => ({
  subscribe: vi.fn(),
  confirm: vi.fn(),
  refetch: vi.fn(),
  toast: { success: vi.fn(), info: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

const STARTER: SubscriptionPlan = {
  id: 'starter',
  name: 'Starter',
  monthly_price: '29',
  products_limit: 50,
  competitors_limit: 10,
  api_calls_limit: 10000,
  features: ['Daily price checks'],
};

vi.mock('@/lib/hooks/use-payments', () => ({
  usePlans: () => ({ data: { plans: [STARTER] }, isLoading: false }),
  useSubscription: () => ({ data: { tier: 'free' }, isLoading: false, refetch: mocks.refetch }),
  useSubscribe: () => ({ mutateAsync: mocks.subscribe, isPending: false }),
  useConfirmPayment: () => ({ mutateAsync: mocks.confirm }),
  useDowngradeToFree: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock('@/lib/hooks/use-toast', () => ({ useToast: () => mocks.toast }));

vi.mock('wagmi', () => ({ useAccount: () => ({ isConnected: true }) }));

// The wallet's part: "paying" sends the transaction TX.
vi.mock('@/components/features/payments/PayWithMNEE', () => ({
  PayWithMNEE: ({ onSuccess }: { onSuccess?: (txHash: string) => void }) => (
    <button type="button" onClick={() => onSuccess?.(TX)}>
      Pay with MNEE
    </button>
  ),
}));

import { SubscriptionPlans } from '@/components/features/payments/SubscriptionPlans';

/** The confirmation's answer (backend ConfirmPaymentResponse). */
function answer<T extends { success: boolean; message: string }>(fields: T & Record<string, unknown>) {
  return { payment_id: 'pay-1', verified_on_chain: false, ...fields };
}

const CONFIRMED = answer({
  success: true,
  message: 'Payment confirmed! Your Starter subscription is now active.',
  payment_status: 'confirmed',
  subscription_tier: 'starter',
  subscription_status: 'active',
  verified_on_chain: true,
});
const PROCESSING = answer({ success: false, message: NOT_CONFIRMED_YET, payment_status: 'processing' });

/** Chooses the Starter plan and pays it: the backend is then asked to confirm TX. */
async function payForStarter() {
  render(<SubscriptionPlans />);
  fireEvent.click(screen.getByRole('button', { name: 'Upgrade to Starter' }));
  const pay = await screen.findByRole('button', { name: 'Pay with MNEE' });
  // Only the toasts of the confirmation are looked at (not "Payment Required").
  Object.values(mocks.toast).forEach((show) => show.mockClear());
  fireEvent.click(pay);
}

/** Every toast shown, as "kind: title: message". */
function toastsShown(): string[] {
  return Object.entries(mocks.toast).flatMap(([kind, show]) =>
    show.mock.calls.map(([options]) => {
      const { title, message } = options as { title: string; message?: string };
      return `${kind}: ${title}: ${message ?? ''}`;
    })
  );
}

const CONFIRM_TX = { paymentId: 'pay-1', data: { transaction_hash: TX, network: 'ethereum' } };

describe('SubscriptionPlans after the MNEE transaction is sent', () => {
  beforeEach(() => {
    mocks.subscribe.mockReset().mockResolvedValue({
      amount: '29',
      payment_address: '0x1111111111111111111111111111111111111111',
      payment_id: 'pay-1',
      memo: 'SSP-pay-1',
    });
    mocks.confirm.mockReset();
    mocks.refetch.mockReset();
    Object.values(mocks.toast).forEach((show) => show.mockReset());
  });

  it('shows the plan as active when the confirmation succeeds', async () => {
    mocks.confirm.mockResolvedValue(CONFIRMED);

    await payForStarter();

    await waitFor(() => expect(mocks.toast.success).toHaveBeenCalled());
    expect(mocks.confirm).toHaveBeenCalledWith(CONFIRM_TX);
    expect(toastsShown()).toEqual(['success: Subscription Activated!: You are now on the starter plan.']);
    expect(screen.queryByRole('button', { name: 'Pay with MNEE' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Check payment again' })).toBeNull();
  });

  it('shows a payment the backend cannot check yet as pending, and confirms the same transaction again', async () => {
    mocks.confirm.mockResolvedValueOnce(PROCESSING).mockResolvedValueOnce(CONFIRMED);

    await payForStarter();

    expect(await screen.findByText(NOT_CONFIRMED_YET)).toBeTruthy();
    expect(screen.getByText(TX)).toBeTruthy();
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(toastsShown().join('\n')).not.toMatch(/received|transaction confirmed/i);
    // The transaction was sent: no second payment is offered meanwhile.
    expect(screen.queryByRole('button', { name: 'Pay with MNEE' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Check payment again' }));

    await waitFor(() => expect(mocks.toast.success).toHaveBeenCalled());
    expect(mocks.confirm).toHaveBeenNthCalledWith(1, CONFIRM_TX);
    expect(mocks.confirm).toHaveBeenNthCalledWith(2, CONFIRM_TX);
    expect(screen.queryByText(NOT_CONFIRMED_YET)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Check payment again' })).toBeNull();
  });

  it('keeps the payment pending while the backend still cannot check it', async () => {
    mocks.confirm.mockResolvedValue(PROCESSING);

    await payForStarter();
    fireEvent.click(await screen.findByRole('button', { name: 'Check payment again' }));

    await waitFor(() => expect(mocks.confirm).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(NOT_CONFIRMED_YET)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Check payment again' })).toBeTruthy();
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  it.each([
    [
      'a transaction the payment waited for that cannot pay it',
      answer({ success: false, message: 'The transaction does not pay this payment.', payment_status: 'failed' }),
    ],
    [
      'a transaction another payment used',
      answer({
        success: false,
        message: 'This transaction has already been used to confirm another payment.',
        payment_status: 'pending',
      }),
    ],
    [
      'a payment whose transaction Etherscan still did not show 24 hours after it began to wait',
      answer({
        success: false,
        message:
          'The transaction was not found on Ethereum within 24 hours, so this payment is marked failed. ' +
          'If you sent MNEE for it, contact support with the transaction hash.',
        payment_status: 'failed',
      }),
    ],
    [
      'a transaction other than the one a processing payment waits for',
      answer({ success: false, message: WAITS_FOR_ANOTHER_TRANSACTION, payment_status: 'processing' }),
    ],
  ])('shows the server message as an error for %s, and no success', async (_label, refusal) => {
    mocks.confirm.mockResolvedValue(refusal);

    await payForStarter();

    await waitFor(() => expect(mocks.toast.error).toHaveBeenCalled());
    expect(toastsShown()).toEqual([`error: Payment not confirmed: ${refusal.message}`]);
    expect(screen.queryByRole('button', { name: 'Check payment again' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Upgrade to Starter' })).toBeTruthy();
  });

  it('shows the error when the confirmation fails, and offers to confirm the same transaction again', async () => {
    mocks.confirm
      .mockRejectedValueOnce(new Error('Unable to connect to server. Please check your internet connection.'))
      .mockResolvedValueOnce(CONFIRMED);

    await payForStarter();

    await waitFor(() => expect(mocks.toast.error).toHaveBeenCalled());
    expect(toastsShown()).toEqual([
      'error: Could not confirm payment: Unable to connect to server. Please check your internet connection.',
    ]);
    expect(screen.getByText(TX)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Check payment again' }));

    await waitFor(() => expect(mocks.toast.success).toHaveBeenCalled());
    expect(mocks.confirm).toHaveBeenNthCalledWith(2, CONFIRM_TX);
    expect(screen.queryByRole('button', { name: 'Check payment again' })).toBeNull();
  });

  it('shows the plan as active when the first answer was lost and the payment is confirmed with this transaction', async () => {
    // The first confirmation went through, but its answer was lost: a repeat with the same
    // transaction is answered as a success (PAYMENT_ALREADY_CONFIRMED_WITH_IT).
    mocks.confirm.mockRejectedValueOnce(new Error('Server timeout. Please try again.')).mockResolvedValueOnce(
      answer({
        success: true,
        message: ALREADY_CONFIRMED_WITH_IT,
        payment_status: 'confirmed',
        subscription_tier: 'starter',
        subscription_status: 'active',
        verified_on_chain: true,
      })
    );

    await payForStarter();
    fireEvent.click(await screen.findByRole('button', { name: 'Check payment again' }));

    await waitFor(() => expect(mocks.toast.success).toHaveBeenCalled());
    // toastsShown lists the toasts by kind: success, info, error, warning
    expect(toastsShown()).toEqual([
      'success: Subscription Activated!: You are now on the starter plan.',
      'error: Could not confirm payment: Server timeout. Please try again.',
    ]);
    expect(mocks.confirm).toHaveBeenNthCalledWith(2, CONFIRM_TX);
    expect(screen.queryByRole('button', { name: 'Check payment again' })).toBeNull();
  });

  it('does not call a payment confirmed with another transaction "not confirmed", and fetches the plan again', async () => {
    mocks.confirm.mockResolvedValue(
      answer({ success: false, message: 'Payment already confirmed', payment_status: 'confirmed' })
    );

    await payForStarter();

    await waitFor(() => expect(mocks.toast.warning).toHaveBeenCalled());
    expect(toastsShown()).toEqual([
      'warning: Payment already confirmed: This payment is already confirmed, but not with this transaction. ' +
        'If you sent MNEE for it twice, contact support.',
    ]);
    expect(screen.queryByRole('button', { name: 'Check payment again' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Pay with MNEE' })).toBeNull();
    // The plan cards show the plan the confirmation activated once the subscription is fetched again.
    await waitFor(() => expect(mocks.refetch).toHaveBeenCalled(), { timeout: 5000 });
  });

  it.each([
    [
      'a sent transaction whose confirmation keeps failing',
      () => mocks.confirm.mockRejectedValue(new Error('Payment not found')),
    ],
    ['a sent transaction the backend cannot check yet', () => mocks.confirm.mockResolvedValue(PROCESSING)],
  ])('lets the merchant dismiss %s and choose a plan again', async (_label, answerWith) => {
    answerWith();
    const upgrade = () => screen.getByRole('button', { name: 'Upgrade to Starter' }) as HTMLButtonElement;

    await payForStarter();
    await screen.findByRole('button', { name: 'Check payment again' });
    expect(upgrade().disabled).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));

    expect(screen.queryByRole('button', { name: 'Check payment again' })).toBeNull();
    expect(screen.queryByText(TX)).toBeNull();
    // The payment request is dropped with it: no second payment is offered for it.
    expect(screen.queryByRole('button', { name: 'Pay with MNEE' })).toBeNull();
    expect(upgrade().disabled).toBe(false);
    expect(mocks.confirm).toHaveBeenCalledTimes(1);
  });
});

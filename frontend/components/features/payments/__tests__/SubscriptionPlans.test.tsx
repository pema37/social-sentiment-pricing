// frontend/components/features/payments/__tests__/SubscriptionPlans.test.tsx

/**
 * The payment request of the plan the merchant chooses: MNEE on Ethereum.
 *
 * Until 2026-12-11 these tests (BUG-328) chose the BSV network and checked that switching the
 * network dropped the payment request. The backend refuses BSV (BUG-337), and FE-R2-1 removed
 * the BSV choice: the request is made for Ethereum, and there is no network to switch to. What
 * the merchant sees once the transaction is sent: SubscriptionPlans-confirm.test.tsx.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import type { SubscriptionPlan } from '@/types/payment';

const mocks = vi.hoisted(() => ({
  tier: 'free',
  subscribe: vi.fn(),
  downgrade: vi.fn(),
  toastSuccess: vi.fn(),
  toastWarning: vi.fn(),
  toastError: vi.fn(),
  refetch: vi.fn(),
}));

const ETH_ADDRESS = '0x1111111111111111111111111111111111111111';

const STARTER: SubscriptionPlan = {
  id: 'starter',
  name: 'Starter',
  monthly_price: '29',
  products_limit: 50,
  competitors_limit: 10,
  api_calls_limit: 10000,
  features: ['Daily price checks'],
};
const FREE: SubscriptionPlan = { ...STARTER, id: 'free', name: 'Free', monthly_price: '0' };

vi.mock('@/lib/hooks/use-payments', () => ({
  usePlans: () => ({ data: { plans: [FREE, STARTER] }, isLoading: false }),
  useSubscription: () => ({ data: { tier: mocks.tier }, isLoading: false, refetch: mocks.refetch }),
  useSubscribe: () => ({ mutateAsync: mocks.subscribe, isPending: false }),
  useDowngradeToFree: () => ({ mutateAsync: mocks.downgrade, isPending: false }),
}));

vi.mock('@/lib/hooks/use-toast', () => ({
  useToast: () => ({
    success: mocks.toastSuccess,
    info: () => {},
    error: mocks.toastError,
    warning: mocks.toastWarning,
  }),
}));

vi.mock('wagmi', async (original) => ({
  ...(await original<typeof import('wagmi')>()),
  useAccount: () => ({ isConnected: true }),
}));

vi.mock('@/components/features/payments/PayWithMNEE', () => ({
  PayWithMNEE: () => <p>Pay with MNEE</p>,
}));

import { SubscriptionPlans } from '@/components/features/payments/SubscriptionPlans';

describe('SubscriptionPlans payment request', () => {
  beforeEach(() => {
    mocks.toastError.mockReset();
    mocks.refetch.mockReset();
    mocks.subscribe.mockReset().mockResolvedValue({
      amount: '29.00037',
      amount_raw: 2900037,
      payment_address: ETH_ADDRESS,
      payment_id: 'pay-1',
      memo: 'SSP-MEMO-1',
    });
  });

  it('asks for an Ethereum payment of the plan that was chosen, and shows it', async () => {
    render(<SubscriptionPlans />);

    fireEvent.click(screen.getByRole('button', { name: 'Upgrade to Starter' }));

    expect(await screen.findByText(ETH_ADDRESS)).toBeTruthy();
    expect(screen.getByText('Pay with MNEE')).toBeTruthy();
    expect(screen.getByText('29.00037 MNEE')).toBeTruthy();
    expect(screen.getByText('Pay exactly this amount: its last digits identify your payment.')).toBeTruthy();
    expect(mocks.subscribe).toHaveBeenCalledWith({ tier: 'starter', network: 'ethereum' });
    expect(document.body.textContent).not.toMatch(/BSV|HandCash|RelayX/);
  });

  // Every refusal read "Failed to process subscription. Please try again.", also one that trying
  // again cannot change.
  it.each([
    [
      'the reason the server gives',
      new Error('Payments are not available right now. Please contact support.'),
      'Payments are not available right now. Please contact support.',
    ],
    ['a text of its own when there is none', new Error(' '), 'Failed to process subscription. Please try again.'],
    ['a text of its own for anything else', 'refused', 'Failed to process subscription. Please try again.'],
  ])('shows %s when the plan cannot be chosen', async (_what, refusal, message) => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    mocks.subscribe.mockRejectedValue(refusal);
    render(<SubscriptionPlans />);

    fireEvent.click(screen.getByRole('button', { name: 'Upgrade to Starter' }));

    await waitFor(() => expect(mocks.toastError).toHaveBeenCalledWith({ title: 'Error', message, duration: 30_000 }));
    expect(screen.queryByText(ETH_ADDRESS)).toBeNull();
    expect(mocks.refetch).toHaveBeenCalledTimes(1); // the page may show an older plan than the server refused for
    consoleError.mockRestore();
  });

  it('drops the payment request when it is cancelled', async () => {
    render(<SubscriptionPlans />);
    fireEvent.click(screen.getByRole('button', { name: 'Upgrade to Starter' }));
    await screen.findByText(ETH_ADDRESS);

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByText(ETH_ADDRESS)).toBeNull();
    expect(screen.queryByText('Pay with MNEE')).toBeNull();
    expect(screen.getByRole('button', { name: 'Upgrade to Starter' })).toBeTruthy();
  });

  it('names no other network when Ethereum payments are not configured', async () => {
    mocks.subscribe.mockResolvedValue({ amount: '29', payment_address: '', payment_id: 'pay-1', memo: 'SSP-MEMO-1' });
    render(<SubscriptionPlans />);

    fireEvent.click(screen.getByRole('button', { name: 'Upgrade to Starter' }));

    expect(await screen.findByText('Ethereum payments are not configured. Please contact support.')).toBeTruthy();
  });
});

describe('SubscriptionPlans change to Free', () => {
  beforeEach(() => {
    mocks.tier = 'starter';
    mocks.downgrade.mockReset();
    mocks.toastSuccess.mockReset();
    mocks.toastWarning.mockReset();
  });
  afterEach(() => {
    mocks.tier = 'free';
  });

  it('says that the plan is Free now', async () => {
    mocks.downgrade.mockResolvedValue({ tier: 'free', message: null });
    render(<SubscriptionPlans />);

    fireEvent.click(screen.getByRole('button', { name: 'Downgrade to Free' }));

    await waitFor(() =>
      expect(mocks.toastSuccess).toHaveBeenCalledWith({ title: 'Plan Changed', message: 'You are now on the Free plan.' }),
    );
    expect(mocks.toastWarning).not.toHaveBeenCalled();
  });

  it('shows what the merchant still has to do, until it is closed', async () => {
    const message = 'Your plan is Free now. Uninstall ActualPrice there to end the charge.';
    mocks.downgrade.mockResolvedValue({ tier: 'free', message });
    render(<SubscriptionPlans />);

    fireEvent.click(screen.getByRole('button', { name: 'Downgrade to Free' }));

    await waitFor(() => expect(mocks.toastWarning).toHaveBeenCalledWith({ title: 'Plan Changed', message, duration: 0 }));
    expect(mocks.toastSuccess).not.toHaveBeenCalled();
  });
});

// frontend/components/features/payments/__tests__/SubscriptionPlans-confirm.test.tsx

/**
 * What SubscriptionPlans does once the wallet is asked to pay: it confirms the transaction by itself
 * until the server says it is confirmed or refused, and never offers to pay the same request again.
 *
 * Only the clock, the wallet and the server are played. The clock is a fake one and moves inside
 * act(), so every update is on the screen when a test looks: one of these tests read the screen
 * after waiting for a toast only, which came first, and failed now and then on a slow machine.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import type { SubscriptionPlan, SubscriptionTier } from '@/types/payment';

const TX = `0x${'ab'.repeat(32)}`;
const NEW_TX = `0x${'cd'.repeat(32)}`;
// The backend's texts (backend/services/payment/subscription_service.py)
const NOT_CONFIRMED_YET = 'Payment not confirmed yet. Try again in a few minutes.';
const WAITS_FOR_ANOTHER =
  'This payment waits for another transaction, and this one cannot be checked yet. Try again in a few minutes.';
const FAILED_ON_ETHEREUM = 'The transaction failed on Ethereum, so it transferred no MNEE.';

const mocks = vi.hoisted(() => ({
  subscribe: vi.fn(),
  confirm: vi.fn(),
  refetch: vi.fn(),
  write: vi.fn(),
  mined: vi.fn(),
  config: {},
  account: { isConnected: true, chainId: 1 },
  plansLoading: false,
  subscribing: false,
  toast: { success: vi.fn(), info: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

const plan = (id: SubscriptionTier, name: string): SubscriptionPlan => ({
  id,
  name,
  monthly_price: '29',
  products_limit: 50,
  competitors_limit: 10,
  api_calls_limit: 10000,
  features: ['Daily price checks'],
});

vi.mock('@/lib/hooks/use-payments', () => ({
  usePlans: () => ({ data: { plans: [plan('starter', 'Starter'), plan('professional', 'Pro')] }, isLoading: false }),
  useSubscription: () => ({ data: { tier: 'free' }, isLoading: mocks.plansLoading, refetch: mocks.refetch }),
  useSubscribe: () => ({ mutateAsync: mocks.subscribe, isPending: mocks.subscribing }),
  useConfirmPayment: () => ({ mutateAsync: mocks.confirm }),
  useDowngradeToFree: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock('@/lib/hooks/use-toast', () => ({ useToast: () => mocks.toast }));
vi.mock('@/lib/web3/useMNEE', () => ({
  useMNEE: () => ({
    balance: '100',
    balanceRaw: BigInt('100000000000000000000'),
    isLoadingBalance: false,
    balanceError: null,
  }),
}));
vi.mock('wagmi', async (original) => ({
  ...(await original<typeof import('wagmi')>()),
  useAccount: () => mocks.account,
  useConfig: () => mocks.config,
}));
vi.mock('wagmi/actions', async (original) => ({
  ...(await original<typeof import('wagmi/actions')>()),
  getAccount: () => ({ status: 'connected', connector: { getChainId: async () => 1 } }),
  writeContract: mocks.write,
}));
vi.mock('@/lib/web3/mneePayment', async (original) => ({
  ...(await original<typeof import('@/lib/web3/mneePayment')>()),
  minedTransaction: mocks.mined,
}));

import { SubscriptionPlans } from '@/components/features/payments/SubscriptionPlans';
import { useAuthStore } from '@/lib/stores/auth-store';

/** The confirmation's answer (backend ConfirmPaymentResponse). */
function answer(success: boolean, payment_status: string, message: string) {
  return { success, message, payment_status, payment_id: 'pay-1', verified_on_chain: success };
}
const CONFIRMED = {
  ...answer(true, 'confirmed', 'Payment confirmed! Your Starter subscription is now active.'),
  subscription_tier: 'starter',
};
const PROCESSING = answer(false, 'processing', NOT_CONFIRMED_YET);

const question = (transaction_hash: string) => ({
  paymentId: 'pay-1',
  data: { transaction_hash, network: 'ethereum' },
});

/** `ms` pass, and what they bring is on the screen. */
async function pass(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

const button = (name: string | RegExp) => screen.queryByRole('button', { name }) as HTMLButtonElement | null;

async function click(name: string | RegExp) {
  const found = button(name);
  if (!found) throw new Error(`no button ${name}`);
  fireEvent.click(found);
  await pass();
}

/** Chooses the Starter plan and pays it. */
async function payForStarter() {
  const view = render(<SubscriptionPlans />);
  await click('Upgrade to Starter');
  await click('Pay 29.00037 MNEE');
  await click('Confirm Payment');
  return view;
}

function expectNoWayToPay() {
  expect(button(/^Pay |Confirm Payment/)).toBeNull();
  expect(mocks.write).toHaveBeenCalledTimes(1);
}

const signIn = (id: string) => useAuthStore.setState({ user: { id } as never });

describe('SubscriptionPlans once the wallet is asked to pay', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    signIn('user-1');
    mocks.subscribe.mockReset().mockImplementation(async ({ tier }: { tier: SubscriptionTier }) => ({
      tier,
      amount: '29.00037',
      amount_raw: 2900037,
      payment_address: '0x1111111111111111111111111111111111111111',
      payment_id: 'pay-1',
      memo: 'SSP-pay-1',
      received_at: Date.now(),
    }));
    mocks.confirm.mockReset().mockResolvedValue(PROCESSING);
    mocks.write.mockReset().mockResolvedValue(TX);
    mocks.mined.mockReset().mockResolvedValue({ hash: TX, movedNothing: false });
    mocks.refetch.mockReset();
    mocks.account = { isConnected: true, chainId: 1 };
    mocks.plansLoading = false;
    mocks.subscribing = false;
    Object.values(mocks.toast).forEach((show) => show.mockReset());
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('shows the plan as active when the payment is confirmed, and asks no more', async () => {
    mocks.confirm.mockResolvedValue(CONFIRMED);

    await payForStarter();

    expect(mocks.toast.success).toHaveBeenCalledWith({
      title: 'Subscription Activated!',
      message: 'You are now on the starter plan.',
    });
    expect(screen.queryByText(TX)).toBeNull();
    expectNoWayToPay();
    await pass(30 * 60_000);
    expect(mocks.confirm.mock.calls).toEqual([[question(TX)]]);
    expect(mocks.refetch).toHaveBeenCalled();
    expect(button('Upgrade to Starter')?.disabled).toBe(false);
  });

  it.each([NOT_CONFIRMED_YET, WAITS_FOR_ANOTHER, 'Any other text.'])(
    'asks again every 20 seconds with the same hash while the answer is "processing" (%s)',
    async (text) => {
      mocks.confirm
        .mockResolvedValueOnce(answer(false, 'processing', text))
        .mockResolvedValueOnce(answer(false, 'processing', text))
        .mockResolvedValueOnce(CONFIRMED);

      await payForStarter();
      expect(screen.getByText(text)).toBeTruthy();
      expect(screen.getByText(/Ethereum needs about three minutes/)).toBeTruthy();
      expect(screen.getByText(TX)).toBeTruthy();
      expect(button('Check payment again')).toBeNull();
      expectNoWayToPay();

      await pass(19_999);
      expect(mocks.confirm).toHaveBeenCalledTimes(1);
      await pass(1);
      expect(mocks.confirm).toHaveBeenCalledTimes(2);
      expect(mocks.toast.success).not.toHaveBeenCalled();
      await pass(20_000);

      expect(mocks.confirm.mock.calls).toEqual([[question(TX)], [question(TX)], [question(TX)]]);
      expect(mocks.toast.success).toHaveBeenCalledTimes(1);
      expect(screen.queryByText(text)).toBeNull();
    }
  );

  it('stops after 10 minutes, and then asks once for each "Check payment again"', async () => {
    await payForStarter();
    await pass(30 * 60_000);
    expect(mocks.confirm).toHaveBeenCalledTimes(31); // at once, then 30 times in 10 minutes
    expectNoWayToPay();

    await click('Check payment again');
    expect(mocks.confirm).toHaveBeenCalledTimes(32);
    await pass(30 * 60_000);
    expect(mocks.confirm).toHaveBeenCalledTimes(32);

    mocks.confirm.mockResolvedValue(CONFIRMED);
    await click('Check payment again');
    expect(mocks.toast.success).toHaveBeenCalledTimes(1);
    expect(button('Check payment again')).toBeNull();
  });

  it('confirms with the hash of the receipt, which a sped-up transaction has anew, also after a reload', async () => {
    mocks.mined.mockResolvedValue({ hash: NEW_TX, movedNothing: false });

    const page = await payForStarter();
    await pass(20_000);
    expect(mocks.confirm.mock.calls).toEqual([[question(TX)], [question(NEW_TX)]]);
    expect(screen.getByText(NEW_TX)).toBeTruthy();

    page.unmount();
    mocks.mined.mockResolvedValue(null);
    render(<SubscriptionPlans />);
    await pass();
    expect(mocks.confirm).toHaveBeenLastCalledWith(question(NEW_TX));
  });

  it('tells the server the hash at once, and goes on with the one of a receipt that comes later', async () => {
    let mine: (transaction: unknown) => void = () => {};
    mocks.mined.mockReturnValue(new Promise((resolve) => (mine = resolve)));

    await payForStarter();
    // A merchant who leaves now is not lost: the server checks this hash also when the page is closed.
    expect(mocks.confirm.mock.calls).toEqual([[question(TX)]]);
    mine({ hash: NEW_TX, movedNothing: false });
    await pass(20_000);

    expect(mocks.confirm.mock.calls).toEqual([[question(TX)], [question(NEW_TX)]]);
  });

  it('sends one request at a time', async () => {
    let reply: (value: unknown) => void = () => {};
    mocks.confirm.mockReturnValueOnce(new Promise((resolve) => (reply = resolve)));

    await payForStarter();
    await pass(5 * 60_000);
    expect(mocks.confirm).toHaveBeenCalledTimes(1);

    reply(PROCESSING);
    await pass(20_000);
    expect(mocks.confirm).toHaveBeenCalledTimes(2);
  });

  it.each([
    ['between two requests', 0],
    ['during a request', 1],
  ])('asks nothing more once the page is left %s', async (_when, open) => {
    let reply: (value: unknown) => void = () => {};
    if (open) mocks.confirm.mockReturnValueOnce(new Promise((resolve) => (reply = resolve)));
    const page = await payForStarter();

    page.unmount();
    reply(PROCESSING);
    await pass(30 * 60_000);

    expect(mocks.confirm).toHaveBeenCalledTimes(1);
    expect(mocks.mined.mock.calls[0][2].aborted).toBe(true);
  });

  it('shows the error when the confirmation fails, and offers to confirm the same transaction again', async () => {
    const lost = 'Unable to connect to server. Please check your internet connection.';
    mocks.confirm.mockRejectedValue(new Error(lost));

    await payForStarter();
    expect(screen.getByText(lost)).toBeTruthy();
    expect(screen.getByText(TX)).toBeTruthy();
    expectNoWayToPay();

    await pass(10 * 60_000);
    expect(screen.getByText('Could not confirm payment')).toBeTruthy();
    expectNoWayToPay();
    mocks.confirm.mockResolvedValue(CONFIRMED);
    await click('Check payment again');

    expect(mocks.confirm).toHaveBeenLastCalledWith(question(TX));
    expect(mocks.toast.success).toHaveBeenCalledTimes(1);
    expect(button('Check payment again')).toBeNull();
  });

  it.each([
    ['failed', 'The transaction does not pay this payment.'],
    ['pending', 'This transaction has already been used to confirm another payment.'],
  ])('shows why a payment is refused (%s), and never offers its request again', async (status, text) => {
    mocks.confirm.mockResolvedValue(answer(false, status, text));

    await payForStarter();
    expect(screen.getByText(text)).toBeTruthy();
    expect(screen.getByText(TX)).toBeTruthy();
    expect(button('Check payment again')).toBeNull();
    await pass(30 * 60_000);
    expect(mocks.confirm).toHaveBeenCalledTimes(1);

    await click('Dismiss');
    expect(screen.queryByText(text)).toBeNull();
    // The server hands the same request out again.
    await click('Upgrade to Starter');
    expect(mocks.subscribe).toHaveBeenCalledTimes(2);
    expect(screen.getByText(text)).toBeTruthy();
    expectNoWayToPay();
  });

  it('offers the request again when Ethereum and the server say that the transaction failed', async () => {
    mocks.mined.mockResolvedValue({ hash: TX, movedNothing: true });
    mocks.confirm.mockResolvedValue(answer(false, 'pending', FAILED_ON_ETHEREUM));

    await payForStarter();
    expect(screen.getByText(FAILED_ON_ETHEREUM)).toBeTruthy();
    expectNoWayToPay();

    await click('Dismiss');
    await click('Upgrade to Starter');
    expect(button('Pay 29.00037 MNEE')).toBeTruthy();
  });

  it('lets the plan be chosen again when the wallet cancelled the payment, whatever the server still waits for', async () => {
    mocks.mined.mockResolvedValue({ hash: NEW_TX, movedNothing: true });

    await payForStarter();
    expect(screen.getByText(/this transaction moved no MNEE/)).toBeTruthy();
    expect(screen.queryByText(/was sent. Do not send it again/)).toBeNull();
    await click('Dismiss');

    // The server's payment still waits: it makes another request, with an amount of its own.
    mocks.subscribe.mockResolvedValue({ ...(await mocks.subscribe({ tier: 'starter' })), payment_id: 'pay-2' });
    await click('Upgrade to Starter');
    expect(button('Pay 29.00037 MNEE')).toBeTruthy();
  });

  it('takes nothing for a transaction hash that is none, and keeps the one it has', async () => {
    await payForStarter();
    await pass(10 * 60_000);
    mocks.confirm.mockClear();

    fireEvent.change(screen.getByLabelText(/Did you speed up the payment/), { target: { value: `${TX}0` } });
    await click('Check this transaction');

    expect(mocks.confirm).not.toHaveBeenCalled();
    expect(screen.getByText(TX)).toBeTruthy();
  });

  it('keeps checking the same payment while the subscription is loaded again', async () => {
    const page = await payForStarter();

    // A subscription that could not be read loads again after every check.
    for (const loading of [true, false, true, false]) {
      mocks.plansLoading = loading;
      page.rerender(<SubscriptionPlans />);
      await pass();
      expect(screen.getByText(TX)).toBeTruthy();
    }

    expect(mocks.confirm).toHaveBeenCalledTimes(1);
  });

  it('asks the merchant to look in the wallet when its connection is lost while it is asked', async () => {
    mocks.write.mockReturnValue(new Promise(() => {}));
    const page = await payForStarter();

    mocks.account = { isConnected: false, chainId: 1 };
    page.rerender(<SubscriptionPlans />);
    await pass();

    expect(screen.getByText('Look in your wallet first')).toBeTruthy();
    expectNoWayToPay();
  });

  it('does not offer a request again that was paid and confirmed in another tab', async () => {
    render(<SubscriptionPlans />);
    await click('Upgrade to Starter');
    const otherTab = within(render(<SubscriptionPlans />).container);
    for (const name of ['Upgrade to Starter', 'Pay 29.00037 MNEE', 'Confirm Payment']) {
      fireEvent.click(otherTab.getByRole('button', { name }));
      await pass();
    }
    mocks.confirm.mockResolvedValue(CONFIRMED);
    await pass(20_000);

    expect(mocks.toast.success).toHaveBeenCalled();
    expect(screen.queryByText(TX)).toBeNull();
    expectNoWayToPay();
  });

  it('closes the request of a plan as soon as another plan is chosen', async () => {
    render(<SubscriptionPlans />);
    await click('Upgrade to Starter');
    expect(button('Pay 29.00037 MNEE')).toBeTruthy();

    mocks.subscribe.mockReturnValue(new Promise(() => {}));
    await click('Upgrade to Pro');

    expect(button(/^Pay /)).toBeNull();
  });

  it('lets no second plan be chosen while a request is made', () => {
    mocks.subscribing = true;
    render(<SubscriptionPlans />);

    expect(button('Upgrade to Starter')?.disabled).toBe(true);
    expect(button('Upgrade to Pro')?.disabled).toBe(true);
  });

  it('does not call a plan active that the merchant has left since', async () => {
    mocks.confirm.mockResolvedValue({
      ...answer(true, 'confirmed', 'This payment is already confirmed with this transaction.'),
      subscription_tier: 'free',
    });

    await payForStarter();

    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.toast.info).toHaveBeenLastCalledWith({
      title: 'Payment already confirmed',
      message: 'This payment was confirmed before. You are on the free plan now.',
    });
  });

  it('goes on with the payment after a reload, and offers no other', async () => {
    const page = await payForStarter();
    page.unmount();
    render(<SubscriptionPlans />);
    await pass();

    expect(screen.getByText(TX)).toBeTruthy();
    expect(mocks.confirm).toHaveBeenCalledTimes(2);
    expect(button('Upgrade to Starter')?.disabled).toBe(true);
    expect(button('Upgrade to Pro')?.disabled).toBe(true);
    expectNoWayToPay();
  });

  it('goes on with a dismissed payment when its plan is chosen again, instead of asking for a second one', async () => {
    await payForStarter();
    await click('Dismiss');
    await pass(2 * 60 * 60_000);
    expect(mocks.confirm).toHaveBeenCalledTimes(1);

    await click('Upgrade to Starter');

    expect(mocks.subscribe).toHaveBeenCalledTimes(1);
    expect(mocks.confirm).toHaveBeenCalledTimes(2);
    expect(screen.getByText(TX)).toBeTruthy();
    expectNoWayToPay();
  });

  it('asks for the hash when the answer of the wallet was lost, and confirms with it', async () => {
    mocks.write.mockRejectedValue(new Error('WebSocket connection closed'));

    const page = await payForStarter();
    expect(screen.getByText('Look in your wallet first')).toBeTruthy();
    expect(mocks.confirm).not.toHaveBeenCalled();
    expectNoWayToPay();

    page.unmount();
    render(<SubscriptionPlans />);
    await pass();
    await click('Dismiss');
    await click('Upgrade to Starter');
    expect(screen.getByText('Look in your wallet first')).toBeTruthy();
    expect(mocks.subscribe).toHaveBeenCalledTimes(1);
    expectNoWayToPay();

    fireEvent.change(screen.getByLabelText('Transaction hash'), { target: { value: ` ${TX} ` } });
    await click('Check this transaction');
    expect(mocks.confirm.mock.calls).toEqual([[question(TX)]]);
    expect(screen.getByText(TX)).toBeTruthy();
  });

  it('keeps a request closed when a hash that was typed in belongs to a failed transaction', async () => {
    mocks.write.mockRejectedValue(new Error('WebSocket connection closed'));
    mocks.mined.mockResolvedValue({ hash: NEW_TX, movedNothing: true });
    mocks.confirm.mockResolvedValue(answer(false, 'pending', FAILED_ON_ETHEREUM));

    await payForStarter();
    fireEvent.change(screen.getByLabelText('Transaction hash'), { target: { value: NEW_TX } });
    await click('Check this transaction');
    await click('Dismiss');
    await click('Upgrade to Starter');

    expectNoWayToPay();
  });

  it('takes the new hash of a payment that was sped up in the wallet', async () => {
    mocks.mined.mockResolvedValue(null);
    await payForStarter();
    await pass(10 * 60_000);

    fireEvent.change(screen.getByLabelText(/Did you speed up the payment/), { target: { value: NEW_TX } });
    await click('Check this transaction');

    expect(mocks.confirm).toHaveBeenLastCalledWith(question(NEW_TX));
  });

  it('offers to pay again after the merchant declined in the wallet', async () => {
    mocks.write.mockRejectedValueOnce(Object.assign(new Error('User rejected the request.'), { code: 4001 }));

    await payForStarter();

    expect(screen.getByRole('alert').textContent).toBe('Your wallet did not send the payment. Nothing was paid.');
    expect(button('Pay 29.00037 MNEE')).toBeTruthy();
    expect(mocks.confirm).not.toHaveBeenCalled();
  });

  it('offers nothing else while the wallet is asked', async () => {
    let sent: (hash: string) => void = () => {};
    mocks.write.mockReturnValue(new Promise((resolve) => (sent = resolve)));

    await payForStarter();
    expect(screen.getByText(/Confirm the payment in your wallet/)).toBeTruthy();
    expect(button('Cancel')?.disabled).toBe(true);
    expect(button('Upgrade to Starter')?.disabled).toBe(true);
    expect(screen.queryByText('Look in your wallet first')).toBeNull();
    expectNoWayToPay();

    sent(TX);
    await pass();
    expect(mocks.confirm.mock.calls).toEqual([[question(TX)]]);
  });

  it('does not call a payment that another transaction confirmed "not confirmed"', async () => {
    mocks.confirm.mockResolvedValue(answer(false, 'confirmed', 'Payment already confirmed'));

    await payForStarter();

    expect(mocks.toast.warning).toHaveBeenCalledWith({
      title: 'Payment already confirmed',
      message:
        'This payment is already confirmed, but not with this transaction. ' +
        'If you sent MNEE for it twice, contact support.',
    });
    expect(screen.queryByText(TX)).toBeNull();
    await pass(2_000);
    expect(mocks.refetch).toHaveBeenCalled();
  });

  it('shows no payment of another user of this browser', async () => {
    const page = await payForStarter();
    page.unmount();
    mocks.confirm.mockClear();
    signIn('user-2');
    render(<SubscriptionPlans />);
    await pass(60_000);

    expect(screen.queryByText(TX)).toBeNull();
    expect(mocks.confirm).not.toHaveBeenCalled();
  });
});

// frontend/components/features/payments/__tests__/PayWithMNEE.test.tsx

/**
 * The amount a merchant sees and agrees to is the request's, with all its decimals. What the wallet
 * is asked for: lib/web3/__tests__/mneePayment.test.ts; what follows: SubscriptionPlans-confirm.test.tsx.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import type { PaymentRequest } from '@/types/payment';

const UNITS = BigInt('29000370000000000000');

const mocks = vi.hoisted(() => ({
  account: { isConnected: true, chainId: 1 },
  mnee: { balance: '100', balanceRaw: BigInt(0), isLoadingBalance: false, balanceError: null as Error | null },
  balanceChain: vi.fn(),
  send: vi.fn(),
}));

vi.mock('wagmi', async (original) => ({
  ...(await original<typeof import('wagmi')>()),
  useAccount: () => mocks.account,
  useConfig: () => ({}),
}));
vi.mock('@/lib/web3/useMNEE', () => ({
  useMNEE: (chainId?: number) => {
    mocks.balanceChain(chainId);
    return mocks.mnee;
  },
}));
vi.mock('@/lib/web3/mneePayment', async (original) => ({
  ...(await original<typeof import('@/lib/web3/mneePayment')>()),
  sendMneePayment: mocks.send,
}));

import { PayWithMNEE } from '@/components/features/payments/PayWithMNEE';

const REQUEST: PaymentRequest = {
  payment_id: 'pay-1',
  status: 'pending',
  tier: 'starter',
  amount: '29.00037',
  amount_raw: 2900037,
  currency: 'MNEE',
  payment_address: '0x1111111111111111111111111111111111111111',
  memo: 'SSP-pay-1',
  expires_at: '2026-12-24T10:00:00Z',
  received_at: 0,
  instructions: { step1: '', step2: '', step3: '', step4: '' },
};

const payButton = () => screen.getByRole('button', { name: 'Pay 29.00037 MNEE' }) as HTMLButtonElement;

describe('PayWithMNEE', () => {
  beforeEach(() => {
    mocks.account = { isConnected: true, chainId: 1 };
    mocks.mnee = { balance: '100', balanceRaw: UNITS, isLoadingBalance: false, balanceError: null };
    mocks.balanceChain.mockReset();
    mocks.send.mockReset();
  });

  it('shows the exact amount at every step, and asks the wallet once for a double click', async () => {
    let answer: (reason: string | null) => void = () => {};
    mocks.send.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const onSending = vi.fn();
    render(<PayWithMNEE request={REQUEST} owner="user-1" onSending={onSending} />);

    fireEvent.click(payButton());
    expect(screen.getByText('29.00037 MNEE')).toBeTruthy();
    const confirm = screen.getByRole('button', { name: 'Confirm Payment' });
    act(() => {
      confirm.click();
      confirm.click();
    });

    expect(mocks.send).toHaveBeenCalledTimes(1);
    expect(mocks.send).toHaveBeenCalledWith({}, REQUEST, 'user-1');
    expect(screen.queryByRole('button')).toBeNull();
    await act(async () => answer('Your wallet did not send the payment. Nothing was paid.'));
    expect(screen.getByRole('alert').textContent).toBe('Your wallet did not send the payment. Nothing was paid.');
    expect(payButton().disabled).toBe(false);
    expect(onSending.mock.calls).toEqual([[true], [false]]);
  });

  it('reads the balance on mainnet and compares it exactly', () => {
    mocks.mnee = { ...mocks.mnee, balance: '29.000369999999999999', balanceRaw: UNITS - BigInt(1) };
    render(<PayWithMNEE request={REQUEST} owner="user-1" onSending={() => {}} />);

    expect(mocks.balanceChain).toHaveBeenCalledWith(1);
    expect(payButton().disabled).toBe(true);
    expect(screen.getByText(/Insufficient balance: you have 29.000369999999999999 MNEE/)).toBeTruthy();
  });

  it('does not call a balance that could not be read too small', () => {
    mocks.mnee = { balance: '0', balanceRaw: BigInt(0), isLoadingBalance: false, balanceError: new Error('no node') };
    render(<PayWithMNEE request={REQUEST} owner="user-1" onSending={() => {}} />);

    expect(payButton().disabled).toBe(false);
    expect(screen.queryByText(/Insufficient/)).toBeNull();
  });

  it('says that a wallet on another network will be asked to switch', () => {
    mocks.account = { isConnected: true, chainId: 11155111 };
    render(<PayWithMNEE request={REQUEST} owner="user-1" onSending={() => {}} />);

    expect(screen.getByText(/asks you to switch to Ethereum Mainnet/)).toBeTruthy();
  });
});

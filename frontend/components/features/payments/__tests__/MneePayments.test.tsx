/**
 * BUG-1114, BUG-1142: the texts on paying with MNEE are shown to a merchant who can pay with it, and
 * to nobody else: not while Shopify bills the plan, and not before the page knows who bills it.
 */

import { render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useSubscription } from '@/lib/hooks/use-payments';
import { MneePayments } from '../MneePayments';

vi.mock('@/lib/hooks/use-payments', () => ({ useSubscription: vi.fn() }));
vi.mock('@/lib/web3/Web3Provider', () => ({
  Web3Provider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('../CurrentPlan', () => ({ CurrentPlan: () => <p>current plan</p> }));
vi.mock('../EthWalletCard', () => ({
  EthWalletCard: ({ canPay }: { canPay: boolean }) => <p>{canPay ? 'a wallet to pay with MNEE' : 'no wallet needed'}</p>,
}));
vi.mock('../PaymentHistory', () => ({ PaymentHistory: () => <p>history</p> }));
vi.mock('../SubscriptionPlans', () => ({ SubscriptionPlans: () => <p>plans</p> }));

/** The hook's answer, as far as the page reads it. */
const answers = (answer: { data?: { billed_through: string | null }; isError?: boolean }) =>
  vi.mocked(useSubscription).mockReturnValue(answer as unknown as ReturnType<typeof useSubscription>);

describe('MneePayments', () => {
  beforeEach(() => vi.clearAllMocks());

  it.each([null, 'unconnected_store'])('says how to pay with MNEE when billed_through is %s', (billedThrough) => {
    answers({ data: { billed_through: billedThrough } });
    render(<MneePayments />);
    expect(screen.getAllByText(/MNEE/).length).toBeGreaterThan(1);
    expect(screen.getByText('a wallet to pay with MNEE')).toBeTruthy();
  });

  it.each([
    ['Shopify bills the plan', { data: { billed_through: 'store' } }],
    ['the plan is loading', {}],
    ['the plan cannot be read', { isError: true }],
  ])('does not say how to pay with MNEE while %s', (_, answer) => {
    answers(answer);
    render(<MneePayments />);
    expect(screen.queryByText(/MNEE/)).toBeNull();
    expect(screen.getByText('current plan')).toBeTruthy();
  });
});

// frontend/app/(dashboard)/payments/__tests__/payments-page.test.tsx

/**
 * FE-R2-1 (auth-rv-5): the payments page offered "BSV (MNEE)" next to Ethereum, with a
 * "Lower fees, faster transactions" banner, a BSV wallet card and HandCash/RelayX advice; the
 * backend refuses BSV payments (BUG-337: nothing can show that a BSV transaction paid the
 * plan). Only Ethereum is offered now. Inside Shopify the page still sends the merchant to the
 * Shopify billing settings.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  isEmbedded: false,
  push: vi.fn(),
  plansProps: [] as unknown[],
}));

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: mocks.isEmbedded }),
}));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: mocks.push }) }));

vi.mock('wagmi', () => ({ useChainId: () => 1 }));

vi.mock('@/lib/web3/config', () => ({
  getMneeContractAddress: () => '0x8ccedbAe4916b79da7F3F612EfB2EB93A2bFD6cF',
  getNetworkName: () => 'Ethereum Mainnet',
}));

// The page's cards are tested on their own: here only which of them it shows.
vi.mock('@/components/features/payments/EthWalletCard', () => ({ EthWalletCard: () => <p>Ethereum wallet card</p> }));
vi.mock('@/components/features/payments/BsvWalletCard', () => ({ BsvWalletCard: () => <p>BSV wallet card</p> }));
vi.mock('@/components/features/payments/CurrentPlan', () => ({ CurrentPlan: () => <p>Current plan card</p> }));
vi.mock('@/components/features/payments/PaymentHistory', () => ({ PaymentHistory: () => <p>Payment history card</p> }));
vi.mock('@/components/features/payments/SubscriptionPlans', () => ({
  SubscriptionPlans: (props: unknown) => {
    mocks.plansProps.push(props);
    return <p>Subscription plans card</p>;
  },
}));

import PaymentsPage from '@/app/(dashboard)/payments/page';

describe('PaymentsPage', () => {
  beforeEach(() => {
    mocks.isEmbedded = false;
    mocks.push.mockReset();
    mocks.plansProps = [];
  });

  it('offers MNEE on Ethereum only', () => {
    render(<PaymentsPage />);

    expect(screen.getByText('Ethereum wallet card')).toBeTruthy();
    expect(screen.getByText('Current plan card')).toBeTruthy();
    expect(screen.getByText('Subscription plans card')).toBeTruthy();
    expect(screen.getByText('Payment history card')).toBeTruthy();
    expect(screen.getByText(/Pay using MNEE tokens on Ethereum/)).toBeTruthy();
    expect(screen.getByText('0x8ccedbAe4916b79da7F3F612EfB2EB93A2bFD6cF')).toBeTruthy();
  });

  it('offers no BSV payment: no BSV choice, banner, wallet card or wallet advice', () => {
    render(<PaymentsPage />);

    expect(screen.queryByRole('button', { name: /BSV/ })).toBeNull();
    expect(screen.queryByText('BSV wallet card')).toBeNull();
    expect(document.body.textContent).not.toMatch(/BSV|Lower fees, faster transactions|HandCash|RelayX/);
  });

  it('asks the plans for Ethereum payments', () => {
    render(<PaymentsPage />);

    const props = mocks.plansProps.at(-1) as { activeNetwork?: string } | undefined;
    expect(props?.activeNetwork === undefined || props.activeNetwork === 'ethereum').toBe(true);
  });

  it('sends a merchant inside Shopify to the Shopify billing settings', () => {
    mocks.isEmbedded = true;

    render(<PaymentsPage />);

    expect(screen.getByRole('button', { name: 'Go to Billing Settings' })).toBeTruthy();
    expect(screen.queryByText('Subscription plans card')).toBeNull();
    expect(screen.queryByText('Ethereum wallet card')).toBeNull();
  });
});

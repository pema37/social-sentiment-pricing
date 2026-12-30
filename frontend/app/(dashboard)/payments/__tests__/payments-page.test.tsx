// frontend/app/(dashboard)/payments/__tests__/payments-page.test.tsx

/**
 * FE-R2-1 (auth-rv-5): the payments page offered "BSV (MNEE)" next to Ethereum, with a
 * "Lower fees, faster transactions" banner, a BSV wallet card and HandCash/RelayX advice; the
 * backend refuses BSV payments (BUG-337: nothing can show that a BSV transaction paid the
 * plan). Only Ethereum is offered now. Inside Shopify the page still sends the merchant to the
 * Shopify billing settings.
 *
 * BUG-835: the wallet's providers are around these payments only, and their package is loaded only
 * where they are shown, not inside Shopify.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  isEmbedded: false,
  push: vi.fn(),
  plansProps: [] as unknown[],
  walletLoaded: vi.fn(),
  billedThrough: undefined as string | null | undefined,
}));

vi.mock('@/lib/hooks/use-payments', () => ({
  useSubscription: () => ({ data: { tier: 'starter', billed_through: mocks.billedThrough } }),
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

vi.mock('@/lib/web3/Web3Provider', () => {
  mocks.walletLoaded();
  return { Web3Provider: ({ children }: { children: ReactNode }) => <div data-testid="wallet">{children}</div> };
});

// The page's cards are tested on their own: here only which of them it shows.
vi.mock('@/components/features/payments/EthWalletCard', () => ({ EthWalletCard: () => <p>Ethereum wallet card</p> }));
vi.mock('@/components/features/payments/CurrentPlan', () => ({ CurrentPlan: () => <p>Current plan card</p> }));
vi.mock('@/components/features/payments/PaymentHistory', () => ({ PaymentHistory: () => <p>Payment history card</p> }));
vi.mock('@/components/features/payments/SubscriptionPlans', () => ({
  SubscriptionPlans: (props: unknown) => {
    mocks.plansProps.push(props);
    return <p>Subscription plans card</p>;
  },
}));

import PaymentsPage from '@/app/(dashboard)/payments/page';

/** The page of a merchant outside Shopify. Its payments are loaded before it shows them, so that no test waits for that. */
async function renderWithPayments() {
  await import('@/components/features/payments/MneePayments');
  render(<PaymentsPage />);
}

const theWallet = () => screen.findByTestId('wallet');

// The first import of the payments takes seconds on a busy machine.
describe('PaymentsPage', { timeout: 120_000 }, () => {
  beforeEach(() => {
    mocks.isEmbedded = false;
    mocks.push.mockReset();
    mocks.billedThrough = undefined;
    mocks.plansProps = [];
  });

  // First: the other tests load the page's payments, and they stay loaded.
  it('sends a merchant inside Shopify to the Shopify billing settings, and loads no wallet', async () => {
    mocks.isEmbedded = true;

    render(<PaymentsPage />);

    expect(screen.getByRole('button', { name: 'Go to Billing Settings' })).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByText('Subscription plans card')).toBeNull();
    expect(screen.queryByText('Ethereum wallet card')).toBeNull();
    expect(mocks.walletLoaded).not.toHaveBeenCalled();
  });

  it('offers MNEE on Ethereum only, inside the wallet providers', async () => {
    await renderWithPayments();

    expect(screen.getByRole('status').textContent).toBe('Loading payments…');
    const wallet = within(await theWallet());
    for (const card of ['Ethereum wallet card', 'Subscription plans card']) expect(wallet.getByText(card)).toBeTruthy();
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.getByText('Ethereum wallet card')).toBeTruthy();
    expect(screen.getByText('Current plan card')).toBeTruthy();
    expect(screen.getByText('Subscription plans card')).toBeTruthy();
    expect(screen.getByText('Payment history card')).toBeTruthy();
    expect(screen.getByText(/Pay using MNEE tokens on Ethereum/)).toBeTruthy();
    expect(screen.getByText('0x8ccedbAe4916b79da7F3F612EfB2EB93A2bFD6cF')).toBeTruthy();
  });

  // BUG-1114: "Pay with MNEE stablecoin" stood above a plan that Shopify bills.
  it.each([
    ['store', false],
    ['unconnected_store', true], // once the plan is Free, another one is paid with MNEE
    [null, true],
  ])('speaks of MNEE only where a plan can be paid with it (billed through: %s)', async (billedThrough, speaks) => {
    mocks.billedThrough = billedThrough;
    await renderWithPayments();
    await theWallet();

    expect(/MNEE/.test(document.body.textContent ?? '')).toBe(speaks);
    expect(screen.getByText('Subscription plans card')).toBeTruthy();
  });

  it('offers no BSV payment: no BSV choice, banner, wallet card or wallet advice', async () => {
    await renderWithPayments();
    await theWallet();

    expect(screen.queryByRole('button', { name: /BSV/ })).toBeNull();
    expect(document.body.textContent).not.toMatch(/BSV|Lower fees, faster transactions|HandCash|RelayX/);
  });

  it('asks the plans for Ethereum payments', async () => {
    await renderWithPayments();
    await theWallet();

    const props = mocks.plansProps.at(-1) as { activeNetwork?: string } | undefined;
    expect(props?.activeNetwork === undefined || props.activeNetwork === 'ethereum').toBe(true);
  });
});

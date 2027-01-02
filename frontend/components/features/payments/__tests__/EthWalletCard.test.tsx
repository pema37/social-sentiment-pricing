// frontend/components/features/payments/__tests__/EthWalletCard.test.tsx

/**
 * BUG-111: when the MNEE balance cannot be read, the card says so instead of showing a
 * balance of "0.00 MNEE", which a merchant reads as an empty wallet.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import type { UseMNEEReturn } from '@/lib/web3';

type MneeState = Pick<UseMNEEReturn, 'balance' | 'isLoadingBalance' | 'balanceError' | 'refetchBalance'>;

const mocks = vi.hoisted(() => ({
  wallet: '0x1111111111111111111111111111111111111111' as const,
  isConnected: true,
  mnee: {
    balance: '0',
    isLoadingBalance: false,
    balanceError: null,
    refetchBalance: () => {},
  } as MneeState,
  apiGet: vi.fn(),
  apiPut: vi.fn(),
}));

vi.mock('wagmi', () => ({
  useAccount: () => ({ address: mocks.isConnected ? mocks.wallet : undefined, isConnected: mocks.isConnected }),
  useDisconnect: () => ({ disconnect: () => {} }),
  useChainId: () => 11155111,
}));

vi.mock('@rainbow-me/rainbowkit', () => ({
  useConnectModal: () => ({ openConnectModal: () => {} }),
}));

vi.mock('@/lib/web3/useMNEE', () => ({ useMNEE: () => mocks.mnee }));

vi.mock('@/lib/web3/config', () => ({
  getMneeContractAddress: () => '0x0e19B3fDa7336373DFeaCB6F945a72d39bFe2dB9',
  getEtherscanUrl: () => 'https://sepolia.etherscan.io',
  getNetworkName: () => 'Sepolia Testnet',
}));

vi.mock('@/lib/api/client', () => ({
  api: { get: mocks.apiGet, put: mocks.apiPut },
}));

import { EthWalletCard } from '@/components/features/payments/EthWalletCard';

const WALLET = mocks.wallet;

describe('EthWalletCard where nothing can be paid with MNEE (BUG-1142)', () => {
  beforeEach(() => {
    mocks.isConnected = false;
    mocks.apiGet.mockReset();
    mocks.apiPut.mockReset();
  });
  afterEach(() => {
    mocks.isConnected = true;
  });

  it('asks for no wallet', async () => {
    mocks.apiGet.mockResolvedValue({ eth_wallet_address: null, bsv_wallet_address: null });
    const { container, rerender } = render(<EthWalletCard canPay={false} />);

    await waitFor(() => expect(mocks.apiGet).toHaveBeenCalled());
    expect(container.textContent).toBe('');

    rerender(<EthWalletCard canPay />);
    expect(container.textContent).toContain('Connect your Ethereum wallet to pay with MNEE ERC-20 tokens.');
  });

  it('shows a saved wallet, which can be removed, and asks for no connection', async () => {
    mocks.apiGet.mockResolvedValue({ eth_wallet_address: WALLET, bsv_wallet_address: null });
    mocks.apiPut.mockResolvedValue({ eth_wallet_address: null, bsv_wallet_address: null });
    const { container, rerender } = render(<EthWalletCard canPay />);
    // The card of a saved wallet: until it is read, there is a "Connect Wallet" too.
    expect(await screen.findByText(/Connect a wallet to see your balance and make payments\./)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Connect Wallet' })).toBeTruthy();

    rerender(<EthWalletCard canPay={false} />);
    expect(screen.getByText('Wallet Address')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Connect Wallet' })).toBeNull();
    expect(container.textContent).not.toContain('make payments');

    fireEvent.click(screen.getByRole('button', { name: 'Remove wallet address' }));
    await waitFor(() => expect(container.textContent).toBe(''));
    expect(mocks.apiPut).toHaveBeenCalledWith('/api/v1/users/me/wallet', { eth_wallet_address: null });
  });
});

describe('EthWalletCard MNEE balance', () => {
  beforeEach(() => {
    mocks.apiGet.mockReset().mockResolvedValue({ eth_wallet_address: WALLET, bsv_wallet_address: null });
    mocks.apiPut.mockReset().mockResolvedValue({ eth_wallet_address: WALLET, bsv_wallet_address: null });
    Object.assign(mocks.mnee, {
      balance: '0',
      isLoadingBalance: false,
      balanceError: null,
      refetchBalance: vi.fn(),
    });
  });

  it('shows an error state, not "0.00 MNEE", when the balance cannot be read', async () => {
    mocks.mnee.balanceError = new Error('HTTP request failed. URL: https://rpc.example');
    render(<EthWalletCard />);
    await screen.findByText('MNEE Balance');

    expect(screen.queryByText(/0\.00 MNEE/)).toBeNull();
    expect(screen.queryByText(/\$0\.00 USD/)).toBeNull();
    screen.getByText('Balance unavailable');
    // The RPC error text is not shown to the merchant.
    expect(screen.queryByText(/rpc\.example/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(mocks.mnee.refetchBalance).toHaveBeenCalledTimes(1);
  });

  it('shows a balance that was read as zero as "0.00 MNEE"', async () => {
    render(<EthWalletCard />);

    expect(await screen.findByText('0.00 MNEE')).toBeTruthy();
    expect(screen.queryByText('Balance unavailable')).toBeNull();
  });

  it('shows the balance that was read', async () => {
    mocks.mnee.balance = '12.5';
    render(<EthWalletCard />);

    expect(await screen.findByText('12.50 MNEE')).toBeTruthy();
    screen.getByText('≈ $12.50 USD');
  });

  it('shows the loading placeholder while the balance loads, not an error', async () => {
    mocks.mnee.isLoadingBalance = true;
    render(<EthWalletCard />);

    await screen.findByText('MNEE Balance');
    expect(screen.queryByText('Balance unavailable')).toBeNull();
    expect(screen.queryByText(/MNEE$/)).toBeNull();
  });
});

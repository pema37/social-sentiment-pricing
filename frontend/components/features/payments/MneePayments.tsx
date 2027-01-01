// frontend/components/features/payments/MneePayments.tsx

'use client';

import { mainnet } from 'wagmi/chains';
import { SectionHeader } from '@/components/ui/SectionHeader';
import { CurrentPlan } from './CurrentPlan';
import { EthWalletCard } from './EthWalletCard';
import { PaymentHistory } from './PaymentHistory';
import { SubscriptionPlans } from './SubscriptionPlans';
import { useSubscription } from '@/lib/hooks/use-payments';
import { getMneeContractAddress, getNetworkName } from '@/lib/web3/config';
import { Web3Provider } from '@/lib/web3/Web3Provider';

/**
 * The MNEE payments of a merchant outside Shopify (inside Shopify, Shopify bills the plan):
 * the wallet, the plan, the plans to choose from and the payment history.
 *
 * Payments are made on Ethereum (MNEE ERC-20).
 * FIXED (2026-12-11, FE-R2-1): the payments page also offered "BSV (MNEE)", with a "Lower fees,
 * faster transactions" banner, a BSV wallet card and HandCash/RelayX advice; the backend
 * refuses BSV payments (BUG-337), so that choice could only fail.
 */
export function MneePayments() {
  return (
    <Web3Provider>
      <WalletPlansAndPayments />
    </Web3Provider>
  );
}

function WalletPlansAndPayments() {
  // Payments go to this contract, whatever chain the wallet is on.
  const mneeContract = getMneeContractAddress(mainnet.id);
  const networkName = getNetworkName(mainnet.id);
  // While Shopify bills the plan, nothing can be paid with MNEE (BUG-1114). Until the plan is
  // read, the page does not know who bills it, and does not say how to pay with MNEE either (BUG-1142).
  const { data: subscription } = useSubscription();
  const paysWithMnee = subscription !== undefined && subscription.billed_through !== 'store';

  return (
    <div className="space-y-8">
      <SectionHeader
        title="Payments & Subscription"
        description={
          paysWithMnee ? 'Manage your wallet and subscription plan. Pay with MNEE stablecoin.' : 'Your plan and your payments.'
        }
      />

      {/* Network Info Banner */}
      {paysWithMnee && (
        <div className="bg-purple-50 border border-purple-200 rounded-lg p-4">
          <p className="text-sm text-purple-800">
            <strong>MNEE ERC-20</strong> — Pay using MNEE tokens on Ethereum.
            Connect your MetaMask or WalletConnect-compatible wallet.
          </p>
        </div>
      )}

      {/* Wallet and Current Plan */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <EthWalletCard canPay={paysWithMnee} />
        <CurrentPlan />
      </div>

      {/* Subscription Plans */}
      <div>
        <h2 className="text-xl font-semibold mb-4">Subscription Plans</h2>
        <SubscriptionPlans />
      </div>

      {/* Payment History */}
      <PaymentHistory />

      {/* Info Section */}
      {paysWithMnee && (
        <div className="bg-blue-50 border border-blue-200 rounded-lg p-6">
          <h3 className="font-semibold text-blue-900 mb-2">About MNEE Payments</h3>
          <div className="text-sm text-blue-800 space-y-2">
            <p>
              <strong>MNEE</strong> is a stablecoin where 1 MNEE = $1 USD.
            </p>
            <p>
              On Ethereum, MNEE is an ERC-20 token. Connect your wallet (MetaMask, Rainbow, etc.) to pay for subscriptions.
              Contract ({networkName}): <code className="bg-blue-100 px-1 rounded text-xs">{mneeContract}</code>
            </p>
          </div>
        </div>
      )}
    </div>
  );
}

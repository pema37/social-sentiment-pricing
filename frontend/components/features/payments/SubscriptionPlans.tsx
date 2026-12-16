'use client';

import { useState, useEffect, useRef } from 'react';
import { Check, Star, Zap, Building2, Sparkles } from 'lucide-react';
import { useAccount } from 'wagmi';
import { Card } from '@/components/ui/Card';
import { Button } from '@/components/ui/Button';
import { PayWithMNEE } from './PayWithMNEE';
import { usePlans, useSubscription, useSubscribe, useConfirmPayment, useDowngradeToFree } from '@/lib/hooks/use-payments';
import { useToast } from '@/lib/hooks/use-toast';
import { DEFAULT_PAYMENT_NETWORK, confirmationOutcome } from '@/lib/api/payments';
import type { SubscriptionPlan, SubscriptionTier } from '@/types/payment';

// =============================================================================
// Constants
// =============================================================================

const TIER_ICONS: Record<SubscriptionTier, React.ReactNode> = {
  free: <Sparkles className="h-6 w-6" />,
  starter: <Zap className="h-6 w-6" />,
  professional: <Star className="h-6 w-6" />,
  enterprise: <Building2 className="h-6 w-6" />,
};

const TIER_COLORS: Record<SubscriptionTier, string> = {
  free: 'bg-gray-100 text-gray-600',
  starter: 'bg-blue-100 text-blue-600',
  professional: 'bg-purple-100 text-purple-600',
  enterprise: 'bg-orange-100 text-orange-600',
};

// =============================================================================
// Types
// =============================================================================

interface PlanCardProps {
  plan: SubscriptionPlan;
  currentTier: SubscriptionTier;
  onSelect: (tier: SubscriptionTier) => void;
  isLoading: boolean;
  /** No plan can be chosen meanwhile (a sent transaction waits for its confirmation). */
  disabled?: boolean;
}

/** A transaction that was sent and that the backend has not confirmed yet: it can be confirmed again. */
interface UnconfirmedTransaction {
  txHash: string;
  /** 'pending': the backend cannot check it yet; 'error': the confirmation request failed. */
  kind: 'pending' | 'error';
  message: string;
}

interface PaymentInfo {
  status: string;
  amount: string;
  payment_address: string;
  payment_id: string;  // Added for confirm call
  network: string;
  memo: string;
  tier: SubscriptionTier;
}

// =============================================================================
// Plan Card Component
// =============================================================================

function PlanCard({ plan, currentTier, onSelect, isLoading, disabled = false }: PlanCardProps) {
  const isCurrentPlan = plan.id === currentTier;
  const isProfessional = plan.id === 'professional';
  
  // Determine if this is a lower paid tier (not free, but below current)
  const tierOrder: SubscriptionTier[] = ['free', 'starter', 'professional', 'enterprise'];
  const currentIndex = tierOrder.indexOf(currentTier);
  const planIndex = tierOrder.indexOf(plan.id);
  const isLowerPaidTier = plan.id !== 'free' && planIndex < currentIndex;

  return (
    <Card
      className={`p-6 relative ${
        isProfessional ? 'border-2 border-purple-500 shadow-lg' : ''
      } ${isCurrentPlan ? 'bg-green-50 border-green-500' : ''}`}
    >
      {isProfessional && (
        <div className="absolute -top-3 left-1/2 -translate-x-1/2">
          <span className="bg-purple-500 text-white text-xs font-bold px-3 py-1 rounded-full">
            MOST POPULAR
          </span>
        </div>
      )}

      {isCurrentPlan && (
        <div className="absolute -top-3 right-4">
          <span className="bg-green-500 text-white text-xs font-bold px-3 py-1 rounded-full">
            CURRENT PLAN
          </span>
        </div>
      )}

      <div className="text-center mb-6">
        <div
          className={`inline-flex p-3 rounded-full ${TIER_COLORS[plan.id]} mb-3`}
        >
          {TIER_ICONS[plan.id]}
        </div>
        <h3 className="text-xl font-bold">{plan.name}</h3>
        <div className="mt-2">
          <span className="text-3xl font-bold">${plan.monthly_price}</span>
          <span className="text-gray-500">/month</span>
        </div>
        {plan.id !== 'free' && (
          <p className="text-sm text-gray-500 mt-1">
            Paid in MNEE (1 MNEE = $1 USD)
          </p>
        )}
      </div>

      <div className="space-y-3 mb-6">
        <div className="flex items-center justify-between text-sm">
          <span className="text-gray-600">Products</span>
          <span className="font-medium">
            {plan.products_limit === -1 ? 'Unlimited' : plan.products_limit}
          </span>
        </div>
        <div className="flex items-center justify-between text-sm">
          <span className="text-gray-600">Competitors</span>
          <span className="font-medium">
            {plan.competitors_limit === -1 ? 'Unlimited' : plan.competitors_limit}
          </span>
        </div>
        <div className="flex items-center justify-between text-sm">
          <span className="text-gray-600">API Calls</span>
          <span className="font-medium">
            {plan.api_calls_limit === -1
              ? 'Unlimited'
              : plan.api_calls_limit.toLocaleString()}
          </span>
        </div>
      </div>

      <div className="border-t pt-4 mb-6">
        <p className="text-sm font-medium mb-2">Features:</p>
        <ul className="space-y-2">
          {plan.features.map((feature, index) => (
            <li key={index} className="flex items-start gap-2 text-sm">
              <Check className="h-4 w-4 text-green-500 mt-0.5 shrink-0" />
              <span>{feature}</span>
            </li>
          ))}
        </ul>
      </div>

      <Button
        onClick={() => onSelect(plan.id)}
        disabled={isCurrentPlan || isLoading || isLowerPaidTier || disabled}
        variant={isProfessional ? 'primary' : 'secondary'}
        className={`w-full ${isProfessional ? 'bg-purple-600 hover:bg-purple-700' : ''}`}
        isLoading={isLoading}
      >
        {isCurrentPlan
          ? 'Current Plan'
          : isLowerPaidTier
          ? 'Lower Tier'
          : plan.id === 'free'
          ? 'Downgrade to Free'
          : `Upgrade to ${plan.name}`}
      </Button>
    </Card>
  );
}

// =============================================================================
// Ethereum Payment Component
// =============================================================================

interface EthereumPaymentProps {
  paymentInfo: PaymentInfo;
  onSuccess: (txHash: string) => void;
  onCancel: () => void;
}

function EthereumPayment({ paymentInfo, onSuccess, onCancel }: EthereumPaymentProps) {
  const { isConnected } = useAccount();
  
  if (!paymentInfo.payment_address) {
    return (
      <Card className="p-6 bg-red-50 border-red-200">
        <h3 className="text-lg font-semibold text-red-800 mb-2">Configuration Error</h3>
        <p className="text-sm text-red-700">
          Ethereum payments are not configured. Please contact support.
        </p>
        <Button onClick={onCancel} variant="secondary" className="mt-4">
          Go Back
        </Button>
      </Card>
    );
  }

  if (!isConnected) {
    return (
      <Card className="p-6 bg-yellow-50 border-yellow-200">
        <h3 className="text-lg font-semibold text-yellow-800 mb-2">Wallet Not Connected</h3>
        <p className="text-sm text-yellow-700 mb-4">
          Please connect your MetaMask or WalletConnect wallet to pay with MNEE on Ethereum.
        </p>
        <Button onClick={onCancel} variant="secondary">
          Go Back
        </Button>
      </Card>
    );
  }

  return (
    <Card className="p-6 bg-purple-50 border-purple-200">
      <h3 className="text-lg font-semibold text-purple-900 mb-4">
        Complete Your Payment
      </h3>
      
      <div className="space-y-4 mb-6">
        <div>
          <span className="text-sm text-gray-600">Plan:</span>
          <p className="font-semibold capitalize">{paymentInfo.tier}</p>
        </div>
        <div>
          <span className="text-sm text-gray-600">Amount:</span>
          <p className="font-bold text-2xl text-purple-700">{paymentInfo.amount} MNEE</p>
          <p className="text-sm text-gray-500">≈ ${paymentInfo.amount} USD</p>
        </div>
        <div>
          <span className="text-sm text-gray-600">Sending to:</span>
          <p className="font-mono text-xs bg-white p-2 rounded border break-all">
            {paymentInfo.payment_address}
          </p>
        </div>
      </div>

      {/* PayWithMNEE triggers MetaMask! */}
      <PayWithMNEE
        amount={paymentInfo.amount}
        recipients={paymentInfo.payment_address}
        orderId={paymentInfo.memo}
        onSuccess={onSuccess}
        onError={(error) => {
          console.error('Payment failed:', error);
        }}
        buttonText={`Pay ${paymentInfo.amount} MNEE`}
      />

      <Button 
        onClick={onCancel} 
        variant="secondary" 
        className="w-full mt-3"
      >
        Cancel
      </Button>
    </Card>
  );
}

// =============================================================================
// Unconfirmed Payment Component
// =============================================================================

interface UnconfirmedPaymentProps {
  transaction: UnconfirmedTransaction;
  onRetry: () => void;
  /** Drops the payment request, so a plan can be chosen again. */
  onDismiss: () => void;
}

/**
 * A sent transaction the backend has not confirmed: pending (it cannot be checked yet) or not
 * confirmed because the request failed. Either way the transaction was sent, so it is shown
 * with an action that confirms the same transaction again (no second payment is offered), and
 * one that dismisses it (a request that keeps failing left only a page reload).
 */
function UnconfirmedPayment({ transaction, onRetry, onDismiss }: UnconfirmedPaymentProps) {
  const pending = transaction.kind === 'pending';

  return (
    <Card className={`p-6 ${pending ? 'bg-yellow-50 border-yellow-200' : 'bg-red-50 border-red-200'}`}>
      <h3 className={`text-lg font-semibold mb-2 ${pending ? 'text-yellow-800' : 'text-red-800'}`}>
        {pending ? 'Payment pending' : 'Could not confirm payment'}
      </h3>
      <p className={`text-sm ${pending ? 'text-yellow-700' : 'text-red-700'}`}>{transaction.message}</p>
      {!pending && (
        <p className="text-sm text-red-700 mt-1">
          Your transaction was sent: check it again to activate your plan.
        </p>
      )}

      <div className="mt-4">
        <span className="text-sm text-gray-600">Transaction:</span>
        <p className="font-mono text-xs bg-white p-2 rounded border break-all">{transaction.txHash}</p>
        <p className="text-xs text-gray-600 mt-1">
          If you dismiss this, keep the transaction hash: support can confirm the payment with it.
        </p>
      </div>

      <div className="mt-4 flex gap-3">
        <Button onClick={onRetry} variant="primary">
          Check payment again
        </Button>
        <Button onClick={onDismiss} variant="secondary">
          Dismiss
        </Button>
      </div>
    </Card>
  );
}

// =============================================================================
// Main Component
// =============================================================================

export function SubscriptionPlans() {
  const { data: plansData, isLoading: plansLoading } = usePlans();
  const { data: subscription, isLoading: subLoading, refetch: refetchSubscription } = useSubscription();
  const subscribeMutation = useSubscribe();
  const confirmMutation = useConfirmPayment();
  const downgradeToFreeMutation = useDowngradeToFree();
  const toast = useToast();

  const [selectedTier, setSelectedTier] = useState<SubscriptionTier | null>(null);
  const [paymentInfo, setPaymentInfo] = useState<PaymentInfo | null>(null);
  const [isConfirming, setIsConfirming] = useState(false);
  const [unconfirmed, setUnconfirmed] = useState<UnconfirmedTransaction | null>(null);
  const refetchTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Cleanup timeout on unmount
  useEffect(() => {
    return () => {
      if (refetchTimerRef.current) {
        clearTimeout(refetchTimerRef.current);
      }
    };
  }, []);

  // Payments are made on Ethereum: the backend refuses BSV (BUG-337, FE-R2-1). The payment
  // request no longer has to be dropped when the network changes (BUG-328): it cannot change.

  const handleSelectPlan = async (tier: SubscriptionTier) => {
    setSelectedTier(tier);

    try {
      // Handle downgrade to free separately (no payment needed)
      if (tier === 'free') {
        await downgradeToFreeMutation.mutateAsync();
        toast.success({
          title: 'Plan Changed',
          message: 'You are now on the Free plan.',
        });
        setSelectedTier(null);
        refetchSubscription();
        return;
      }

      // For paid tiers, create payment request
      const result = await subscribeMutation.mutateAsync({ 
        tier, 
        network: DEFAULT_PAYMENT_NETWORK
      });
      
      setPaymentInfo({
        status: 'pending',
        amount: result.amount,
        payment_address: result.payment_address,
        payment_id: result.payment_id,
        network: DEFAULT_PAYMENT_NETWORK,
        memo: result.memo,
        tier: tier,
      });

      toast.info({
        title: 'Payment Required',
        message: `Send ${result.amount} MNEE to complete your subscription.`,
      });
    } catch (error) {
      console.error('Subscribe error:', error);
      toast.error({
        title: 'Error',
        message: 'Failed to process subscription. Please try again.',
      });
      setSelectedTier(null);
    }
  };

  // The payment is over (its plan is active, it was refused, or the merchant dismissed it): a
  // new one can be started.
  const finishPayment = () => {
    setPaymentInfo(null);
    setSelectedTier(null);
    setUnconfirmed(null);
    // Refetch subscription to get updated tier
    if (refetchTimerRef.current) {
      clearTimeout(refetchTimerRef.current);
    }
    refetchTimerRef.current = setTimeout(() => {
      refetchSubscription();
    }, 2000);
  };

  /**
   * Ask the backend to confirm the payment with the transaction `txHash` (sent by the wallet,
   * or sent earlier and not confirmed yet).
   *
   * FIXED (2026-12-11, FE-R2-3): an answer with success false showed a green "Payment
   * Received!", a failed request "Transaction confirmed. Subscription will activate shortly.",
   * and the payment was dropped either way, with no way to confirm the transaction again.
   * Success is shown only for success true. "processing" (the transaction cannot be checked
   * yet) is shown as pending, with the server's message and an action that confirms the same
   * transaction again; so is a request that failed (the transaction was sent). Any other answer
   * is a refusal: the server's message, as an error.
   *
   * FIXED (2026-12-14, follow-up): a payment confirmed before, but not with this transaction
   * (success false, "confirmed"), read "Payment not confirmed": it is a warning now. A refusal
   * that leaves a "processing" payment as it is (it waits for another transaction) is a refusal,
   * not pending (confirmationOutcome).
   */
  const confirmTransaction = async (txHash: string) => {
    if (!paymentInfo?.payment_id) {
      toast.error({
        title: 'Error',
        message: 'Payment ID not found. Please try again.',
      });
      return;
    }

    setIsConfirming(true);

    try {
      const response = await confirmMutation.mutateAsync({
        paymentId: paymentInfo.payment_id,
        data: {
          transaction_hash: txHash,
          network: paymentInfo.network,
        },
      });

      const outcome = confirmationOutcome(response);
      if (outcome === 'activated') {
        toast.success({
          title: 'Subscription Activated!',
          message: `You are now on the ${response.subscription_tier || paymentInfo.tier} plan.`,
        });
        finishPayment();
      } else if (outcome === 'confirmed-by-another') {
        // Its plan was activated by that confirmation (the subscription is fetched again); this
        // transaction confirmed nothing.
        toast.warning({
          title: 'Payment already confirmed',
          message:
            'This payment is already confirmed, but not with this transaction. ' +
            'If you sent MNEE for it twice, contact support.',
        });
        finishPayment();
      } else if (outcome === 'pending') {
        setUnconfirmed({
          txHash,
          kind: 'pending',
          message: response.message || 'Payment not confirmed yet. Try again in a few minutes.',
        });
      } else {
        toast.error({
          title: 'Payment not confirmed',
          message: response.message || 'The payment could not be confirmed.',
        });
        finishPayment();
      }
    } catch (error) {
      console.error('Confirm error:', error);
      const message =
        error instanceof Error && error.message.trim()
          ? error.message
          : 'The payment could not be confirmed. Please try again.';
      toast.error({ title: 'Could not confirm payment', message });
      setUnconfirmed({ txHash, kind: 'error', message });
    } finally {
      setIsConfirming(false);
    }
  };

  const handleCancelPayment = () => {
    setPaymentInfo(null);
    setSelectedTier(null);
  };

  // Loading state
  if (plansLoading || subLoading) {
    return (
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
        {[1, 2, 3, 4].map((i) => (
          <Card key={i} className="p-6 animate-pulse">
            <div className="h-32 bg-gray-200 rounded mb-4"></div>
            <div className="h-4 bg-gray-200 rounded w-3/4 mb-2"></div>
            <div className="h-4 bg-gray-200 rounded w-1/2"></div>
          </Card>
        ))}
      </div>
    );
  }

  const plans = plansData?.plans || [];
  const currentTier = subscription?.tier || 'free';

  return (
    <div className="space-y-6">
      {/* Plan Cards */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
        {plans.map((plan) => (
          <PlanCard
            key={plan.id}
            plan={plan}
            currentTier={currentTier}
            onSelect={handleSelectPlan}
            isLoading={(subscribeMutation.isPending || downgradeToFreeMutation.isPending) && selectedTier === plan.id}
            disabled={isConfirming || unconfirmed !== null}
          />
        ))}
      </div>

      {/* Confirming State */}
      {isConfirming && (
        <Card className="p-6 bg-blue-50 border-blue-200">
          <div className="flex items-center justify-center gap-3">
            <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-blue-600"></div>
            <span className="text-blue-800 font-medium">Confirming payment...</span>
          </div>
        </Card>
      )}

      {/* A sent transaction the backend has not confirmed yet */}
      {unconfirmed && !isConfirming && (
        <UnconfirmedPayment
          transaction={unconfirmed}
          onRetry={() => void confirmTransaction(unconfirmed.txHash)}
          onDismiss={finishPayment}
        />
      )}

      {/* Payment Section (MNEE on Ethereum) */}
      {paymentInfo && paymentInfo.status === 'pending' && !isConfirming && !unconfirmed && (
        <EthereumPayment
          paymentInfo={paymentInfo}
          onSuccess={confirmTransaction}
          onCancel={handleCancelPayment}
        />
      )}
    </div>
  );
}

export default SubscriptionPlans;



// frontend/lib/api/payments.ts

/**
 * Payment API Client
 * 
 * Handles all MNEE payment-related API calls to our backend.
 */

import { api } from './client';
import type {
  WalletInfo,
  WalletUpdateRequest,
  BalanceInfo,
  PlansResponse,
  SubscriptionPlan,
  Subscription,
  SubscribeRequest,
  PaymentRequest,
  Payment,
  PaymentHistoryResponse,
  SubscriptionTier,
  SubscriptionStatus,
  PaymentStatus,
  PaymentType,
} from '@/types/payment';

// =============================================================================
// API Response Types (what the backend actually returns)
// =============================================================================

interface ApiPlan {
  tier: string;
  name: string;
  price_monthly: number;
  price_yearly: number;
  product_limit: number;
  features: string[];
}

interface ApiSubscription {
  tier: string;
  status: string;
  current_period_start: string | null;
  current_period_end: string | null;
  product_limit: number;
  products_used: number;
}

interface ApiPayment {
  id: string;
  amount: string;
  status: string;
  payment_type: string;
  created_at: string;
  transaction_hash: string | null;
  /** The network the payment was requested on ("ethereum"); null or missing: not known. */
  network?: unknown;
}

/**
 * A payment as the payment history and getPayment give it: a Payment, with the network its
 * transaction is on (null: not known). Read it with paymentNetworkOf, which takes any Payment.
 */
export type PaymentRecord = Payment & { network: string | null };

/**
 * The backend's answer to a confirmation (ConfirmPaymentResponse). success is true only when
 * the payment is confirmed by this transaction and its plan active (also when it was confirmed
 * by it before, so an answer that was lost can be asked for again); payment_status is the
 * payment's status afterwards: "processing" when the transaction cannot be checked yet (confirm
 * it again later with the same hash), "failed" or unchanged when it was refused (message: why).
 * Read it with confirmationOutcome.
 */
export interface ConfirmPaymentResult {
  success: boolean;
  message: string;
  payment_id?: string | null;
  payment_status?: string | null;
  subscription_tier?: string | null;
  subscription_status?: string | null;
  verified_on_chain?: boolean;
}

/**
 * What a confirmation's answer means for the transaction that was sent:
 * - 'activated': the transaction confirmed the payment; its plan is active.
 * - 'confirmed-by-another': the payment was confirmed before, but not by this transaction.
 * - 'pending': the transaction cannot be checked yet; confirm it again later.
 * - 'refused': the transaction cannot confirm the payment (message: why).
 */
export type ConfirmationOutcome = 'activated' | 'confirmed-by-another' | 'pending' | 'refused';

/**
 * The backend's refusals that leave a "processing" payment as it is (texts of
 * backend/services/payment/subscription_service.py). Confirming the same transaction again cannot
 * change them, unlike its "not confirmed yet" answer, which has the same payment_status. Only the
 * refusal this page can meet is listed: the payment waits for another transaction (one sent from
 * another tab for the same payment request). An answer not listed stays 'pending', so a changed
 * text still lets the merchant confirm again (and dismiss).
 */
const REFUSALS_OF_A_PROCESSING_PAYMENT: ReadonlySet<string> = new Set([
  "This payment is being verified with another transaction. Confirm it with that transaction's hash.",
]);

/**
 * What the confirmation's answer `result` means for the transaction it was asked about
 * (see ConfirmationOutcome).
 *
 * FIXED (2026-12-14, FE-R2-3 follow-up): a payment confirmed with another transaction (success
 * false, "confirmed") read "Payment not confirmed", and a refusal of a "processing" payment was
 * shown as pending, with a "check again" that could only repeat it.
 */
export function confirmationOutcome(result: ConfirmPaymentResult): ConfirmationOutcome {
  if (result.success) return 'activated';
  if (result.payment_status === 'confirmed') return 'confirmed-by-another';
  if (result.payment_status === 'processing' && !REFUSALS_OF_A_PROCESSING_PAYMENT.has(result.message)) {
    return 'pending';
  }
  return 'refused';
}

/** The network a payment request names unless told otherwise: the only one the backend accepts (BUG-337). */
export const DEFAULT_PAYMENT_NETWORK = 'ethereum';

// =============================================================================
// Tier Configuration (single source of truth)
// =============================================================================

const TIER_CONFIG: Record<string, {
  name: string;
  price: string;
  competitors: number;
  apiCalls: number;
  features: string[];
}> = {
  free: {
    name: 'Free',
    price: '0.00',
    competitors: 0,
    apiCalls: 1000,
    features: ['Up to 5 products', 'Basic sentiment analysis', 'Daily price updates', 'Email support'],
  },
  starter: {
    name: 'Starter',
    price: '29.00',
    competitors: 3,
    apiCalls: 10000,
    features: ['Up to 50 products', 'Advanced sentiment analysis', 'Hourly price updates', 'Competitor tracking (3)', 'Priority email support'],
  },
  professional: {
    name: 'Professional',
    price: '99.00',
    competitors: 10,
    apiCalls: 100000,
    features: ['Up to 500 products', 'Real-time sentiment', 'Real-time price updates', 'Competitor tracking (10)', 'API access', 'Dedicated support'],
  },
  enterprise: {
    name: 'Enterprise',
    price: '299.00',
    competitors: -1,
    apiCalls: -1,
    features: ['Unlimited products', 'Real-time sentiment', 'Real-time price updates', 'Unlimited competitors', 'Full API access', 'Custom integrations', '24/7 support', 'SLA guarantee'],
  },
};

/**
 * Get tier configuration with fallback to free
 */
function getTierConfig(tier: string) {
  return TIER_CONFIG[tier] || TIER_CONFIG.free;
}

/**
 * Transform API subscription response to frontend Subscription type
 */
function transformApiSubscription(apiSub: ApiSubscription): Subscription {
  const config = getTierConfig(apiSub.tier);
  
  return {
    tier: apiSub.tier as SubscriptionTier,
    name: config.name,
    status: apiSub.status as SubscriptionStatus,
    monthly_price: config.price,
    current_period_start: apiSub.current_period_start,
    current_period_end: apiSub.current_period_end,
    limits: {
      products: apiSub.product_limit,
      competitors: config.competitors,
      api_calls: config.apiCalls,
    },
    features: config.features,
  };
}

// =============================================================================
// Wallet Endpoints
// =============================================================================

/**
 * Get current user's wallet info and balance
 */
export async function getWallet(): Promise<WalletInfo> {
  return api.get<WalletInfo>('/api/v1/payments/wallet');
}

/**
 * Update user's BSV wallet address
 */
export async function updateWallet(data: WalletUpdateRequest): Promise<WalletInfo> {
  return api.put<WalletInfo>('/api/v1/payments/wallet', data);
}

/**
 * Remove user's wallet address
 */
export async function removeWallet(): Promise<void> {
  return api.delete<void>('/api/v1/payments/wallet');
}

/**
 * Check balance for any BSV address
 */
export async function checkBalance(address: string): Promise<BalanceInfo> {
  return api.get<BalanceInfo>(`/api/v1/payments/balance/${address}`);
}

// =============================================================================
// Subscription Endpoints
// =============================================================================

/**
 * Get all available subscription plans
 */
export async function getPlans(): Promise<PlansResponse> {
  const apiPlans = await api.get<ApiPlan[]>('/api/v1/payments/plans');
  
  const plans: SubscriptionPlan[] = apiPlans.map((plan) => {
    const config = getTierConfig(plan.tier);
    return {
      id: plan.tier as SubscriptionTier,
      name: plan.name,
      monthly_price: (plan.price_monthly ?? 0).toFixed(2),
      products_limit: plan.product_limit,
      competitors_limit: config.competitors,
      api_calls_limit: config.apiCalls,
      features: plan.features,
      popular: plan.tier === 'professional',
    };
  });

  return { plans };
}

/**
 * Get current user's subscription
 */
export async function getSubscription(): Promise<Subscription> {
  const apiSub = await api.get<ApiSubscription>('/api/v1/payments/subscription');
  return transformApiSubscription(apiSub);
}

/**
 * Downgrade current subscription to free tier
 * No payment required - immediately moves user to free plan
 */
export async function downgradeToFree(): Promise<Subscription> {
  const apiSub = await api.post<ApiSubscription>('/api/v1/payments/downgrade-to-free', {});
  return transformApiSubscription(apiSub);
}

/**
 * Subscribe to a plan (creates payment request)
 *
 * FIXED (2026-12-11, FE-R2-1): with no network named, the request named "bsv" and came with
 * HandCash/RelayX instructions; the backend accepts Ethereum payments only (BUG-337). It
 * names Ethereum now. A network the caller names is sent as it is (the backend refuses BSV
 * with its own message).
 */
export async function subscribe(data: SubscribeRequest): Promise<PaymentRequest> {
  const response = await api.post<{
    payment_id: string;
    amount: string;
    recipient_address: string;
    memo: string;
    expires_at: string;
    network: string;
  }>('/api/v1/payments/subscribe', {
    tier: data.tier,
    billing_cycle: 'monthly',
    network: data.network ?? DEFAULT_PAYMENT_NETWORK,
  });
  
  return {
    payment_id: response.payment_id,
    status: 'pending',
    tier: data.tier,
    amount: response.amount,
    currency: 'MNEE',
    payment_address: response.recipient_address,
    memo: response.memo,
    expires_at: response.expires_at,
    instructions: {
      step1: 'Click "Pay" to open MetaMask',
      step2: `Confirm sending ${response.amount} MNEE`,
      step3: 'Wait for transaction confirmation',
      step4: 'Your subscription will activate automatically',
    },
  };
}

// =============================================================================
// Payment Endpoints
// =============================================================================

/** A network as the API names it, lower-cased; null when it names none. */
function networkName(network: unknown): string | null {
  if (typeof network !== 'string') return null;
  return network.trim().toLowerCase() || null;
}

/**
 * The network of a payment's transaction ("ethereum"), null when it is not known. Takes any
 * Payment: the history's (PaymentRecord) say it, other Payment objects do not.
 */
export function paymentNetworkOf(payment: Payment): string | null {
  return 'network' in payment ? networkName(payment.network) : null;
}

/** The block explorers of the networks a payment's transaction can be on. */
const TRANSACTION_EXPLORERS: Record<string, string> = {
  // Ethereum mainnet: the network the backend verifies payments on (Etherscan, chain id 1)
  ethereum: 'https://etherscan.io/tx/',
  // Payments made before BUG-337 refused BSV
  bsv: 'https://whatsonchain.com/tx/',
};

/**
 * The page of the block explorer that shows transaction `txid` on `network`; null when the
 * network is not known (no explorer is guessed) or there is no transaction.
 *
 * FIXED (2026-12-11, FE-R2-5): the payment history linked every transaction to
 * whatsonchain.com, a BSV explorer, though payments are made on Ethereum.
 */
export function transactionExplorerUrl(txid: string, network: string | null | undefined): string | null {
  const name = networkName(network);
  const explorer = name && Object.hasOwn(TRANSACTION_EXPLORERS, name) ? TRANSACTION_EXPLORERS[name] : null;
  if (!explorer || !txid) return null;
  return `${explorer}${encodeURIComponent(txid)}`;
}

/**
 * Transform API payment to frontend Payment type, with its network (PaymentRecord)
 */
function transformApiPayment(p: ApiPayment): PaymentRecord {
  return {
    network: networkName(p.network),
    id: p.id,
    user_id: '',
    subscription_id: null,
    amount: p.amount,
    amount_raw: parseFloat(p.amount) * 100000,
    currency: 'MNEE',
    status: p.status as PaymentStatus,
    payment_type: p.payment_type as PaymentType,
    txid: p.transaction_hash,
    from_address: null,
    to_address: null,
    memo: null,
    description: null,
    created_at: p.created_at,
    updated_at: p.created_at,
    expires_at: null,
    confirmed_at: null,
  };
}

/**
 * Get payment status by ID
 */
export async function getPayment(paymentId: string): Promise<Payment> {
  const apiPayment = await api.get<ApiPayment>(`/api/v1/payments/payments/${paymentId}`);
  return transformApiPayment(apiPayment);
}

/**
 * Get payment history
 */
export async function getPaymentHistory(
  limit: number = 20,
  offset: number = 0
): Promise<PaymentHistoryResponse> {
  const response = await api.get<{
    payments: ApiPayment[];
    total: number;
    limit: number;
    offset: number;
  }>('/api/v1/payments/history', { limit, offset });

  return {
    payments: response.payments.map(transformApiPayment),
    total: response.total,
    limit: response.limit,
    offset: response.offset,
  };
}

/**
 * Confirm a payment by transaction hash (see ConfirmPaymentResult for the answers)
 */
export async function confirmPayment(
  paymentId: string,
  data: { transaction_hash: string; network: string }
): Promise<ConfirmPaymentResult> {
  return api.post<ConfirmPaymentResult>(`/api/v1/payments/${paymentId}/confirm`, data);
}

// =============================================================================
// Validation Helpers
// =============================================================================

/**
 * Validate BSV address format (client-side)
 */
export function isValidBsvAddress(address: string): boolean {
  if (!address) return false;
  if (address.startsWith('0x')) return false;
  if (!address.startsWith('1') && !address.startsWith('3')) return false;
  if (address.length < 25 || address.length > 34) return false;
  
  const base58Regex = /^[123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz]+$/;
  return base58Regex.test(address);
}

/**
 * Format MNEE amount for display
 */
export function formatMneeAmount(amount: string | number): string {
  const num = typeof amount === 'string' ? parseFloat(amount) : amount;
  if (isNaN(num)) return '0.00 MNEE';
  return `${num.toFixed(2)} MNEE`;
}

/**
 * Format USD equivalent
 */
export function formatUsdAmount(amount: string | number): string {
  const num = typeof amount === 'string' ? parseFloat(amount) : amount;
  if (isNaN(num)) return '$0.00 USD';
  return `$${num.toFixed(2)} USD`;
}



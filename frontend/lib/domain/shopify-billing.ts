// frontend/lib/domain/shopify-billing.ts

/**
 * What the billing page inside the Shopify admin says when another store pays for the account's
 * plan, and after a change of the plan. Pure functions.
 *
 * An account has one plan. Shopify bills it as one charge in one of the account's stores, and it
 * covers all of them. GET /shopify/billing/status answers for the store the page is open in; when
 * that store does not pay for the plan, plan_paid_in, paying_store and account_tier say so
 * (BUG-980, BUG-986). An older backend sends none of them, and the page reads as it did.
 */

import { TIER_DISPLAY_NAMES } from '@/types/payment';
import type { ShopifyBillingStatusResponse, SubscriptionTier } from '@/types/payment';

type BillingStatus = ShopifyBillingStatusResponse | undefined;

/** Why no plan can be chosen in a store while another one pays for the account's plan. */
export const PLANS_CHANGE_ELSEWHERE_TEXT =
  'One plan is for all stores of your account. It can only be changed in the store it is billed through.';

/** The account's plan, to begin a sentence with: "Your Professional plan". Nobody is billed for the free one. */
function accountPlan(status: BillingStatus): string {
  const tier = status?.account_tier;
  if (!tier || tier === 'free') return 'Your plan';
  return `Your ${TIER_DISPLAY_NAMES[tier as SubscriptionTier] ?? tier} plan`;
}

/** The store that pays, by its host name when it is known which one. */
function payingStore(status: BillingStatus): string {
  return status?.paying_store || 'another of your Shopify stores';
}

/**
 * The Current Plan card's text while another store of the account pays. "Billed", not "paid": Shopify
 * may have put the charge on hold, and the account has the limits of the free plan until it goes on.
 */
export function paidInAnotherStoreText(status: BillingStatus): string {
  return (
    `${accountPlan(status)} is billed through ${payingStore(status)}, for all stores of your account. ` +
    'To change it, open ActualPrice in the Shopify admin of that store.'
  );
}

/**
 * What to warn the merchant of when this store does not pay for the plan, or null: that they pay
 * twice, or that they would after starting a plan here.
 */
export function paidElsewhereWarning(status: BillingStatus): { title: string; text: string } | null {
  const ownSubscription = status?.has_active_subscription === true;

  if (status?.plan_paid_in === 'another_store' && ownSubscription) {
    const name = status.plan_name ? ` (${status.plan_name})` : '';
    return {
      title: 'You pay for ActualPrice twice',
      text:
        `${accountPlan(status)} is billed through ${payingStore(status)}, for this store too. ` +
        `This store also has a subscription of its own${name}. You can cancel this store's subscription below.`,
    };
  }

  if (status?.plan_paid_in === 'unconnected_store') {
    return {
      title: 'Shopify may still bill another store',
      text:
        `${accountPlan(status)} is paid through a store that is no longer connected here. ` +
        'If ActualPrice is still installed in that store, Shopify goes on billing it' +
        (ownSubscription
          ? ' and you pay twice: this store has a subscription of its own. Uninstall ActualPrice there.'
          : '. Uninstall ActualPrice there before you start a plan in this store, or you will pay twice.'),
    };
  }

  return null;
}

/** What a cancellation in this store ends: the Cancel card's text, and the question to confirm it. */
export function cancelTexts(status: BillingStatus): { description: string; question: string } {
  if (status?.plan_paid_in === 'another_store') {
    const ends =
      "Only this store's subscription ends. " +
      `${accountPlan(status)} does not change: it is billed through ${payingStore(status)}.`;
    return { description: ends, question: `Are you sure you want to cancel? ${ends}` };
  }
  // A plan paid with MNEE does not end with it (BUG-1113), and the status does not tell such a plan.
  const ends = 'If your plan is paid through Shopify, it becomes Free.';
  return {
    description: `Cancel this store's subscription. ${ends}`,
    question: `Are you sure you want to cancel this store's subscription? ${ends}`,
  };
}

/** The answer to a subscribe, change-plan or cancel request, as far as planChangeMessage reads it. */
export interface PlanChangeAnswer {
  success: boolean;
  message: string;
  /** Where the merchant approves a new charge; a cancellation has none. */
  confirmation_url?: string | null;
}

/**
 * What a change that is done came to, in the API's words: for one, that Shopify may go on billing
 * another store (BUG-986). Null while a new charge waits for the merchant's approval.
 */
export function planChangeMessage({ success, message, confirmation_url }: PlanChangeAnswer): string | null {
  return success && !confirmation_url && message ? message : null;
}

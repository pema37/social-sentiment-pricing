// frontend/lib/domain/shopify-billing.ts

/**
 * What the billing page inside the Shopify admin says when its store does not pay for the account's
 * plan, and after a change of the plan; and what the website's pages say of a plan that Shopify
 * bills. Pure functions.
 *
 * An account has one plan, for all its stores. Shopify bills it as one charge in one of them, or it
 * is paid with MNEE on the website. GET /shopify/billing/status answers for the store the page is
 * open in; when that store does not pay for the plan, plan_paid_in, paying_store and account_tier say
 * so (BUG-980, BUG-986, BUG-1114). On the website, GET /payments/subscription tells with
 * billed_through and on_hold_tier that Shopify bills the plan (BUG-1114). An older backend sends
 * none of them, and the pages read as they did.
 */

import { TIER_DISPLAY_NAMES } from '@/types/payment';
import type { ShopifyBillingStatusResponse, Subscription, SubscriptionTier } from '@/types/payment';

type BillingStatus = ShopifyBillingStatusResponse | undefined;
/** What the website's pages know of the account's plan. */
type WebsitePlan = (Pick<Subscription, 'billed_through' | 'on_hold_tier'> & Partial<Pick<Subscription, 'tier'>>) | undefined;

/** Why no plan can be chosen in a store while another one pays for the account's plan. */
export const PLANS_CHANGE_ELSEWHERE_TEXT =
  'One plan is for all stores of your account. It can only be changed in the store it is billed through.';

/** "Professional plan", or "plan" alone for the free one: nobody is billed for that. */
function planNamed(tier: string | null | undefined): string {
  if (!tier || tier === 'free') return 'plan';
  return `${TIER_DISPLAY_NAMES[tier as SubscriptionTier] ?? tier} plan`;
}

/** The account's plan, to begin a sentence with: "Your Professional plan". */
function accountPlan(status: BillingStatus): string {
  return `Your ${planNamed(status?.account_tier)}`;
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
 * twice, or what choosing a plan here would cost them.
 */
export function paidElsewhereWarning(status: BillingStatus): { title: string; text: string } | null {
  const ownSubscription = status?.has_active_subscription === true;
  const outsideShopify = status?.plan_paid_in === 'outside_shopify';

  if (ownSubscription && (outsideShopify || status.plan_paid_in === 'another_store')) {
    const name = status.plan_name ? ` (${status.plan_name})` : '';
    const paid = outsideShopify
      ? 'is not paid through Shopify'
      : `is billed through ${payingStore(status)}, for this store too`;
    return {
      title: 'You pay for ActualPrice twice',
      text:
        `${accountPlan(status)} ${paid}. ` +
        `This store also has a subscription of its own${name}. You can cancel this store's subscription below.`,
    };
  }

  if (outsideShopify) {
    return {
      title: 'You already have a plan',
      text:
        `${accountPlan(status)} is not paid through Shopify, and it covers this store too. ` +
        'Any plan you choose here replaces it, even a smaller one, and the time you have already paid for is lost.',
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
  const paidIn = status?.plan_paid_in;
  if (paidIn === 'another_store' || paidIn === 'outside_shopify') {
    const ends =
      `Only this store's subscription ends. ${accountPlan(status)} does not change: ` +
      (paidIn === 'another_store' ? `it is billed through ${payingStore(status)}.` : 'it is not paid through Shopify.');
    return { description: ends, question: `Are you sure you want to cancel? ${ends}` };
  }
  // A plan that Shopify does not bill stays (BUG-1113). The status may not say where it is paid.
  const ends = 'If your plan is paid through Shopify, it becomes Free.';
  return {
    description: `Cancel this store's subscription. ${ends}`,
    question: `Are you sure you want to cancel this store's subscription? ${ends}`,
  };
}

/**
 * True for a plan that cannot be chosen on the website, because Shopify bills the account's plan: the
 * API refuses it. When the store that paid is no longer connected, the plan can become Free there.
 */
export function lockedByShopify(plan: WebsitePlan, wanted: string): boolean {
  if (plan?.billed_through === 'store') return true;
  return plan?.billed_through === 'unconnected_store' && wanted !== 'free';
}

/** Who bills the plan and where it is changed, for the website's pages; null when Shopify does not bill it. */
export function billedByShopifyTexts(plan: WebsitePlan): { title: string; text: string } | null {
  if (plan?.billed_through === 'store') {
    return {
      title: 'Shopify bills one of your stores for ActualPrice',
      text:
        "The plan covers all your stores. To change it, open ActualPrice in that store's Shopify admin." +
        (plan.tier === 'enterprise'
          ? ''
          : ' Enterprise is not sold there: change to Free there first, then choose it here.'),
    };
  }
  if (plan?.billed_through === 'unconnected_store') {
    return {
      title: 'Shopify may still bill your plan',
      text:
        'Your plan was paid through a Shopify store that is no longer connected here. ' +
        'If ActualPrice is still installed in that store, Shopify goes on billing it: uninstall it there to end ' +
        'the charge. To choose another plan here, downgrade to Free first.',
    };
  }
  return null;
}

/** Why the account has the limits of the Free plan while a payment for its plan is outstanding, or null. */
export function planOnHoldText(plan: WebsitePlan): string | null {
  if (!plan?.on_hold_tier) return null;
  return (
    `Shopify has put your ${planNamed(plan.on_hold_tier)} on hold because a payment is outstanding. ` +
    'Until it goes through, you have the limits of the Free plan.'
  );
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

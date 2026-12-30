// frontend/lib/domain/__tests__/shopify-billing.test.ts
//
// BUG-980, BUG-986: an account has one plan, and Shopify bills it in one of the account's stores.
// What the billing page says in a store that does not pay for the plan, and after a change.

import { describe, expect, it } from 'vitest';
import type { ShopifyBillingStatusResponse } from '@/types/payment';
import {
  cancelTexts,
  paidElsewhereWarning,
  paidInAnotherStoreText,
  planChangeMessage,
  type PlanChangeAnswer,
} from '../shopify-billing';

type StatusFields = Partial<ShopifyBillingStatusResponse>;

/** The status of a store without a subscription, with `fields` in place of its own. */
function statusWith(...fields: StatusFields[]): ShopifyBillingStatusResponse {
  const none: ShopifyBillingStatusResponse = {
    has_active_subscription: false,
    tier: null,
    plan_name: null,
    status: null,
    shopify_subscription_id: null,
    trial_days: null,
    current_period_end: null,
    test: false,
    price: null,
    currency: null,
  };
  return Object.assign(none, ...fields);
}

const ANOTHER_STORE: StatusFields = {
  plan_paid_in: 'another_store',
  paying_store: 'other-store.myshopify.com',
  account_tier: 'professional',
};
const UNCONNECTED_STORE: StatusFields = {
  plan_paid_in: 'unconnected_store',
  paying_store: null,
  account_tier: 'professional',
};
const OWN_SUBSCRIPTION: StatusFields = {
  has_active_subscription: true,
  tier: 'starter',
  plan_name: 'ActualPrice Starter',
};
// What an API sends that knows more places than this page does.
const ELSEWHERE = { plan_paid_in: 'somewhere_else', account_tier: 'professional' } as unknown as StatusFields;

const USUAL_CANCEL_TEXTS = {
  description: "Cancel this store's subscription. If your plan is paid through Shopify, it becomes Free.",
  question:
    "Are you sure you want to cancel this store's subscription? " +
    'If your plan is paid through Shopify, it becomes Free.',
};

describe('paidInAnotherStoreText', () => {
  it('names the plan, the store that pays for it, what it covers and where it is changed', () => {
    expect(paidInAnotherStoreText(statusWith(ANOTHER_STORE))).toBe(
      'Your Professional plan is billed through other-store.myshopify.com, for all stores of your account. ' +
        'To change it, open ActualPrice in the Shopify admin of that store.',
    );
  });

  it.each([null, undefined, ''])('says "another of your Shopify stores" for paying_store %j', (paying_store) => {
    expect(paidInAnotherStoreText(statusWith(ANOTHER_STORE, { paying_store }))).toMatch(
      /^Your Professional plan is billed through another of your Shopify stores, for all stores /,
    );
  });

  it.each([
    ['enterprise', 'Your Enterprise plan is billed '],
    ['growth', 'Your growth plan is billed '],
    ['free', 'Your plan is billed '],
    [null, 'Your plan is billed '],
    [undefined, 'Your plan is billed '],
  ])('for account_tier %j begins with %j', (account_tier, beginning) => {
    const text = paidInAnotherStoreText(statusWith(ANOTHER_STORE, { account_tier }));
    expect(text.slice(0, beginning.length)).toBe(beginning);
  });
});

describe('paidElsewhereWarning', () => {
  it('says that a store with a subscription of its own is paid for twice, and how to end that', () => {
    expect(paidElsewhereWarning(statusWith(ANOTHER_STORE, OWN_SUBSCRIPTION))).toEqual({
      title: 'You pay for ActualPrice twice',
      text:
        'Your Professional plan is billed through other-store.myshopify.com, for this store too. ' +
        'This store also has a subscription of its own (ActualPrice Starter). ' +
        "You can cancel this store's subscription below.",
    });
  });

  it('leaves out the name of a subscription that has none', () => {
    expect(paidElsewhereWarning(statusWith(ANOTHER_STORE, OWN_SUBSCRIPTION, { plan_name: null }))?.text).toContain(
      "This store also has a subscription of its own. You can cancel this store's subscription below.",
    );
  });

  it('warns of a second charge before a plan is started while an unconnected store may be billed', () => {
    expect(paidElsewhereWarning(statusWith(UNCONNECTED_STORE))).toEqual({
      title: 'Shopify may still bill another store',
      text:
        'Your Professional plan is paid through a store that is no longer connected here. ' +
        'If ActualPrice is still installed in that store, Shopify goes on billing it. ' +
        'Uninstall ActualPrice there before you start a plan in this store, or you will pay twice.',
    });
  });

  it('does not speak of starting a plan in a store that has a subscription already', () => {
    expect(paidElsewhereWarning(statusWith(UNCONNECTED_STORE, OWN_SUBSCRIPTION))).toEqual({
      title: 'Shopify may still bill another store',
      text:
        'Your Professional plan is paid through a store that is no longer connected here. ' +
        'If ActualPrice is still installed in that store, Shopify goes on billing it and you pay twice: ' +
        'this store has a subscription of its own. Uninstall ActualPrice there.',
    });
  });

  it.each([
    ['no status', undefined],
    ['a status without the new fields', statusWith(OWN_SUBSCRIPTION)],
    ['the store that pays', statusWith(OWN_SUBSCRIPTION, { plan_paid_in: null })],
    ['a store without a subscription while another one pays', statusWith(ANOTHER_STORE)],
    ['a value of plan_paid_in this page does not know', statusWith(OWN_SUBSCRIPTION, ELSEWHERE)],
  ])('warns of nothing for %s', (_case, status) => {
    expect(paidElsewhereWarning(status)).toBeNull();
  });
});

describe('cancelTexts', () => {
  it("says that only this store's subscription ends while another store pays for the plan", () => {
    const ends =
      "Only this store's subscription ends. " +
      'Your Professional plan does not change: it is billed through other-store.myshopify.com.';

    expect(cancelTexts(statusWith(ANOTHER_STORE, OWN_SUBSCRIPTION))).toEqual({
      description: ends,
      question: `Are you sure you want to cancel? ${ends}`,
    });
  });

  // A plan that Shopify bills becomes free in each of these, also when the store that paid is no longer connected.
  it.each([
    ['no status', undefined],
    ['a status without the new fields', statusWith(OWN_SUBSCRIPTION)],
    ['the store that pays', statusWith(OWN_SUBSCRIPTION, { plan_paid_in: null })],
    ['a plan paid through an unconnected store', statusWith(OWN_SUBSCRIPTION, UNCONNECTED_STORE)],
  ])('speaks of the free plan for %s', (_case, status) => {
    expect(cancelTexts(status)).toEqual(USUAL_CANCEL_TEXTS);
  });
});

describe('planChangeMessage', () => {
  it.each<[string, PlanChangeAnswer, string | null]>([
    ['a change to Free', { success: true, message: 'Your plan is Free now.', confirmation_url: null }, 'Your plan is Free now.'],
    ['a cancellation', { success: true, message: 'Subscription cancelled successfully.' }, 'Subscription cancelled successfully.'],
    ['a charge the merchant has to approve', { success: true, message: 'Approve it.', confirmation_url: 'https://admin.shopify.com/x' }, null],
    ['a change that was refused', { success: false, message: 'Not changed.', confirmation_url: null }, null],
    ['an answer without a text', { success: true, message: '', confirmation_url: null }, null],
  ])('after %s', (_case, answer, message) => {
    expect(planChangeMessage(answer)).toBe(message);
  });
});

// frontend/app/(dashboard)/settings/billing/__tests__/page.paid-elsewhere.test.tsx
//
// An account has one plan, and Shopify bills it in one of the account's stores.
// BUG-980: opened in a second store, the page said "No active subscription" and offered every plan;
// approving one started a second charge. BUG-986: when the store that paid was deleted here, a
// change to Free answered that Shopify may go on billing it, and the page threw the answer away.
// GET /status now says where the plan is paid (plan_paid_in, paying_store, account_tier), and the
// page shows the API's message after a change that is done.
// BUG-1114: it said "No active subscription" of a plan paid with MNEE too, and a plan begun in the
// store was paid for besides it. The status tells such a plan now.
//
// The real billing hooks, API functions and client run; msw answers like the backend.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import type {
  ShopifyBillingStatusResponse,
  ShopifyCancelResponse,
  ShopifyPlanInfo,
  ShopifySubscribeResponse,
} from '@/types/payment';

const mocks = vi.hoisted(() => ({ query: '' }));

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(mocks.query),
}));

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: true, shopDomain: 'demo.myshopify.com', isSessionReady: true }),
}));

vi.mock('@/lib/hooks/use-payments', () => ({
  useSubscription: () => ({ data: undefined, isLoading: false, isRefetching: false }),
  usePlans: () => ({ data: { plans: [] }, isLoading: false }),
  paymentKeys: { subscription: () => ['payments', 'subscription'] },
}));

import BillingSettingsPage from '@/app/(dashboard)/settings/billing/page';
import { PLANS_CHANGE_ELSEWHERE_TEXT } from '@/lib/domain/shopify-billing';

const API = 'http://localhost:8000';
const BILLING = '/api/v1/integrations/shopify/billing';
const SHOP = 'demo.myshopify.com';
const APPROVAL =
  'https://admin.shopify.com/store/demo/charges/123/456/RecurringApplicationCharge/confirm_recurring?signature=abc';

const PLANS: ShopifyPlanInfo[] = [
  { tier: 'free', name: 'Free', price_monthly: 0, trial_days: 0, product_limit: 10, features: ['10 products'] },
  { tier: 'starter', name: 'Starter', price_monthly: 19, trial_days: 14, product_limit: 100, features: ['100 products'] },
  { tier: 'professional', name: 'Professional', price_monthly: 49, trial_days: 14, product_limit: 1000, features: ['1,000 products'] },
];

// GET /status

type StatusFromApi = Partial<ShopifyBillingStatusResponse>;

const NO_SUBSCRIPTION: StatusFromApi = { has_active_subscription: false, tier: null, plan_name: null, test: false };
const OWN_STARTER: StatusFromApi = {
  has_active_subscription: true,
  tier: 'starter',
  plan_name: 'ActualPrice Starter',
  price: '19.00',
  test: false,
};
const PAID_IN_ANOTHER_STORE: StatusFromApi = {
  plan_paid_in: 'another_store',
  paying_store: 'other-store.myshopify.com',
  account_tier: 'professional',
};
const PAID_IN_UNCONNECTED_STORE: StatusFromApi = {
  plan_paid_in: 'unconnected_store',
  paying_store: null,
  account_tier: 'professional',
};

const PAID_OUTSIDE_SHOPIFY: StatusFromApi = {
  plan_paid_in: 'outside_shopify',
  paying_store: null,
  account_tier: 'professional',
};

// The backend's texts (services/integration/shopify_billing.py)
const FREE_NOW = 'Your plan is Free now.';
const CANCELLED = 'Subscription cancelled successfully.';
const CANCELLED_HERE_ONLY =
  'The subscription of this store was cancelled. Your plan is unchanged: ' +
  'it is paid through another of your Shopify stores.';
const CANCELLED_NOT_THE_PLAN =
  'The subscription of this store was cancelled. Your plan is unchanged: it is not paid through Shopify.';
const PAID_BY_ANOTHER_STORE =
  'Your plan is paid through another of your Shopify stores, so it was not changed. ' +
  'To change it, open ActualPrice in the Shopify admin of that store. ' +
  'If you have uninstalled ActualPrice there, delete that store under Integrations first.';
const FREE_BUT_STILL_BILLED =
  'Your plan is Free now. It was paid through a store that is no longer connected here. ' +
  'If ActualPrice is still installed in that store, Shopify goes on billing it. ' +
  'Uninstall ActualPrice there to end the charge.';
const APPROVE = 'Redirect merchant to confirmation URL to approve the charge.';

// The Cancel card, and what it asks before it cancels the subscription that pays for the plan (cancelTexts).
const CANCEL_TEXT = "Cancel this store's subscription. If your plan is paid through Shopify, it becomes Free.";
const CANCEL_QUESTION =
  "Are you sure you want to cancel this store's subscription? " +
  'If your plan is paid through Shopify, it becomes Free.';

type ChangeAnswer = ShopifySubscribeResponse | ShopifyCancelResponse;

/** What POST /subscribe and /change-plan answer for a change that is done, or that waits for an approval. */
function planChanged(tier: string, message: string, confirmation_url: string | null = null): ShopifySubscribeResponse {
  return { success: true, confirmation_url, shopify_subscription_id: null, tier, message };
}

function cancelled(message: string): ShopifyCancelResponse {
  return { success: true, message, status: 'cancelled' };
}

/** What the page asked the API to change: the last part of the path and the body. */
let changes: Array<{ action: string; body: unknown }> = [];
let statusRequests = 0;

/**
 * Answers with `status`; each change gets the next of `answers`, which also holds the status from
 * then on. An answer that is a text refuses the change (400).
 */
function backendAnswers(
  status: StatusFromApi,
  ...answers: Array<{ answer: ChangeAnswer | string; status: StatusFromApi }>
) {
  let current = status;
  server.use(
    http.get(`${API}${BILLING}/plans`, () => HttpResponse.json({ plans: PLANS })),
    http.get(`${API}${BILLING}/status`, () => {
      statusRequests += 1;
      return HttpResponse.json(current);
    }),
    http.post(`${API}${BILLING}/:action`, async ({ params, request }) => {
      const change = { action: String(params.action), body: null as unknown };
      changes.push(change);
      change.body = await request.json();
      const next = answers.shift();
      if (!next) return HttpResponse.json({ detail: 'Not expected' }, { status: 500 });
      current = next.status;
      if (typeof next.answer === 'string') return HttpResponse.json({ detail: next.answer }, { status: 400 });
      return HttpResponse.json(next.answer);
    }),
  );
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={client}>
      <BillingSettingsPage />
    </QueryClientProvider>,
  );
}

/** The button of a plan's card. */
function planButton(plan: string): HTMLButtonElement {
  const card = screen.getByRole('heading', { level: 3, name: plan }).closest('.rounded-lg');
  return within(card as HTMLElement).getByRole('button') as HTMLButtonElement;
}

/** Presses "Cancel Subscription", and then `answer` once the card asks `question`. */
function cancelSubscription(question: string, answer: 'Confirm' | 'Keep Subscription') {
  fireEvent.click(screen.getByRole('button', { name: 'Cancel Subscription' }));
  const asked = screen.getByText(question);
  for (const name of ['Confirm', 'Keep Subscription']) {
    expect(screen.getByRole('button', { name }).getAttribute('aria-describedby')).toBe(asked.id);
  }
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Keep Subscription' }));
  fireEvent.click(screen.getByRole('button', { name: answer }));
}

/** Waits until the page's live region, which is there from the start, says `message`. */
async function pageSays(message: string) {
  await waitFor(() => expect(screen.getByRole('status').textContent).toBe(message));
}

/** The page once the plans are shown: they and the status have been read. */
async function renderPageWithPlans() {
  renderPage();
  await screen.findByRole('heading', { level: 3, name: 'Professional' });
}

let scrolledTo: Element[] = [];

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  mocks.query = '';
  changes = [];
  statusRequests = 0;
  scrolledTo = [];
  Element.prototype.scrollIntoView = function scrollIntoView(this: Element) {
    scrolledTo.push(this);
  };
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(Element.prototype, 'scrollIntoView');
});

describe('Billing page while another store of the account pays for the plan (BUG-980)', () => {
  const ONLY_THIS_STORE =
    "Only this store's subscription ends. " +
    'Your Professional plan does not change: it is billed through other-store.myshopify.com.';

  it.each([
    ['the store that pays', 'other-store.myshopify.com', 'other-store.myshopify.com'],
    ['another store when it is not known which one', null, 'another of your Shopify stores'],
  ])('says which plan the account is on, and names %s', async (_case, paying_store, named) => {
    backendAnswers({ ...NO_SUBSCRIPTION, ...PAID_IN_ANOTHER_STORE, paying_store });

    renderPage();

    expect(
      await screen.findByText(
        `Your Professional plan is billed through ${named}, for all stores of your account. ` +
          'To change it, open ActualPrice in the Shopify admin of that store.',
      ),
    ).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Integrations' }).getAttribute('href')).toBe('/integrations');
    expect(screen.queryByText(/No active subscription/)).toBeNull();
    // This store pays nothing: nothing to warn of, nothing to cancel.
    expect(screen.queryByText('You pay for ActualPrice twice')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Cancel Subscription' })).toBeNull();
  });

  it("offers no plan: the account's is marked, every button is disabled, says why and sends nothing", async () => {
    backendAnswers({ ...NO_SUBSCRIPTION, ...PAID_IN_ANOTHER_STORE });

    await renderPageWithPlans();

    const why = screen.getByText(PLANS_CHANGE_ELSEWHERE_TEXT);
    expect(why.textContent).toBe(
      'One plan is for all stores of your account. It can only be changed in the store it is billed through.',
    );
    expect(PLANS.map(({ name }) => planButton(name).textContent)).toEqual(['Unavailable', 'Unavailable', 'Current Plan']);
    for (const { name } of PLANS) {
      expect(planButton(name).disabled).toBe(true);
      expect(planButton(name).getAttribute('aria-describedby')).toBe(why.id);
      fireEvent.click(planButton(name));
    }
    expect(screen.queryByText('Choose a Plan')).toBeNull();
    expect(screen.queryByText(/free trial/i)).toBeNull();

    // Asked for after the clicks: a change they had sent would have come first.
    fireEvent.click(screen.getByTitle('Refresh billing status'));
    await waitFor(() => expect(statusRequests).toBe(2));
    expect(changes).toEqual([]);
  });

  it('does not welcome a newly installed store with a choice of plans', async () => {
    mocks.query = 'installed=true';
    backendAnswers({ ...NO_SUBSCRIPTION, ...PAID_IN_ANOTHER_STORE });

    await renderPageWithPlans();

    expect(screen.getByText(/^Your Professional plan is billed through/)).toBeTruthy();
    expect(screen.queryByText('Welcome to ActualPrice!')).toBeNull();
  });

  it("warns of a subscription of this store's own, and says that only that one is cancelled", async () => {
    backendAnswers(
      { ...OWN_STARTER, ...PAID_IN_ANOTHER_STORE },
      { answer: cancelled(CANCELLED_HERE_ONLY), status: { ...NO_SUBSCRIPTION, ...PAID_IN_ANOTHER_STORE } },
    );

    await renderPageWithPlans();

    expect(screen.getByText('You pay for ActualPrice twice')).toBeTruthy();
    expect(
      screen.getByText(
        'Your Professional plan is billed through other-store.myshopify.com, for this store too. ' +
          'This store also has a subscription of its own (ActualPrice Starter). ' +
          "You can cancel this store's subscription below.",
      ),
    ).toBeTruthy();
    // The plan is the account's, not this store's subscription.
    expect(screen.queryByText(/You are on the/)).toBeNull();
    expect(screen.queryByText('Active')).toBeNull();
    expect(PLANS.map(({ name }) => planButton(name).textContent)).toEqual(['Unavailable', 'Unavailable', 'Current Plan']);
    expect(screen.getByText(ONLY_THIS_STORE)).toBeTruthy();

    cancelSubscription(`Are you sure you want to cancel? ${ONLY_THIS_STORE}`, 'Confirm');

    await pageSays(CANCELLED_HERE_ONLY);
    expect(changes).toEqual([{ action: 'cancel', body: { prorate: true, shop_domain: SHOP } }]);
    // The status was read again by then: this store pays for nothing any more, and nothing says that it does.
    expect(screen.queryByText('You pay for ActualPrice twice')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Cancel Subscription' })).toBeNull();
  });

  it('cancels nothing when the merchant keeps the subscription, and asks again the next time', async () => {
    backendAnswers({ ...OWN_STARTER, ...PAID_IN_ANOTHER_STORE });
    await renderPageWithPlans();

    const cancelButton = () => screen.getByRole('button', { name: 'Cancel Subscription' });
    expect(document.activeElement).not.toBe(cancelButton());

    const question = `Are you sure you want to cancel? ${ONLY_THIS_STORE}`;
    cancelSubscription(question, 'Keep Subscription');
    expect(screen.queryByText(question)).toBeNull();
    expect(document.activeElement).toBe(cancelButton());
    cancelSubscription(question, 'Keep Subscription');

    fireEvent.click(screen.getByTitle('Refresh billing status'));
    await waitFor(() => expect(statusRequests).toBe(2));
    expect(changes).toEqual([]);
  });

  it('reads the status again after a plan was refused, and offers none any more', async () => {
    // Who pays could not be found out, or the plan was started in the other store since.
    backendAnswers(NO_SUBSCRIPTION, {
      answer: PAID_BY_ANOTHER_STORE,
      status: { ...NO_SUBSCRIPTION, ...PAID_IN_ANOTHER_STORE },
    });
    await renderPageWithPlans();

    fireEvent.click(planButton('Starter'));

    expect(await screen.findByText(/^Your Professional plan is billed through other-store.myshopify.com/)).toBeTruthy();
    expect(changes).toEqual([{ action: 'subscribe', body: { tier: 'starter', shop_domain: SHOP } }]);
    expect(PLANS.map(({ name }) => planButton(name).disabled)).toEqual([true, true, true]);
    // The refusal itself is a toast (app/providers.tsx).
    expect(screen.getByRole('status').textContent).toBe('');
  });
});

describe('Billing page when the store that paid is no longer connected here (BUG-986)', () => {
  it('warns of a second charge before a plan is started, and still offers the plans', async () => {
    const open = vi.fn(() => null);
    vi.stubGlobal('open', open);
    const status = { ...NO_SUBSCRIPTION, ...PAID_IN_UNCONNECTED_STORE };
    backendAnswers(status, { answer: planChanged('professional', APPROVE, APPROVAL), status });

    await renderPageWithPlans();

    expect(screen.getByText('Shopify may still bill another store')).toBeTruthy();
    expect(
      screen.getByText(
        'Your Professional plan is paid through a store that is no longer connected here. ' +
          'If ActualPrice is still installed in that store, Shopify goes on billing it. ' +
          'Uninstall ActualPrice there before you start a plan in this store, or you will pay twice.',
      ),
    ).toBeTruthy();
    expect(screen.getByText('No active subscription in this store')).toBeTruthy();
    expect(PLANS.map(({ name }) => planButton(name).textContent)).toEqual([
      'Downgrade to Free',
      'Start Free Trial',
      'Start Free Trial',
    ]);

    fireEvent.click(planButton('Professional'));

    await waitFor(() => expect(open).toHaveBeenCalledWith(APPROVAL, '_top'));
    expect(changes).toEqual([{ action: 'subscribe', body: { tier: 'professional', shop_domain: SHOP } }]);
    // The charge waits for the merchant's approval: there is nothing to report yet.
    await waitFor(() => expect(planButton('Professional').disabled).toBe(false));
    expect(statusRequests).toBe(2);
    expect(screen.getByRole('status').textContent).toBe('');
  });

  it('warns a merchant who has a subscription in this store as well', async () => {
    backendAnswers({ ...OWN_STARTER, ...PAID_IN_UNCONNECTED_STORE });

    await renderPageWithPlans();

    expect(
      screen.getByText(
        'Your Professional plan is paid through a store that is no longer connected here. ' +
          'If ActualPrice is still installed in that store, Shopify goes on billing it and you pay twice: ' +
          'this store has a subscription of its own. Uninstall ActualPrice there.',
      ),
    ).toBeTruthy();
    expect(screen.getByText(/^This store has a subscription to the/).textContent).toBe(
      'This store has a subscription to the starter plan',
    );
    expect(planButton('Starter').textContent).toBe('Current Plan');
    expect(planButton('Professional').disabled).toBe(false);
    // Here a cancellation does end the plan.
    expect(screen.getByText(CANCEL_TEXT)).toBeTruthy();
  });
});

describe('Billing page when the plan is not paid through Shopify (BUG-1114)', () => {
  it('warns of a second payment before a plan is started, and still offers the plans', async () => {
    mocks.query = 'installed=true';
    backendAnswers({ ...NO_SUBSCRIPTION, ...PAID_OUTSIDE_SHOPIFY });

    await renderPageWithPlans();

    expect(screen.getByText('You already have a plan')).toBeTruthy();
    expect(
      screen.getByText(
        'Your Professional plan is not paid through Shopify, and it covers this store too. ' +
          'Any plan you choose here replaces it, even a smaller one, and the time you have already paid for is lost.',
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/^Billing is managed through your Shopify account/)).toBeNull();
    expect(screen.getByText('No active subscription in this store')).toBeTruthy();
    expect(screen.queryByText('Welcome to ActualPrice!')).toBeNull(); // "Choose a plan below to get started."
    expect(PLANS.map(({ name }) => planButton(name).textContent)).toEqual([
      'Downgrade to Free',
      'Start Free Trial',
      'Start Free Trial',
    ]);
    expect(PLANS.map(({ name }) => planButton(name).disabled)).toEqual([false, false, false]);
  });

  it("warns of a subscription of this store's own, and says that only that one is cancelled", async () => {
    const onlyThisStore =
      "Only this store's subscription ends. " +
      'Your Professional plan does not change: it is not paid through Shopify.';
    backendAnswers(
      { ...OWN_STARTER, ...PAID_OUTSIDE_SHOPIFY },
      { answer: cancelled(CANCELLED_NOT_THE_PLAN), status: { ...NO_SUBSCRIPTION, ...PAID_OUTSIDE_SHOPIFY } },
    );

    await renderPageWithPlans();

    expect(screen.getByText('You pay for ActualPrice twice')).toBeTruthy();
    expect(screen.getByText(/^This store has a subscription to the/).textContent).toBe(
      'This store has a subscription to the starter plan',
    );
    expect(screen.getByText(onlyThisStore)).toBeTruthy();
    expect(screen.getByText(/^Billing is managed through your Shopify account/)).toBeTruthy();

    cancelSubscription(`Are you sure you want to cancel? ${onlyThisStore}`, 'Confirm');

    await pageSays(CANCELLED_NOT_THE_PLAN);
    expect(changes).toEqual([{ action: 'cancel', body: { prorate: true, shop_domain: SHOP } }]);
    // The status was read again by then.
    expect(screen.queryByText('You pay for ActualPrice twice')).toBeNull();
    expect(screen.getByText('You already have a plan')).toBeTruthy();
  });
});

describe('Billing page after a change that is done', () => {
  it.each([
    ['to Free from a paid plan', OWN_STARTER, 'change-plan', { new_tier: 'free', shop_domain: SHOP }, FREE_NOW],
    [
      'to Free while a store that is no longer connected may be billed (BUG-986)',
      { ...NO_SUBSCRIPTION, ...PAID_IN_UNCONNECTED_STORE },
      'subscribe',
      { tier: 'free', shop_domain: SHOP },
      FREE_BUT_STILL_BILLED,
    ],
  ])("shows the API's message, where the merchant sees it, after a change %s", async (_case, status, action, body, message) => {
    backendAnswers(status, { answer: planChanged('free', message), status: NO_SUBSCRIPTION });
    await renderPageWithPlans();
    // A screen reader announces what is written into a live region that is on the page already.
    const banner = screen.getByRole('status');
    expect(banner.textContent).toBe('');
    expect(scrolledTo).toEqual([]);

    fireEvent.click(planButton('Free'));

    await pageSays(message);
    expect(screen.getByRole('status')).toBe(banner);
    await waitFor(() => expect(scrolledTo).toEqual([banner]));
    expect(changes).toEqual([{ action, body }]);
    // The status was read again by then, and the warning is gone.
    expect(screen.getByText('No active subscription')).toBeTruthy();
    expect(screen.queryByText('Shopify may still bill another store')).toBeNull();
  });

  it('takes the message away once the next change starts', async () => {
    const open = vi.fn(() => null);
    vi.stubGlobal('open', open);
    backendAnswers(
      NO_SUBSCRIPTION,
      { answer: planChanged('free', FREE_NOW), status: NO_SUBSCRIPTION },
      { answer: planChanged('starter', APPROVE, APPROVAL), status: NO_SUBSCRIPTION },
    );
    await renderPageWithPlans();
    fireEvent.click(planButton('Free'));
    await pageSays(FREE_NOW);

    fireEvent.click(planButton('Starter'));

    expect(screen.getByRole('status').textContent).toBe('');
    await waitFor(() => expect(open).toHaveBeenCalledWith(APPROVAL, '_top'));
  });
});

describe('Billing page for a status that names no other store', () => {
  // An older backend sends none of the three fields; for the store that pays they are null.
  describe.each<[string, StatusFromApi]>([
    ['without the three fields', {}],
    ['with the three fields null', { plan_paid_in: null, paying_store: null, account_tier: null }],
  ])('%s', (_case, fields) => {
    it('reads as before for a store that pays for a plan', async () => {
      backendAnswers({ ...OWN_STARTER, ...fields }, { answer: cancelled(CANCELLED), status: { ...NO_SUBSCRIPTION, ...fields } });

      await renderPageWithPlans();

      expect(screen.getByText(/^You are on the/).textContent).toBe('You are on the starter plan');
      expect(screen.getByText('Active')).toBeTruthy();
      expect(screen.getByText('Upgrade or downgrade your plan. Changes take effect immediately.')).toBeTruthy();
      expect(PLANS.map(({ name }) => planButton(name).textContent)).toEqual([
        'Downgrade to Free',
        'Current Plan',
        'Switch Plan',
      ]);
      expect(PLANS.map(({ name }) => planButton(name).disabled)).toEqual([false, true, false]);
      expect(screen.queryByText(/pay for ActualPrice twice|may still bill another store/)).toBeNull();
      expect(screen.getByText(CANCEL_TEXT)).toBeTruthy();

      cancelSubscription(CANCEL_QUESTION, 'Confirm');

      await pageSays(CANCELLED);
      expect(changes).toEqual([{ action: 'cancel', body: { prorate: true, shop_domain: SHOP } }]);
    });

    it('offers the plans as before to a store without one', async () => {
      mocks.query = 'installed=true';
      backendAnswers({ ...NO_SUBSCRIPTION, ...fields });

      await renderPageWithPlans();

      expect(screen.getByText('No active subscription')).toBeTruthy();
      expect(screen.getByText('Welcome to ActualPrice!')).toBeTruthy();
      expect(screen.getByText('Choose a Plan')).toBeTruthy();
      expect(screen.getByText('All plans include a 14-day free trial. Cancel anytime.')).toBeTruthy();
      expect(screen.getAllByText('14-day free trial')).toHaveLength(2);
      expect(PLANS.map(({ name }) => planButton(name).textContent)).toEqual([
        'Start for Free',
        'Start Free Trial',
        'Start Free Trial',
      ]);
      expect(PLANS.map(({ name }) => planButton(name).disabled)).toEqual([false, false, false]);
      expect(screen.queryByRole('button', { name: 'Cancel Subscription' })).toBeNull();
    });
  });
});

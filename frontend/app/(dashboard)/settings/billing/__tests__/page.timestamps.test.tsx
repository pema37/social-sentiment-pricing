// frontend/app/(dashboard)/settings/billing/__tests__/page.timestamps.test.tsx
//
// BUG-492: both billing views printed the renewal date with
// new Date(current_period_end).toLocaleDateString('en-US', ...), unguarded: "Renews Invalid
// Date" for a value that does not parse. They now read "Renews on an unknown date". A missing
// renewal date still shows what it showed before (no line in the Shopify view, "No renewal
// date" in the standalone one), and a valid one reads exactly as before.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ShopifyBillingStatusResponse, Subscription } from '@/types/payment';

const mocks = vi.hoisted(() => ({
  embedded: { isEmbedded: false, shopDomain: null as string | null, isSessionReady: true },
  shopifyStatus: { data: undefined as unknown },
  subscription: { data: undefined as unknown },
}));

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => mocks.embedded,
}));

vi.mock('@/lib/hooks/use-shopify-billing', () => {
  const mutation = () => ({ mutate: vi.fn(), isPending: false });
  return {
    useShopifyPlans: () => ({ data: { plans: [] }, isLoading: false }),
    useShopifyBillingStatus: () => ({ data: mocks.shopifyStatus.data, isLoading: false, refetch: vi.fn() }),
    // R9-F: the page's status alert reads the (absent) error through this helper.
    billingStatusProblem: () => null,
    // R9-F review follow-up: the plans card asks it whether the status is unknown (it is read here).
    billingStatusUnknown: () => false,
    useShopifySubscribe: mutation,
    useShopifyChangePlan: mutation,
    useShopifyCancelSubscription: mutation,
  };
});

vi.mock('@/lib/api/shopify-billing', () => ({
  verifyShopifyCharge: vi.fn(),
}));

vi.mock('@/lib/hooks/use-payments', () => ({
  useSubscription: () => ({ data: mocks.subscription.data, isLoading: false, isRefetching: false }),
  usePlans: () => ({ data: { plans: [] }, isLoading: false }),
  paymentKeys: { subscription: () => ['payments', 'subscription'] },
}));

import BillingSettingsPage from '@/app/(dashboard)/settings/billing/page';

// The API may send anything in place of a timestamp, so the fixtures type it loosely.
type ShopifyStatusFromApi = Omit<ShopifyBillingStatusResponse, 'current_period_end'> & {
  current_period_end?: unknown;
};
type SubscriptionFromApi = Omit<Subscription, 'current_period_end'> & { current_period_end?: unknown };

// Noon on Dec 10 in the runner's time zone, as the API sends it (UTC ISO 8601): its local day is
// Dec 10 in every zone (UTC-12 to UTC+14), so "Renews Dec 10, 2026" holds wherever the tests run.
const VALID = new Date(2026, 11, 10, 12).toISOString();
const SHORT_DATE = { year: 'numeric', month: 'short', day: 'numeric' } as const;

function shopifyStatus(periodEnd: unknown): ShopifyBillingStatusResponse {
  const fromApi: ShopifyStatusFromApi = {
    has_active_subscription: true,
    tier: 'starter',
    plan_name: 'Starter',
    status: 'ACTIVE',
    shopify_subscription_id: 'gid://shopify/AppSubscription/1',
    trial_days: 0,
    current_period_end: periodEnd,
    test: false,
    price: '29.00',
    currency: 'USD',
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as ShopifyBillingStatusResponse;
}

function subscription(periodEnd: unknown): Subscription {
  const fromApi: SubscriptionFromApi = {
    tier: 'starter',
    name: 'Starter',
    status: 'active',
    monthly_price: '29.00',
    current_period_start: '2026-11-10T12:00:00Z',
    current_period_end: periodEnd,
    limits: { products: 100, competitors: 10, api_calls: 1000 },
    features: [],
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as Subscription;
}

function renderPage() {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <BillingSettingsPage />
    </QueryClientProvider>
  );
}

/** The renewal line, or null when the view shows none. */
function renewsLine(): string | null {
  return screen.queryByText(/^Renews/)?.textContent ?? null;
}

describe('Billing settings renewal date', () => {
  beforeEach(() => {
    mocks.embedded.isEmbedded = false;
    mocks.embedded.shopDomain = null;
    mocks.shopifyStatus.data = undefined;
    mocks.subscription.data = undefined;
  });

  describe('in the Shopify embedded app', () => {
    beforeEach(() => {
      mocks.embedded.isEmbedded = true;
      mocks.embedded.shopDomain = 'demo.myshopify.com';
    });

    it('prints a valid date exactly as before', () => {
      mocks.shopifyStatus.data = shopifyStatus(VALID);
      renderPage();
      expect(renewsLine()).toBe(`Renews ${new Date(VALID).toLocaleDateString('en-US', SHORT_DATE)}`);
      expect(renewsLine()).toBe('Renews Dec 10, 2026');
    });

    it.each([
      ['"garbage" (it read "Renews Invalid Date")', 'garbage'],
      ['a blank string (it read "Renews Invalid Date")', '  '],
    ])('reads "Renews on an unknown date" for %s', (_case, value) => {
      mocks.shopifyStatus.data = shopifyStatus(value);
      renderPage();
      expect(renewsLine()).toBe('Renews on an unknown date');
    });

    it.each([
      ['null', null],
      ['an empty string', ''],
    ])('shows no renewal line for %s, as before', (_case, value) => {
      mocks.shopifyStatus.data = shopifyStatus(value);
      renderPage();
      expect(screen.getByText('Starter')).toBeTruthy();
      expect(renewsLine()).toBeNull();
    });
  });

  describe('in the standalone app', () => {
    it('prints a valid date exactly as before', () => {
      mocks.subscription.data = subscription(VALID);
      renderPage();
      expect(renewsLine()).toBe(`Renews ${new Date(VALID).toLocaleDateString('en-US', SHORT_DATE)}`);
      expect(renewsLine()).toBe('Renews Dec 10, 2026');
    });

    it.each([
      ['"garbage" (it read "Renews Invalid Date")', 'garbage'],
      ['a blank string (it read "Renews Invalid Date")', '  '],
    ])('reads "Renews on an unknown date" for %s', (_case, value) => {
      mocks.subscription.data = subscription(value);
      renderPage();
      expect(renewsLine()).toBe('Renews on an unknown date');
    });

    it.each([
      ['null', null],
      ['an empty string', ''],
    ])('says "No renewal date" for %s, as before', (_case, value) => {
      mocks.subscription.data = subscription(value);
      renderPage();
      expect(renewsLine()).toBeNull();
      expect(screen.getByText('No renewal date')).toBeTruthy();
    });
  });
});

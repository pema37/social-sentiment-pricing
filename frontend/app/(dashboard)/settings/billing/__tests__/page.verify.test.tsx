// frontend/app/(dashboard)/settings/billing/__tests__/page.verify.test.tsx
//
// BUG-507: POST /shopify/billing/verify answered status "declined" for a charge it could not
// verify (a stored token that cannot be used, Shopify not reachable), and the page showed
// "Subscription Not Approved" to a merchant who had just approved it. The API now answers
// status "error" with a fixed text for those (reconnect the store, or try again), and the page
// shows that text in its error banner, as it does when the request itself fails. A charge
// Shopify reported not active is still "declined", and an active one still "approved".

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ShopifyBillingCallbackResponse } from '@/types/payment';

const mocks = vi.hoisted(() => ({
  verify: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams('charge_id=5678&shop=demo.myshopify.com'),
}));

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: true, shopDomain: 'demo.myshopify.com', isSessionReady: true }),
}));

vi.mock('@/lib/hooks/use-shopify-billing', () => {
  const mutation = () => ({ mutate: vi.fn(), isPending: false });
  return {
    useShopifyPlans: () => ({ data: { plans: [] }, isLoading: false }),
    useShopifyBillingStatus: () => ({ data: undefined, isLoading: false, refetch: vi.fn() }),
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
  verifyShopifyCharge: mocks.verify,
}));

vi.mock('@/lib/hooks/use-payments', () => ({
  useSubscription: () => ({ data: undefined, isLoading: false, isRefetching: false }),
  usePlans: () => ({ data: { plans: [] }, isLoading: false }),
  paymentKeys: { subscription: () => ['payments', 'subscription'] },
}));

import BillingSettingsPage from '@/app/(dashboard)/settings/billing/page';

const RECONNECT =
  "ActualPrice can no longer use your Shopify store's connection, so your subscription could not be " +
  'checked or changed. Reconnect your store in Settings → Integrations, then try again.';
const TRY_AGAIN = 'Could not verify your subscription with Shopify right now. Please try again.';

function answer(fields: Partial<ShopifyBillingCallbackResponse>): ShopifyBillingCallbackResponse {
  return { success: false, status: 'declined', tier: null, message: '', ...fields };
}

function renderPage() {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <BillingSettingsPage />
    </QueryClientProvider>
  );
}

describe('Billing page after Shopify sends the merchant back with a charge', () => {
  beforeEach(() => {
    mocks.verify.mockReset();
  });

  it.each([
    ['the store must be reconnected', RECONNECT],
    ['Shopify could not be asked', TRY_AGAIN],
  ])('shows the error banner with the answer when %s', async (_case, message) => {
    mocks.verify.mockResolvedValue(answer({ status: 'error', message }));

    renderPage();

    expect(await screen.findByText('Verification Error')).toBeTruthy();
    expect(screen.getByText(message)).toBeTruthy();
    expect(screen.queryByText('Subscription Not Approved')).toBeNull();
    expect(mocks.verify).toHaveBeenCalledWith({ charge_id: '5678', shop_domain: 'demo.myshopify.com' });
  });

  it.each(['declined', 'expired'])('still shows "Subscription Not Approved" for status %s', async (status) => {
    const message = 'Subscription was not approved or is not yet active.';
    mocks.verify.mockResolvedValue(answer({ status, tier: 'starter', message }));

    renderPage();

    expect(await screen.findByText('Subscription Not Approved')).toBeTruthy();
    expect(screen.getByText(message)).toBeTruthy();
    expect(screen.queryByText('Verification Error')).toBeNull();
  });

  it('still shows the activated banner for an active charge', async () => {
    mocks.verify.mockResolvedValue(
      answer({ success: true, status: 'active', tier: 'starter', message: 'Subscription activated: starter plan' })
    );

    renderPage();

    expect(await screen.findByText('Subscription Activated!')).toBeTruthy();
    expect(screen.queryByText('Subscription Not Approved')).toBeNull();
    expect(screen.queryByText('Verification Error')).toBeNull();
  });

  it('still shows its own text in the error banner when the request fails', async () => {
    mocks.verify.mockRejectedValue(new Error('Network Error'));

    renderPage();

    expect(await screen.findByText('Verification Error')).toBeTruthy();
    expect(screen.getByText('Failed to verify subscription. Please refresh the page.')).toBeTruthy();
  });
});

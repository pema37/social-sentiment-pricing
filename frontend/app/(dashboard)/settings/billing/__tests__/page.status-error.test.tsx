// frontend/app/(dashboard)/settings/billing/__tests__/page.status-error.test.tsx
//
// R9-F (BUG-507 follow-up): GET /integrations/shopify/billing/status answers 400 with a fixed text
// asking to reconnect the store when its stored token cannot be used. The billing page ignored the
// status query's error: it said "No active subscription" and offered the plans as to a store
// without one, and the query asked the 400 twice more. The page now shows the API's text as an
// alert with a link to the Integrations page, where the store is reconnected; any other failure
// gets "Try again".
//
// The real billing hooks, API functions and client run; msw answers like the backend.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(''),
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

const API = 'http://localhost:8000';
const BILLING = '/api/v1/integrations/shopify/billing';
const RECONNECT =
  "ActualPrice can no longer use your Shopify store's connection, so your subscription could not be " +
  'checked or changed. Reconnect your store in Settings → Integrations, then try again.';

let statusRequests = 0;

const PLANS = [
  { tier: 'free', name: 'Free', price_monthly: 0, trial_days: 0, product_limit: 10, features: ['10 products'] },
  { tier: 'starter', name: 'Starter', price_monthly: 19, trial_days: 14, product_limit: 100, features: ['100 products'] },
  { tier: 'professional', name: 'Professional', price_monthly: 49, trial_days: 14, product_limit: 1000, features: ['1,000 products'] },
];

let subscribeRequests = 0;

function backendAnswers(answerStatus: () => Response) {
  server.use(
    http.get(`${API}${BILLING}/plans`, () => HttpResponse.json({ plans: PLANS })),
    http.post(`${API}${BILLING}/*`, () => {
      subscribeRequests += 1;
      return HttpResponse.json({ detail: 'Not expected' }, { status: 500 });
    }),
    http.get(`${API}${BILLING}/status`, () => {
      statusRequests += 1;
      return answerStatus();
    }),
  );
}

function renderPage() {
  // Retries like the app's default rule (2), without waiting: the status hook must override it for a 4xx.
  const client = new QueryClient({ defaultOptions: { queries: { retry: 2, retryDelay: 0, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={client}>
      <BillingSettingsPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  statusRequests = 0;
  subscribeRequests = 0;
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('Billing page when the subscription status cannot be read', () => {
  it("shows the API's reconnect text as an alert, with a link to the Integrations page, and asks once", async () => {
    backendAnswers(() => HttpResponse.json({ detail: RECONNECT }, { status: 400 }));

    renderPage();

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain(RECONNECT);
    expect(alert.textContent).toContain("Couldn't check your subscription");
    const link = screen.getByRole('link', { name: 'Go to Integrations to reconnect your store' });
    expect(link.getAttribute('href')).toBe('/integrations');
    expect(link.getAttribute('aria-describedby')).toBe(alert.id);
    // Not told it has no subscription: the status is unknown.
    expect(screen.queryByText('No active subscription')).toBeNull();
    expect(screen.getByText('Subscription status unavailable')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(statusRequests).toBe(1);
  });

  it('offers "Try again", not a reconnect, after a server error, and asks again on click', async () => {
    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));

    renderPage();

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Server error. Please try again later.');
    expect(screen.queryByRole('link', { name: /reconnect/i })).toBeNull();
    expect(statusRequests).toBe(3);

    backendAnswers(() => HttpResponse.json({ has_active_subscription: false, tier: null }));
    fireEvent.click(screen.getByRole('button', { name: 'Try again', description: /Server error\. Please try again later\./ }));

    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    expect(statusRequests).toBe(4);
    expect(screen.getByText('No active subscription')).toBeTruthy();
  });

  it('shows no alert when the status is read', async () => {
    backendAnswers(() =>
      HttpResponse.json({ has_active_subscription: true, tier: 'starter', plan_name: 'Starter', price: '19.00', test: false }),
    );

    renderPage();

    expect(await screen.findByText(/You are on the/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText('Subscription status unavailable')).toBeNull();
    expect(statusRequests).toBe(1);
  });
});

// R9-F review follow-up: with the status unknown, the plans card read as for a new subscriber
// ("Choose a Plan", "All plans include a 14-day free trial", "Start Free Trial", "Start for Free")
// and a click asked to create a subscription, even for a store that already pays for a plan.
const PLANS_NEED_STATUS = 'Plans can be changed once your subscription status can be read.';

describe('Billing page plans while the subscription status cannot be read', () => {
  it.each([
    ['a 400 (reconnect)', () => HttpResponse.json({ detail: RECONNECT }, { status: 400 })],
    ['a 500', () => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 })],
  ])('offers no trial or new subscription after %s: every plan button is disabled and says why', async (_name, answer) => {
    backendAnswers(answer);

    renderPage();

    await screen.findByRole('alert');
    expect(await screen.findByText('Professional')).toBeTruthy();
    expect(screen.queryByText('Choose a Plan')).toBeNull();
    expect(screen.queryByText('All plans include a 14-day free trial. Cancel anytime.')).toBeNull();
    expect(screen.queryByRole('button', { name: /Start Free Trial|Start for Free|Switch Plan|Downgrade to Free/ })).toBeNull();
    const why = screen.getByText(PLANS_NEED_STATUS);
    const planButtons = screen.getAllByRole('button', { name: 'Unavailable' });
    expect(planButtons).toHaveLength(PLANS.length);
    for (const button of planButtons) {
      expect((button as HTMLButtonElement).disabled).toBe(true);
      expect(button.getAttribute('aria-describedby')).toBe(why.id);
      fireEvent.click(button);
    }
    expect(subscribeRequests).toBe(0);
  });

  it('offers the plans as before once the status is read', async () => {
    backendAnswers(() => HttpResponse.json({ has_active_subscription: false, tier: null }));

    renderPage();

    expect(await screen.findByText('No active subscription')).toBeTruthy();
    expect(await screen.findByText('Choose a Plan')).toBeTruthy();
    expect(screen.queryByText(PLANS_NEED_STATUS)).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Start Free Trial' })).toHaveLength(2);
    expect((screen.getByRole('button', { name: 'Start for Free' }) as HTMLButtonElement).disabled).toBe(false);
  });
});

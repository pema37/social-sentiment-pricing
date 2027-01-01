// frontend/app/(dashboard)/settings/billing/__tests__/page.website.test.tsx
//
// The billing page outside the Shopify admin. BUG-1114: of a plan that Shopify bills it said "Payment
// via MNEE stablecoin", and its buttons led to the payments page, where the choice is refused. A plan
// that Shopify has put on hold read as Free and "Active". GET /payments/subscription tells both now.
//
// The real payment hooks, API functions and client run; msw answers like the backend.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import type { Subscription } from '@/types/payment';

vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams() }));

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: false, shopDomain: null, isSessionReady: true }),
}));

import BillingSettingsPage from '@/app/(dashboard)/settings/billing/page';

const API = 'http://localhost:8000';
const PLANS = [
  { tier: 'free', name: 'Free', price_monthly: 0, price_yearly: 0, product_limit: 5, features: ['5 products'] },
  { tier: 'starter', name: 'Starter', price_monthly: 29, price_yearly: 290, product_limit: 50, features: ['50 products'] },
  { tier: 'professional', name: 'Professional', price_monthly: 99, price_yearly: 990, product_limit: 500, features: ['500 products'] },
];

type WhoBills = Pick<Subscription, 'billed_through' | 'on_hold_tier'>;

/** The page once the plans are shown, for a merchant on `tier`. */
async function renderPage(tier: string, billing: WhoBills) {
  await renderPageFor(
    () => HttpResponse.json({ tier, status: 'active', product_limit: 5, products_used: 0, ...billing }),
    /^You are currently on the/,
  );
}

/** The page once it shows `text`, when GET /payments/subscription answers `subscription`. */
async function renderPageFor(subscription: () => Response, text: RegExp | string) {
  server.use(
    http.get(`${API}/api/v1/payments/plans`, () => HttpResponse.json(PLANS)),
    http.get(`${API}/api/v1/payments/subscription`, subscription),
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })}>
      <BillingSettingsPage />
    </QueryClientProvider>,
  );
  expect(screen.queryByText('Payment via MNEE stablecoin')).toBeNull(); // not known yet
  await screen.findByText(text, undefined, { timeout: 10_000 });
}

/** What a plan's button reads, and where it leads (null: nowhere, it is disabled). */
function planButton(plan: string): [string | null, string | null] {
  const card = screen.getByRole('heading', { level: 3, name: plan }).closest('.rounded-lg') as HTMLElement;
  const button = within(card).getByRole<HTMLButtonElement>('button');
  const leadsTo = button.closest('a')?.getAttribute('href') ?? null;
  expect(button.disabled).toBe(leadsTo === null);
  return [button.textContent, leadsTo];
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('Billing page on the website', () => {
  it('says that Shopify bills the plan and where it is changed, and offers no other', async () => {
    await renderPage('professional', { billed_through: 'store', on_hold_tier: null });

    expect(screen.getByText('Shopify bills one of your stores for ActualPrice')).toBeTruthy();
    expect(screen.getByRole('link', { name: /^Shopify billing settings/ })).toBeTruthy();
    for (const locked of screen.getAllByRole('button', { name: 'Unavailable' })) {
      const note = document.getElementById(locked.getAttribute('aria-describedby') ?? '');
      expect(note?.textContent).toMatch(/To change it, open ActualPrice in that store's Shopify admin/);
    }
    expect(PLANS.map(({ name }) => planButton(name))).toEqual([
      ['Unavailable', null],
      ['Unavailable', null],
      ['Current Plan', null],
    ]);
    expect(document.body.textContent).not.toMatch(/MNEE/);
    expect(screen.getByText('Active')).toBeTruthy();
  });

  it('says why a plan on hold reads as Free', async () => {
    await renderPage('free', { billed_through: 'store', on_hold_tier: 'professional' });

    expect(screen.getByText('Subscription On Hold')).toBeTruthy();
    expect(screen.getByText(/^Shopify has put your Professional plan on hold/)).toBeTruthy();
    expect(screen.queryByText('Active')).toBeNull();
    expect(planButton('Professional')).toEqual(['Unavailable', null]);
  });

  it('leads to the change to Free alone once the store that paid is no longer connected', async () => {
    await renderPage('professional', { billed_through: 'unconnected_store', on_hold_tier: null });

    expect(screen.getByText('Shopify may still bill your plan')).toBeTruthy();
    expect(PLANS.map(({ name }) => planButton(name))).toEqual([
      ['Switch', '/payments'],
      ['Unavailable', null],
      ['Current Plan', null],
    ]);
    expect(screen.queryByText(/^Billing is managed through your Shopify account/)).toBeNull();
    expect(screen.queryByText('Payment via MNEE stablecoin')).toBeNull();
  });

  // BUG-1156: a merchant who pays read "You are currently on the free plan", "forever" and "Upgrade".
  it('does not take a plan that could not be loaded for Free, and offers no other', async () => {
    await renderPageFor(
      () => HttpResponse.json({ detail: 'No' }, { status: 500 }),
      'Your current plan could not be loaded.',
    );

    const why = screen.getByText('Your current plan could not be loaded, so no plan can be chosen now.');
    expect(PLANS.map(({ name }) => planButton(name))).toEqual([
      ['Unavailable', null],
      ['Unavailable', null],
      ['Unavailable', null],
    ]);
    for (const locked of screen.getAllByRole('button', { name: 'Unavailable' })) {
      expect(locked.getAttribute('aria-describedby')).toBe(why.id);
    }
    expect(document.body.textContent).not.toMatch(/You are currently on|No renewal date|MNEE/);
  });

  it.each<[string, WhoBills]>([
    ['a plan that Shopify does not bill', { billed_through: null, on_hold_tier: null }],
    ['an older backend', {}],
  ])('reads as before for %s', async (_case, billing) => {
    await renderPage('starter', billing);

    expect(screen.getByText('Payment via MNEE stablecoin')).toBeTruthy();
    expect(PLANS.map(({ name }) => planButton(name))).toEqual([
      ['Switch', '/payments'],
      ['Current Plan', null],
      ['Upgrade', '/payments'],
    ]);
    expect(document.body.textContent).not.toMatch(/Shopify/);
    expect(screen.getByText('Active')).toBeTruthy();
  });
});

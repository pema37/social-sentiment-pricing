// frontend/lib/hooks/__tests__/use-shopify-billing.redirect.test.tsx
//
// Choosing a plan sends the merchant to the page of the Shopify admin that approves the charge
// (redirectToShopifyBilling). That function opens nothing for any other address and returns false;
// the subscribe and change-plan hooks ignored it, so the billing page showed nothing at all and
// the plan stayed as it was. They show an error now (2026-12-23).
//
// The real hooks, API functions and address check; msw answers like the backend.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { useShopifyChangePlan, useShopifySubscribe } from '@/lib/hooks/use-shopify-billing';
import { useToastStore } from '@/lib/stores/toast-store';

const API = 'http://localhost:8000';
const BILLING = `${API}/api/v1/integrations/shopify/billing`;
const APPROVAL = 'https://admin.shopify.com/store/demo/charges/123/456/RecurringApplicationCharge/confirm_recurring?signature=abc';

let open: ReturnType<typeof vi.fn>;

/** Both plan endpoints answer 200 with this approval address (null: the free plan). */
function plansAnswer(confirmationUrl: string | null) {
  const answer = () =>
    HttpResponse.json({
      success: true,
      confirmation_url: confirmationUrl,
      shopify_subscription_id: null,
      tier: confirmationUrl ? 'starter' : 'free',
      message: 'ok',
    });
  server.use(http.post(`${BILLING}/subscribe`, answer), http.post(`${BILLING}/change-plan`, answer));
}

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

async function subscribe() {
  const { result } = renderHook(() => useShopifySubscribe(), { wrapper });
  act(() => result.current.mutate({ tier: 'starter', shop_domain: 'demo.myshopify.com' }));
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
}

async function changePlan() {
  const { result } = renderHook(() => useShopifyChangePlan(), { wrapper });
  act(() => result.current.mutate({ new_tier: 'starter', shop_domain: 'demo.myshopify.com' }));
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  open = vi.fn(() => null);
  vi.spyOn(window, 'open').mockImplementation(open as unknown as typeof window.open);
  useToastStore.getState().clearToasts();
});

afterEach(() => {
  useToastStore.getState().clearToasts();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

describe.each([
  ['a new subscription', subscribe],
  ['a plan change', changePlan],
])('%s', (_name, choose) => {
  it("opens Shopify's approval page at the top, and shows no error", async () => {
    plansAnswer(APPROVAL);

    await choose();

    expect(open).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith(APPROVAL, '_top');
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('says so when the address is not a page of the Shopify admin, and opens nothing', async () => {
    plansAnswer('https://billing.example.com/approve');

    await choose();

    expect(open).not.toHaveBeenCalled();
    const [toast, ...others] = useToastStore.getState().toasts;
    expect(toast).toMatchObject({ type: 'error', title: 'Could not open Shopify billing' });
    expect(toast.message).toContain('Your plan has not changed');
    expect(JSON.stringify(toast)).not.toContain('billing.example.com');
    expect(others).toEqual([]);
  });

  it('says nothing for an answer without an approval page (the free plan)', async () => {
    plansAnswer(null);

    await choose();

    expect(open).not.toHaveBeenCalled();
    expect(useToastStore.getState().toasts).toEqual([]);
  });
});

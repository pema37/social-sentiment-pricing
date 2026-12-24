// frontend/lib/hooks/__tests__/mutation-own-error-meta.test.tsx
//
// R8-F1 (2026-12-16): app/providers.tsx toasts a failed mutation only when its meta asks for it
// ({ toastErrors: true }) and its hook has no onError of its own. Before, it toasted every failed
// mutation, and mounting sonner's <Toaster /> (BUG-498) showed each failure twice wherever the
// screen shows it already: inline, or in the caller's own toast.
// - The hooks of the first block have no onError, and every screen that uses them shows the error
//   itself: they carry no flag and stay out of the app-wide toast.
// - The hooks of the second block have no onError, and no screen that uses them shows a failure
//   (IntegrationCard / integrations/[id] disconnect and sync, SyncStatus, LinkedProducts delete,
//   settings/billing subscribe / change plan / cancel, the trust page's quick spam check): they
//   carry the flag, so the merchant learns that the action failed.

import { describe, it, expect, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider, MutationCache } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { shouldToastMutationError, type FailedMutation } from '@/app/providers';

const failure = new Error('refused');
// useSyncProductToStores rethrows only a 401 (a store's other refusals become failed results).
const sessionGone = Object.assign(new Error('Your session has expired'), { status: 401, details: {} });

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() }, Toaster: () => null }));
vi.mock('wagmi', () => ({ WagmiProvider: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock('@rainbow-me/rainbowkit', () => ({
  RainbowKitProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  darkTheme: () => ({}),
}));
vi.mock('@rainbow-me/rainbowkit/styles.css', () => ({}));
vi.mock('@tanstack/react-query-devtools', () => ({ ReactQueryDevtools: () => null }));
vi.mock('@/lib/web3/config', () => ({ wagmiConfig: {} }));
vi.mock('@/lib/hooks/use-auth', () => ({ useClearQueryCacheOnUserChange: () => undefined }));
vi.mock('@/lib/api/integrations', () => ({
  initOAuth: () => Promise.reject(failure),
  connectWooCommerce: () => Promise.reject(failure),
  disconnectIntegration: () => Promise.reject(failure),
  triggerSync: () => Promise.reject(failure),
  deleteProductLink: () => Promise.reject(failure),
}));
vi.mock('@/lib/api/shopify-billing', () => ({
  getShopifyPlans: () => Promise.reject(failure),
  getShopifyBillingStatus: () => Promise.reject(failure),
  createShopifySubscription: () => Promise.reject(failure),
  changeShopifyPlan: () => Promise.reject(failure),
  cancelShopifySubscription: () => Promise.reject(failure),
  redirectToShopifyBilling: () => undefined,
}));
vi.mock('@/lib/api/trust-scoring', () => ({
  trustScoringApi: { checkSpam: () => Promise.reject(failure) },
}));
vi.mock('@/lib/api/client', () => ({
  api: { post: () => Promise.reject(sessionGone), get: () => Promise.reject(sessionGone) },
}));
vi.mock('@/lib/api', () => ({
  sentimentApi: { analyze: () => Promise.reject(failure) },
}));

import {
  useInitOAuth,
  useConnectWooCommerce,
  useDisconnectIntegration,
  useTriggerSync,
  useDeleteProductLink,
} from '../use-integrations';
import { useShopifySubscribe, useShopifyChangePlan, useShopifyCancelSubscription } from '../use-shopify-billing';
import { useQuickSpamCheck } from '../use-trust-scoring';
import { useSyncProduct, useSyncProductToStores } from '../use-product-sync';
import { useAnalyzeSentiment } from '../use-sentiment';

/** Runs `useHook`'s mutation once with `variables`, and gives the failed mutation the cache saw. */
async function failedMutationOf<V>(
  useHook: () => { mutate: (variables: V) => void },
  variables: V
): Promise<FailedMutation> {
  const seen: FailedMutation[] = [];
  const client = new QueryClient({
    mutationCache: new MutationCache({
      onError: (_error, _variables, _onMutateResult, mutation) => {
        seen.push(mutation);
      },
    }),
    defaultOptions: { mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(useHook, { wrapper });
  result.current.mutate(variables);
  await waitFor(() => expect(seen).toHaveLength(1));
  return seen[0];
}

describe('hooks whose screens show their own error stay out of the app-wide toast', () => {
  it.each([
    ['useInitOAuth', () => failedMutationOf(useInitOAuth, { platform: 'shopify', store_url: 'demo.myshopify.com' })],
    [
      'useConnectWooCommerce',
      () =>
        failedMutationOf(useConnectWooCommerce, {
          store_url: 'https://shop.example.com',
          store_name: null,
          consumer_key: 'ck_0123456789',
          consumer_secret: 'cs_0123456789',
        }),
    ],
    ['useSyncProduct', () => failedMutationOf(useSyncProduct, { productId: 'p-1', integrationId: 'int-1' })],
    [
      'useSyncProductToStores',
      () =>
        failedMutationOf(useSyncProductToStores, {
          productId: 'p-1',
          stores: [{ integration_id: 'int-1', platform: 'shopify', store_url: 'https://demo.myshopify.com' }],
        }),
    ],
    ['useAnalyzeSentiment', () => failedMutationOf(useAnalyzeSentiment, { product_id: 'p-1', content: 'great' })],
  ] as const)('%s', async (_name, run) => {
    const mutation = await run();
    expect(mutation.meta?.toastErrors).toBeUndefined();
    expect(shouldToastMutationError(mutation)).toBe(false);
  });
});

describe('hooks whose screens show nothing of a failure ask for the app-wide toast', () => {
  it.each([
    ['useDisconnectIntegration', () => failedMutationOf(useDisconnectIntegration, 'int-1')],
    ['useTriggerSync', () => failedMutationOf(useTriggerSync, { integrationId: 'int-1', syncType: 'full' as const })],
    ['useDeleteProductLink', () => failedMutationOf(useDeleteProductLink, { integrationId: 'int-1', linkId: 'link-1' })],
    [
      'useShopifySubscribe',
      () => failedMutationOf(useShopifySubscribe, { tier: 'starter', shop_domain: 'demo.myshopify.com' }),
    ],
    [
      'useShopifyChangePlan',
      () => failedMutationOf(useShopifyChangePlan, { new_tier: 'professional', shop_domain: 'demo.myshopify.com' }),
    ],
    [
      'useShopifyCancelSubscription',
      () => failedMutationOf(useShopifyCancelSubscription, { prorate: true, shop_domain: 'demo.myshopify.com' }),
    ],
    ['useQuickSpamCheck', () => failedMutationOf(useQuickSpamCheck, { text: 'buy now!!!' })],
  ] as const)('%s', async (_name, run) => {
    const mutation = await run();
    expect(mutation.meta).toEqual({ toastErrors: true });
    expect(shouldToastMutationError(mutation)).toBe(true);
  });
});

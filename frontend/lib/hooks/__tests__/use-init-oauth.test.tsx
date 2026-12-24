// frontend/lib/hooks/__tests__/use-init-oauth.test.tsx
//
// useInitOAuth starts Shopify's OAuth from the integrations pages (Connect Shopify, Reconnect).
// It assigned the address to window.location, which inside the Shopify admin is the app's frame:
// Shopify's authorize page would load in the frame, while it belongs at the top (found 2026-12-23
// in the review of the embedded gate). It is opened with open(url, '_top') now, as the embedded
// sign-in and the billing pages do, and only if it is Shopify's authorize page.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import type { OAuthInitResponse } from '@/types/integration';

const mocks = vi.hoisted(() => ({ initOAuth: vi.fn() }));

vi.mock('@/lib/api/integrations', () => ({ initOAuth: mocks.initOAuth }));

import { useInitOAuth } from '../use-integrations';

// What the backend answers (ShopifyService.generate_oauth_url).
const AUTHORIZE =
  'https://admin.shopify.com/store/cool-shop/oauth/authorize?client_id=abc&scope=read_products%2Cwrite_products&redirect_uri=https%3A%2F%2Fapi.example.com%2Fapi%2Fv1%2Fintegrations%2Foauth%2Fcallback&state=xyz';
const REQUEST = { platform: 'shopify' as const, store_url: 'cool-shop.myshopify.com' };

let open: ReturnType<typeof vi.fn>;
let addressBefore: string;

function answers(authorizationUrl: unknown) {
  mocks.initOAuth.mockResolvedValue({ authorization_url: authorizationUrl, state: 'xyz' } as OAuthInitResponse);
}

function renderInitOAuth() {
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useInitOAuth(), { wrapper }).result;
}

beforeEach(() => {
  mocks.initOAuth.mockReset();
  open = vi.fn(() => null);
  vi.stubGlobal('open', open);
  addressBefore = window.location.href;
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('useInitOAuth', () => {
  it("opens Shopify's authorize page at the top, never in the document the app runs in", async () => {
    answers(AUTHORIZE);
    const hook = renderInitOAuth();

    hook.current.mutate(REQUEST);

    await waitFor(() => expect(hook.current.isSuccess).toBe(true));
    expect(mocks.initOAuth).toHaveBeenCalledTimes(1);
    expect(mocks.initOAuth.mock.calls[0][0]).toEqual(REQUEST);
    expect(open).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith(AUTHORIZE, '_top');
    expect(window.location.href).toBe(addressBefore);
  });

  it.each([
    ['another site', 'https://evil.example/store/cool-shop/oauth/authorize?state=xyz'],
    ['another page of the admin', 'https://admin.shopify.com/store/cool-shop/settings'],
    ['a script', 'javascript:alert(1)'],
    ['nothing', undefined],
  ])('opens nothing for %s, and fails with a text the screens show', async (_label, address) => {
    answers(address);
    const hook = renderInitOAuth();

    hook.current.mutate(REQUEST);

    await waitFor(() => expect(hook.current.isError).toBe(true));
    expect(hook.current.error?.message).toBe('Shopify could not be opened to connect this store. Please try again.');
    expect(open).not.toHaveBeenCalled();
    expect(window.location.href).toBe(addressBefore);
  });

  it('opens nothing when the request fails, and keeps its error', async () => {
    const refused = new Error('This store is already connected');
    mocks.initOAuth.mockRejectedValue(refused);
    const hook = renderInitOAuth();

    hook.current.mutate(REQUEST);

    await waitFor(() => expect(hook.current.isError).toBe(true));
    expect(hook.current.error).toBe(refused);
    expect(open).not.toHaveBeenCalled();
  });
});

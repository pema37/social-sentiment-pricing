// frontend/app/(auth)/__tests__/embedded-gate.mobile.test.tsx
//
// The web view in which Shopify's mobile app shows the app as a top-level document (2026-12-23).
// App Bridge treats it as embedded (its user agent contains "Unframed", and the window has
// MobileWebView), so the app must too: taken for a standalone page it sent the merchant to /login.
// Here with the real documentMode (embedded-gate.test.tsx replaces it):
// - a full load of a page without embedded=1 and shop is sent to /login by the middleware (a
//   top-level document without the cookie); the gate of the sign-in pages brings it back, with the
//   shop App Bridge kept;
// - the dashboard's provider is embedded: no cookies, no standalone gate.
// Seen in App Bridge's code only: not tried on a phone.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, screen } from '@testing-library/react';

const mocks = vi.hoisted(() => ({ search: '', replace: vi.fn(), push: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: mocks.replace, push: mocks.push }),
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

import { AuthEmbeddedGate } from '../embedded-gate';
import { ShopifyEmbeddedProvider, useShopifyEmbedded } from '@/lib/context/shopify-embedded';
import { getSessionMode } from '@/lib/auth/embedded-session';
import { middleware } from '@/middleware';
import { NextRequest } from 'next/server';

const SHOP = 'cool-store.myshopify.com';
const SITE = 'https://app.example.test';

function inTheMobileWebView() {
  // Only what App Bridge's rule asks for: the user agent Shopify's app really sends is not known.
  vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (iPhone; Unframed)');
  Object.defineProperty(window, 'MobileWebView', { configurable: true, value: { postMessage: () => {} } });
}

beforeEach(() => {
  mocks.search = '';
  mocks.replace.mockReset();
  mocks.push.mockReset();
  // As App Bridge defines it on a page whose address names no shop: from the tab's sessionStorage.
  window.shopify = { idToken: () => new Promise<string>(() => {}), config: { shop: SHOP } };
});

afterEach(() => {
  delete window.shopify;
  Reflect.deleteProperty(window, 'MobileWebView');
  vi.restoreAllMocks();
});

function renderGate() {
  return render(
    <AuthEmbeddedGate>
      <p>the sign-in page</p>
    </AuthEmbeddedGate>
  );
}

describe("a reload in Shopify's mobile web view", () => {
  it('of a page without parameters goes to /login, and from there back to that page with the shop', () => {
    inTheMobileWebView();
    const reload = middleware(new NextRequest(`${SITE}/products?tab=history`, { headers: { 'sec-fetch-dest': 'document' } }));
    const login = new URL(reload.headers.get('location') ?? '');
    expect(login.pathname).toBe('/login');
    mocks.search = login.search.slice(1);

    renderGate();

    expect(screen.queryByText('the sign-in page')).toBeNull();
    expect(mocks.replace).toHaveBeenCalledTimes(1);
    const back = String(mocks.replace.mock.calls[0][0]);
    expect(back).toBe(`/products?tab=history&embedded=1&shop=${SHOP}`);
    // The middleware lets that address through, whatever the web view sends as Sec-Fetch-Dest.
    expect(middleware(new NextRequest(`${SITE}${back}`)).headers.get('location')).toBeNull();
  });

  it('in any other top-level browser shows the sign-in page', async () => {
    mocks.search = `redirect=${encodeURIComponent('/products')}`;

    renderGate();

    expect(await screen.findByText('the sign-in page')).toBeTruthy();
    expect(mocks.replace).not.toHaveBeenCalled();
  });
});

describe("the dashboard in Shopify's mobile web view", () => {
  it('is embedded, session mode included: the sign-in with the ID token, never the standalone gate', async () => {
    inTheMobileWebView();
    function Mode() {
      const { mode, session } = useShopifyEmbedded();
      return <p>{`${mode} ${session.status}`}</p>;
    }

    const view = render(
      <ShopifyEmbeddedProvider>
        <Mode />
      </ShopifyEmbeddedProvider>
    );

    expect(screen.getByText('embedded connecting')).toBeTruthy();
    expect(getSessionMode()).toBe('embedded');
    await act(async () => {});
    view.unmount();
  });
});

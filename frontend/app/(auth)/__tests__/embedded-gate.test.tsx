// frontend/app/(auth)/__tests__/embedded-gate.test.tsx
//
// The gate of the sign-in pages (/login, /register, /forgot-password, /reset-password), R10-D2
// (design R9 4.7). Inside the Shopify admin there is no sign-in page: the app signs in with
// Shopify's ID token on the dashboard. The gate decides by "framed" (documentMode of
// lib/domain/embedded.ts), not by ?embedded=1:
// - a top-level page shows the sign-in page, whatever its URL says;
// - a framed visitor whose shop is known (the URL's shop, else App Bridge's) is sent back into the
//   app: the page named in `redirect` (a path on this site, never a sign-in page; else
//   /dashboard), with embedded=1 and the shop added;
// - a framed visitor whose shop is not known stays (the middleware could send them back here) and
//   sees a card; "Open ActualPrice" goes to the dashboard on a click.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { DocumentMode } from '@/lib/domain/embedded';

const mocks = vi.hoisted(() => ({
  mode: 'standalone' as DocumentMode,
  search: '',
  replace: vi.fn(),
  push: vi.fn(),
}));

// A happy-dom window is a top-level one: the frame check is the one thing replaced.
vi.mock('@/lib/domain/embedded', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/domain/embedded')>();
  return { ...actual, documentMode: (win: unknown): DocumentMode => (win ? mocks.mode : 'unknown') };
});

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: mocks.replace, push: mocks.push }),
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

import { AuthEmbeddedGate } from '../embedded-gate';

const SHOP = 'cool-store.myshopify.com';

function renderGate() {
  return render(
    <AuthEmbeddedGate>
      <p>the sign-in page</p>
    </AuthEmbeddedGate>
  );
}

beforeEach(() => {
  mocks.mode = 'standalone';
  mocks.search = '';
  mocks.replace.mockReset();
  mocks.push.mockReset();
  delete window.shopify;
});

afterEach(() => {
  delete window.shopify;
});

describe('a top-level page', () => {
  it.each(['', `embedded=1&shop=${SHOP}&host=YWRtaW4`, 'redirect=/products'])(
    'shows the sign-in page and goes nowhere (?%s)',
    async (search) => {
      mocks.search = search;

      renderGate();

      expect(await screen.findByText('the sign-in page')).toBeTruthy();
      expect(mocks.replace).not.toHaveBeenCalled();
      expect(mocks.push).not.toHaveBeenCalled();
    }
  );
});

describe('a framed page', () => {
  beforeEach(() => {
    mocks.mode = 'embedded';
  });

  it("goes back into the app with the URL's shop, and never shows the sign-in page", () => {
    mocks.search = `shop=${SHOP}`;

    renderGate();

    expect(screen.queryByText('the sign-in page')).toBeNull();
    expect(mocks.replace).toHaveBeenCalledWith(`/dashboard?embedded=1&shop=${SHOP}`);
    expect(mocks.replace).toHaveBeenCalledTimes(1);
  });

  it('goes to the page named in redirect, with embedded=1 and the shop', () => {
    mocks.search = `shop=${SHOP}&redirect=${encodeURIComponent('/integrations/claim?integration_id=7f3c')}`;

    renderGate();

    expect(mocks.replace).toHaveBeenCalledWith(`/integrations/claim?integration_id=7f3c&embedded=1&shop=${SHOP}`);
  });

  it.each(['//evil.com', 'https://evil.com/x', '/login', '/register'])('never goes to %s', (target) => {
    mocks.search = `shop=${SHOP}&redirect=${encodeURIComponent(target)}`;

    renderGate();

    expect(mocks.replace).toHaveBeenCalledWith(`/dashboard?embedded=1&shop=${SHOP}`);
  });

  it("takes App Bridge's shop when the URL has none", () => {
    window.shopify = { idToken: async () => 'id-token', config: { shop: SHOP } };

    renderGate();

    expect(mocks.replace).toHaveBeenCalledWith(`/dashboard?embedded=1&shop=${SHOP}`);
  });

  it('without a shop, stays and shows a card; "Open ActualPrice" goes to the dashboard on a click', () => {
    mocks.search = 'shop=not-a-shop.example.com';

    renderGate();

    expect(screen.queryByText('the sign-in page')).toBeNull();
    expect(screen.getByRole('heading', { name: 'ActualPrice opens inside your Shopify admin' })).toBeTruthy();
    expect(mocks.replace).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Open ActualPrice' }));

    expect(mocks.replace).toHaveBeenCalledWith('/dashboard');
  });
});

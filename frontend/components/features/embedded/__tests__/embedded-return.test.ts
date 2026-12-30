// frontend/components/features/embedded/__tests__/embedded-return.test.ts

import { describe, it, expect } from 'vitest';
import { embeddedReturnPath, embeddedShopOf } from '../embedded-return';

const SHOP = 'cool-store.myshopify.com';

function params(query: string): URLSearchParams {
  return new URLSearchParams(query);
}

describe('embeddedShopOf', () => {
  it("takes the URL's shop first, then App Bridge's, in lower case", () => {
    expect(embeddedShopOf(params('shop=Cool-Store.myshopify.com'), 'other.myshopify.com')).toBe(SHOP);
    expect(embeddedShopOf(params(''), 'Cool-Store.myshopify.com')).toBe(SHOP);
  });

  it('refuses anything that is not a shop host', () => {
    expect(embeddedShopOf(params('shop=evil.com'), undefined)).toBeNull();
    expect(embeddedShopOf(params('shop=cool-store.myshopify.com.evil.com'), 42)).toBeNull();
    expect(embeddedShopOf(params(''), null)).toBeNull();
  });
});

describe('embeddedReturnPath', () => {
  it('sends a visitor without a target to the dashboard, with embedded=1 and the shop', () => {
    expect(embeddedReturnPath(params(''), SHOP)).toBe(`/dashboard?embedded=1&shop=${SHOP}`);
  });

  it('keeps a target on this site, with its query', () => {
    expect(embeddedReturnPath(params('redirect=/products?tab=history'), SHOP)).toBe(
      `/products?tab=history&embedded=1&shop=${SHOP}`
    );
  });

  it('replaces a shop or embedded value the target already carries', () => {
    expect(embeddedReturnPath(params('redirect=/pricing?shop=other.myshopify.com&embedded=0'), SHOP)).toBe(
      `/pricing?shop=${SHOP}&embedded=1`
    );
  });

  it.each(['//evil.com/x', 'https://evil.com', '/\\evil.com', 'javascript:alert(1)'])(
    'never leaves the site (%s)',
    (target) => {
      expect(embeddedReturnPath(params(`redirect=${encodeURIComponent(target)}`), SHOP)).toBe(
        `/dashboard?embedded=1&shop=${SHOP}`
      );
    }
  );

  it.each(['/login', '/register?x=1', '/forgot-password', '/reset-password', '/confirm-email', '/login/'])(
    'never sends the visitor to a sign-in page (%s)',
    (target) => {
      expect(embeddedReturnPath(params(`redirect=${encodeURIComponent(target)}`), SHOP)).toBe(
        `/dashboard?embedded=1&shop=${SHOP}`
      );
    }
  );

  it('sends nobody anywhere without a shop host', () => {
    expect(embeddedReturnPath(params('redirect=/products'), null)).toBeNull();
    expect(embeddedReturnPath(params(''), 'evil.com')).toBeNull();
  });
});

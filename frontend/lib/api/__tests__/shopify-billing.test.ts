// frontend/lib/api/__tests__/shopify-billing.test.ts
//
// redirectToShopifyBilling: Shopify's charge confirmation page is opened at the top
// (open(url, '_top'): App Bridge leaves the admin with it), never inside the app's frame,
// and only when it is an address of a shop's Shopify admin.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { redirectToShopifyBilling } from '../shopify-billing';

// The form of appSubscriptionCreate's confirmationUrl in Shopify's examples (admin-graphql, latest).
const CONFIRMATION =
  'https://cool-shop.myshopify.com/admin/charges/166357/1029266982/RecurringApplicationCharge/confirm_recurring_application_charge?signature=BAh7--d4c3';
const IN_THE_ADMIN = 'https://admin.shopify.com/store/cool-shop/charges/166357/1029266982/confirm?signature=x';

let open: ReturnType<typeof vi.fn>;
let assign: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  open = vi.fn(() => null);
  vi.stubGlobal('open', open);
  assign = vi.spyOn(window.location, 'assign').mockImplementation(() => undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  delete window.shopify;
});

describe('redirectToShopifyBilling', () => {
  it.each([
    ['on the shop’s own admin host', CONFIRMATION],
    ['under admin.shopify.com', IN_THE_ADMIN],
  ])('opens a confirmation URL %s at the top', (_label, url) => {
    expect(redirectToShopifyBilling(url)).toBe(true);

    expect(open).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith(url, '_top');
    expect(assign).not.toHaveBeenCalled();
  });

  it('opens it at the top from inside a frame as well, never in the frame', () => {
    const top = { location: { assign: vi.fn() } };
    vi.spyOn(window, 'top', 'get').mockReturnValue(top as unknown as Window);

    expect(redirectToShopifyBilling(CONFIRMATION)).toBe(true);

    expect(open).toHaveBeenCalledWith(CONFIRMATION, '_top');
    expect(top.location.assign).not.toHaveBeenCalled();
    expect(assign).not.toHaveBeenCalled();
  });

  it('does not use an older App Bridge API that may be on window.shopify', () => {
    const redirectExternal = vi.fn();
    window.shopify = { redirectExternal } as unknown as Window['shopify'];

    redirectToShopifyBilling(CONFIRMATION);

    expect(redirectExternal).not.toHaveBeenCalled();
    expect(open).toHaveBeenCalledWith(CONFIRMATION, '_top');
  });

  it.each([
    ['another site', 'https://evil.example/admin/charges/1'],
    ['a shop host inside another domain', 'https://cool-shop.myshopify.com.evil.example/admin/charges/1'],
    ['the shop’s storefront', 'https://cool-shop.myshopify.com/pages/pay'],
    ['http', CONFIRMATION.replace('https:', 'http:')],
    ['javascript', 'javascript:alert(document.cookie)'],
    ['a path of this app', '/settings/billing'],
    ['an empty value', ''],
  ])('opens nothing for %s', (_label, url) => {
    expect(redirectToShopifyBilling(url)).toBe(false);

    expect(open).not.toHaveBeenCalled();
    expect(assign).not.toHaveBeenCalled();
  });
});

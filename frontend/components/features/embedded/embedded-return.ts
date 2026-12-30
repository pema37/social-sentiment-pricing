// frontend/components/features/embedded/embedded-return.ts
//
// Where a framed visitor of a sign-in page (/login, /register, /forgot-password, /reset-password,
// /confirm-email) is sent back into the app (design R9 4.7). Inside the Shopify admin there is no
// sign-in page: the app signs in with Shopify's ID token (the dashboard's embedded gate). Pure: no
// React, no window.

import { DEFAULT_AFTER_LOGIN, safeRedirectPath } from '@/lib/domain/redirects';
import { shopDomainOrNull } from '@/lib/domain/embedded';

// Only used to resolve a path; never requested.
const SITE = 'https://site.invalid';

// Sending a framed visitor to one of these would only bring them back to this gate.
const SIGN_IN_PAGES = ['/login', '/register', '/forgot-password', '/reset-password', '/confirm-email'];

function isSignInPage(pathname: string): boolean {
  return SIGN_IN_PAGES.some((page) => pathname === page || pathname.startsWith(`${page}/`));
}

/**
 * The shop to send a framed visitor back with: the URL's `shop` if it is a shop host, else the
 * one App Bridge names (window.shopify.config.shop), else null. Shown and passed on only; the
 * dashboard's sign-in takes the shop from the verified ID token.
 */
export function embeddedShopOf(searchParams: URLSearchParams, appBridgeShop: unknown): string | null {
  return shopDomainOrNull(searchParams.get('shop')) ?? shopDomainOrNull(appBridgeShop);
}

/**
 * The page a framed visitor of a sign-in page goes to: the page named in `redirect` (only a path
 * on this site, safeRedirectPath; a sign-in page or nothing gives /dashboard), with `embedded=1`
 * and `shop` added, which the middleware lets through without the cookie (its rule 1, for a
 * browser that does not send Sec-Fetch-Dest). Null without a shop: the visitor is not sent
 * anywhere then (the middleware could send them back here), and a card is shown in place.
 */
export function embeddedReturnPath(searchParams: URLSearchParams, shop: string | null): string | null {
  const shopHost = shopDomainOrNull(shop);
  if (shopHost === null) return null;

  let target = new URL(safeRedirectPath(searchParams.get('redirect'), DEFAULT_AFTER_LOGIN), SITE);
  if (isSignInPage(target.pathname)) target = new URL(DEFAULT_AFTER_LOGIN, SITE);
  target.searchParams.set('embedded', '1');
  target.searchParams.set('shop', shopHost);
  return target.pathname + target.search + target.hash;
}

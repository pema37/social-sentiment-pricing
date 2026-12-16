// frontend/middleware.ts

/**
 * Server-side auth guard
 *
 * Prevents the "flash of unauthorized content" — where unauthenticated users
 * briefly see the dashboard before the client-side redirect kicks in.
 *
 * How it works:
 * - On login, token.ts sets a cookie flag `ssp_auth=1` alongside the
 *   localStorage JWT. This cookie contains no sensitive data — it's just
 *   a hint that the user has logged in.
 * - This middleware runs server-side before any page renders. It checks
 *   for the cookie and redirects to /login if missing.
 * - The actual JWT validation still happens client-side in the Zustand
 *   auth store (layout.tsx DashboardAuthGate). If someone fakes the
 *   cookie, they'll pass middleware but fail client-side auth.
 *
 * Shopify embedded apps skip this entirely — they use App Bridge session
 * tokens, not cookies or localStorage. The matcher config below excludes
 * the Shopify auth callback routes.
 *
 * FIXED (2026-03-08): /integrations/claim is a public route — it handles
 * its own auth after the Shopify install flow. Middleware must not block it.
 *
 * FIXED (2026-12-11, BUG-373): every response from here also carries the
 * Content-Security-Policy, with `frame-ancestors` for the shop in ?shop= and the
 * Shopify admin only. See "Who may frame the app" below.
 */

import { NextResponse } from 'next/server';
import type { NextRequest } from 'next/server';
import { afterLoginPath, loginPathFor } from '@/lib/domain/redirects';

// Routes that don't require authentication
const PUBLIC_ROUTES = [
  '/login',
  '/register',
  '/forgot-password',
  '/reset-password',
  '/auth/callback',
  '/api/shopify',
  '/api/auth',
  '/integrations/claim', // Shopify post-install claim flow — handles own auth
];

function isPublicRoute(pathname: string): boolean {
  return PUBLIC_ROUTES.some(route => pathname.startsWith(route));
}

// Who may frame the app (BUG-373)
//
// Shopify shows the embedded app in an iframe and wants every HTML response to let
// only the shop that is loading it and the Shopify admin frame it, chosen per request:
//   frame-ancestors https://<shop>.myshopify.com https://admin.shopify.com;
// A wildcard such as https://*.myshopify.com lets every shop's storefront frame any
// page, and fails Shopify's app review (STATIC_FRAME_ANCESTORS). See
// https://shopify.dev/docs/apps/build/security/app-server/set-up-iframe-protection
//
// The shop comes from ?shop=, which Shopify and our OAuth callback put on the URL that
// opens the app. It is used only if it is a plain <name>.myshopify.com host; anything
// else (another domain, a second source, quotes, ";", whitespace, a port) gets the
// admin alone, which is all the admin at admin.shopify.com needs.
//
// next.config.ts sends this same policy, with the admin alone, on every path, so the
// paths this middleware does not run on (see `config.matcher`) are covered too. Next.js
// applies next.config.ts headers first and this middleware's after them, so for the
// same header name this value is the one sent. A host that sent the next.config.ts
// value instead, or both (browsers enforce both), would still let only the admin in.

const SHOPIFY_ADMIN = 'https://admin.shopify.com';

// A DNS label is at most 63 characters. No `u` flag: with it, `i` would also let
// non-ASCII letters such as U+017F (long s) or U+212A (Kelvin sign) match [a-z].
const SHOP_DOMAIN = /^[a-z0-9][a-z0-9-]{0,62}\.myshopify\.com$/i;

// The Content-Security-Policy in next.config.ts up to its frame-ancestors directive.
// Keep them identical: __tests__/frame-ancestors.test.ts fails when they differ.
const CSP_WITHOUT_FRAME_ANCESTORS = "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.shopify.com; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; style-src-elem 'self' 'unsafe-inline' https://fonts.googleapis.com; img-src 'self' data: https: http:; font-src 'self' data: https://fonts.gstatic.com; connect-src 'self' http://localhost:* ws://localhost:* https://*.railway.app https://*.sentry.io wss://*.railway.app https://*.walletconnect.org https://*.walletconnect.com https://api.web3modal.org https://pulse.walletconnect.org https://rpc.sepolia.org https://eth.merkle.io https://*.infura.io https://*.alchemy.com https://cloudflare-eth.com https://ethereum.publicnode.com https://sepolia.publicnode.com;";

/** The shop named in ?shop=, in lower case, or null if it is not a myshopify.com shop. */
function shopFrom(request: NextRequest): string | null {
  const shop = request.nextUrl.searchParams.get('shop');
  return shop && SHOP_DOMAIN.test(shop) ? shop.toLowerCase() : null;
}

function contentSecurityPolicyFor(request: NextRequest): string {
  const shop = shopFrom(request);
  const frameAncestors = shop ? `https://${shop} ${SHOPIFY_ADMIN}` : SHOPIFY_ADMIN;
  return `${CSP_WITHOUT_FRAME_ANCESTORS} frame-ancestors ${frameAncestors};`;
}

export function middleware(request: NextRequest): NextResponse {
  const response = authGuard(request);
  response.headers.set('Content-Security-Policy', contentSecurityPolicyFor(request));
  return response;
}

function authGuard(request: NextRequest): NextResponse {
  const { pathname } = request.nextUrl;

  // Skip middleware for public routes
  if (isPublicRoute(pathname)) {
    // A signed-in user who opens /login goes where ?redirect= asks (a path on this
    // site only), otherwise to the dashboard. The Shopify install flow sends signed-in
    // browsers to /login?redirect=/integrations/claim?integration_id=xxx, and
    // dropping the redirect here would leave the store unlinked.
    const hasAuth = request.cookies.get('ssp_auth')?.value === '1';
    if (hasAuth && pathname === '/login') {
      const target = afterLoginPath(request.nextUrl.searchParams.get('redirect'));
      return NextResponse.redirect(new URL(target, request.url));
    }
    return NextResponse.next();
  }

  // Check for auth cookie
  const hasAuth = request.cookies.get('ssp_auth')?.value === '1';

  if (!hasAuth) {
    // Preserve the full path + search so login can redirect back after auth.
    // The login page reads ?redirect= and navigates there after auth succeeds.
    const loginUrl = new URL(loginPathFor(pathname + request.nextUrl.search), request.url);
    return NextResponse.redirect(loginUrl);
  }

  return NextResponse.next();
}

export const config = {
  matcher: [
    '/((?!_next/static|_next/image|favicon.ico|.*\\.(?:svg|png|jpg|jpeg|gif|webp|ico)$).*)',
  ],
};



// frontend/middleware.ts

/**
 * Server-side auth guard
 *
 * Prevents the "flash of unauthorized content" — where unauthenticated users
 * briefly see the dashboard before the client-side redirect kicks in.
 *
 * How it works:
 * - On login, token.ts sets a cookie flag `ssp_auth=1`. This cookie contains
 *   no sensitive data — it's just a hint that the user has logged in. The JWTs
 *   are in httpOnly cookies that the backend sets.
 * - This middleware runs server-side before any page renders. It checks
 *   for the cookie and redirects to /login if missing.
 * - The JWT itself is checked by the backend: the dashboard's gate
 *   (app/(dashboard)/layout.tsx) asks it through the auth store. If someone
 *   fakes the cookie, they'll pass middleware but not that gate.
 *
 * The app inside the Shopify admin signs in with App Bridge's ID token, not with
 * cookies (lib/hooks/use-embedded-session.ts). Its requests come here too.
 *
 * 2026-12-21 (R10-E, design R9 4.3): the app inside the Shopify admin has no
 * cookie, so a request that may be it passes without one (isEmbeddedRequest:
 * embedded=1 with a shop, Sec-Fetch-Dest iframe or empty). And Shopify's
 * top-level install request at "/" goes on to the backend's install route with
 * its query unchanged.
 *
 * FIXED (2026-03-08): /integrations/claim is a public route — the OAuth
 * callback sends browsers there that may not be signed in, and the dashboard's
 * gate asks for the sign-in. Middleware must not block it.
 *
 * FIXED (2026-12-11, BUG-373): every response from here also carries the
 * Content-Security-Policy, with `frame-ancestors` for the shop in ?shop= and the
 * Shopify admin only. See "Who may frame the app" below.
 */

import { NextResponse } from 'next/server';
import type { NextRequest } from 'next/server';
import { afterLoginPath, loginPathFor } from '@/lib/domain/redirects';
import {
  isEmbeddedRequest,
  isShopifyInstallRequest,
  shopDomainOrNull,
  shopifyInstallUrl,
} from '@/lib/domain/embedded';

// Routes that don't require authentication
const PUBLIC_ROUTES = [
  '/login',
  '/register',
  '/forgot-password',
  '/reset-password',
  '/confirm-email',
  '/auth/callback',
  '/api/shopify',
  '/api/auth',
  '/integrations/claim', // the dashboard's gate asks for the sign-in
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
// The shop comes from ?shop=, which Shopify and the backend's install route put on the
// URL that opens the app. It is used only if it is a plain <name>.myshopify.com host;
// anything else (another domain, a second source, quotes, ";", whitespace, a port) gets
// the admin alone, which is all the admin at admin.shopify.com needs.
//
// next.config.ts sends this same policy, with the admin alone, on every path, so the
// paths this middleware does not run on (see `config.matcher`) are covered too. Next.js
// applies next.config.ts headers first and this middleware's after them, so for the
// same header name this value is the one sent. A host that sent the next.config.ts
// value instead, or both (browsers enforce both), would still let only the admin in.

const SHOPIFY_ADMIN = 'https://admin.shopify.com';

// The shop pattern (<name>.myshopify.com, a DNS label of at most 63 characters, ASCII
// only) is SHOP_DOMAIN_PATTERN in lib/domain/embedded.ts, read through shopDomainOrNull.

// The Content-Security-Policy in next.config.ts up to its frame-ancestors directive.
// Keep them identical: __tests__/frame-ancestors.test.ts fails when they differ.
const CSP_WITHOUT_FRAME_ANCESTORS = "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.shopify.com; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; style-src-elem 'self' 'unsafe-inline' https://fonts.googleapis.com; img-src 'self' data: blob: https: http:; font-src 'self' data: https://fonts.gstatic.com; connect-src 'self' http://localhost:* ws://localhost:* https://*.railway.app https://*.sentry.io wss://*.railway.app https://*.walletconnect.org https://*.walletconnect.com https://api.web3modal.org https://pulse.walletconnect.org https://rpc.sepolia.org https://eth.merkle.io https://*.infura.io https://*.alchemy.com https://cloudflare-eth.com https://ethereum.publicnode.com https://sepolia.publicnode.com https://ethereum-sepolia-rpc.publicnode.com wss://relay.walletconnect.org;";

/** The shop named in ?shop=, in lower case, or null if it is not a myshopify.com shop. */
function shopFrom(request: NextRequest): string | null {
  return shopDomainOrNull(request.nextUrl.searchParams.get('shop'));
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

  // Shopify's top-level install request at "/" (shop, hmac and timestamp, no embedded=1),
  // signed in or not: on to the backend's install route with the query string exactly as
  // it came, so the signature over it still verifies there. The host and path are fixed by
  // NEXT_PUBLIC_API_URL; only the query is the visitor's, and the backend checks it. This
  // is reached once the app's address at Shopify is the frontend (the owner's decision D1).
  if (pathname === '/' && isShopifyInstallRequest(request.nextUrl.searchParams)) {
    const target = shopifyInstallUrl(process.env.NEXT_PUBLIC_API_URL, request.nextUrl.search.replace(/^\?/, ''));
    if (target) {
      return NextResponse.redirect(target, 302);
    }
  }

  // Skip middleware for public routes
  if (isPublicRoute(pathname)) {
    // A signed-in user who opens /login goes where ?redirect= asks (a path on this
    // site only), otherwise to the dashboard. The OAuth callback sends browsers to
    // /login?redirect=/integrations/claim?integration_id=xxx whether they are signed
    // in or not, and dropping the redirect here would leave the store unlinked.
    const hasAuth = request.cookies.get('ssp_auth')?.value === '1';
    if (hasAuth && pathname === '/login') {
      const target = afterLoginPath(request.nextUrl.searchParams.get('redirect'));
      return NextResponse.redirect(new URL(target, request.url));
    }
    return NextResponse.next();
  }

  // Check for auth cookie
  const hasAuth = request.cookies.get('ssp_auth')?.value === '1';

  // The app inside the Shopify admin has no cookie (it signs in with the shop's ID token,
  // in the browser): embedded=1 with a shop host, a frame's document (Sec-Fetch-Dest:
  // iframe) or a fetch (Sec-Fetch-Dest: empty, Next's client navigation and prefetch) pass.
  // A top-level document without the cookie is still sent to login. The pages are shells
  // that get their data from the API in the browser; the client gate decides who sees
  // what (lib/domain/embedded.ts, isEmbeddedRequest).
  if (
    !hasAuth &&
    isEmbeddedRequest({
      searchParams: request.nextUrl.searchParams,
      secFetchDest: request.headers.get('sec-fetch-dest'),
    })
  ) {
    return NextResponse.next();
  }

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



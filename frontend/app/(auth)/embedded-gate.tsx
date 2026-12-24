'use client';

export const dynamic = 'force-dynamic';

// frontend/app/(auth)/embedded-gate.tsx
//
// The gate of the sign-in pages (/login, /register, /forgot-password, /reset-password).
// Inside the Shopify admin there is no sign-in page: the app signs in with Shopify's ID token on
// the dashboard (its embedded gate, components/features/embedded).
//
// CHANGED (2026-12-21, R10-D2; BUG-902's frontend half, design R9 4.7): it decided by
// `?embedded=1`, so a top-level page with that parameter lost its sign-in page, and a framed page
// without it (any navigation inside the admin) showed one. It decides by "framed" now
// (documentMode, lib/domain/embedded.ts), as the dashboard's provider does:
// - top-level: the sign-in page, whatever the URL says;
// - framed, the shop known (the URL's `shop`, else App Bridge's): back into the app, to the page
//   named in `redirect` (a path on this site, never a sign-in page; else /dashboard) with
//   `embedded=1&shop=<shop>` added, which the middleware lets through without the cookie;
// - framed, the shop not known: a card in place (sending the visitor away could bring them back
//   here), whose "Open ActualPrice" goes to the dashboard on a click.
// CHANGED (2026-12-23): the web view in which Shopify's mobile app shows the app without a frame
// counts as framed here (documentMode, App Bridge's own test). A full load of a page without the
// parameters comes here from there: the middleware takes it for a top-level visit without the
// cookie. App Bridge still knows the shop then (it keeps the first address's in the tab).
// Until the mode is known (the server render and the first render of a hydration) the sign-in page
// renders as before.

import { useSearchParams, useRouter } from 'next/navigation';
import { Suspense, useEffect, useSyncExternalStore } from 'react';
import { documentMode, type DocumentMode } from '@/lib/domain/embedded';
import { DEFAULT_AFTER_LOGIN } from '@/lib/domain/redirects';
import {
  EmbeddedReturning,
  EmbeddedSignInPageNotice,
  embeddedReturnPath,
  embeddedShopOf,
} from '@/components/features/embedded';

/** Nothing to subscribe to: a document keeps its mode for its whole life. */
function subscribeToNothing(): () => void {
  return () => {};
}

function clientDocumentMode(): DocumentMode {
  return documentMode(window);
}

function serverDocumentMode(): DocumentMode {
  return 'unknown';
}

/** The shop App Bridge names, once its script has loaded (only read inside Shopify). */
function appBridgeShop(): unknown {
  return typeof window !== 'undefined' ? window.shopify?.config?.shop : undefined;
}

function Gate({ children }: { children: React.ReactNode }) {
  const searchParams = useSearchParams();
  const router = useRouter();
  const mode = useSyncExternalStore(subscribeToNothing, clientDocumentMode, serverDocumentMode);
  const insideShopify = mode === 'embedded';
  const returnPath = insideShopify ? embeddedReturnPath(searchParams, embeddedShopOf(searchParams, appBridgeShop())) : null;

  // Inside Shopify → merchants never see login/register: back into the app.
  useEffect(() => {
    if (returnPath !== null) {
      router.replace(returnPath);
    }
  }, [returnPath, router]);

  if (!insideShopify) {
    return <>{children}</>;
  }

  if (returnPath !== null) {
    return <EmbeddedReturning />;
  }

  return <EmbeddedSignInPageNotice onOpen={() => router.replace(DEFAULT_AFTER_LOGIN)} />;
}

export function AuthEmbeddedGate({ children }: { children: React.ReactNode }) {
  return (
    <Suspense fallback={<div className="min-h-screen" />}>
      <Gate>{children}</Gate>
    </Suspense>
  );
}


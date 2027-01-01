'use client';

// frontend/app/(dashboard)/layout.tsx

/**
 * Dashboard Layout
 * Wraps all dashboard pages with auth protection + shell.
 *
 * Two auth paths, chosen by the document's mode (useShopifyEmbedded().mode):
 * 1. Embedded (a framed document: the Shopify admin) → EmbeddedGate: the app renders only once
 *    the sign-in with Shopify's ID token is ready; every other state is a card, and nothing
 *    navigates (no /login, no reload)
 * 2. Standalone (direct browser)     → JWT from httpOnly cookie, redirect to /login if missing
 * Until the mode is known (the server render and the first render of a hydration): a loading card.
 *
 * Updated Feb 21, 2026 — Shopify App Store compliance
 * CHANGED (2026-12-21, R10-D2; BUG-902's frontend half, design R9 4.4): the embedded branch was
 * two cards in this file ("Connecting to Shopify..." and a "Reload App" error), decided by the
 * URL's parameters. It is EmbeddedGate now (components/features/embedded), by "framed"; the
 * standalone branch is unchanged, and runs only once the document is known to be top-level.
 * CHANGED (2026-12-23): when the session cannot be checked (the server restarting, no network) the
 * standalone branch shows SessionCheckFailed instead of sending a signed-in merchant to /login.
 */

import { Suspense, useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { listenToOtherTabs } from '@/lib/auth/other-tabs';
import { useAuthStore } from '@/lib/stores/auth-store';
import {
  ShopifyEmbeddedProvider,
  useShopifyEmbedded,
} from '@/lib/context/shopify-embedded';
import { DashboardShell, SessionCheckFailed } from '@/components/layout';
import { ErrorBoundary } from '@/components/ui';
import { EmbeddedGate, EmbeddedSessionBanner } from '@/components/features/embedded';
import { loginPathFor } from '@/lib/domain/redirects';

// ─── Outer wrapper: provides Shopify context + Suspense boundary ─────

export default function DashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <Suspense fallback={<LoadingScreen />}>
      <ShopifyEmbeddedProvider>
        <DashboardAuthGate>{children}</DashboardAuthGate>
      </ShopifyEmbeddedProvider>
    </Suspense>
  );
}

// ─── Inner gate: handles auth for both embedded & standalone ─────────

function DashboardAuthGate({ children }: { children: React.ReactNode }) {
  const { mode, session } = useShopifyEmbedded();

  // Embedded: the shell and the page only once the sign-in is ready (its hook reads the account).
  if (mode === 'embedded') {
    return (
      <EmbeddedGate session={session}>
        <DashboardShell>
          <EmbeddedSessionBanner session={session} />
          <ErrorBoundary>
            {children}
          </ErrorBoundary>
        </DashboardShell>
      </EmbeddedGate>
    );
  }

  // Not known yet: nothing may ask the API or redirect before it is.
  if (mode !== 'standalone') {
    return <LoadingScreen />;
  }

  return <StandaloneAuthGate>{children}</StandaloneAuthGate>;
}

// ─── Standalone gate (a top-level document) ──────────────────────────

function StandaloneAuthGate({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const { isAuthenticated, isLoading, signedOut, sessionCheckFailed, checkAuth } = useAuthStore();

  // Standalone path: check existing JWT on mount
  useEffect(() => {
    checkAuth();
  }, [checkAuth]);

  // A sign-in as somebody else, or a Sign Out, in another tab of this browser
  useEffect(() => listenToOtherTabs(), []);

  // Standalone path: redirect to login if not authenticated, asking it to come back
  // here (with the query string: /integrations/claim needs its integration_id).
  // After a Sign Out, plain /login: the next account to sign in on this tab must not
  // land on the previous one's last page (useSignOut has pushed /login already, and
  // Next's router keeps the newer of two pending navigations).
  // Not when nothing answered (sessionCheckFailed): the visitor may well be signed in.
  useEffect(() => {
    if (!isLoading && !isAuthenticated && !sessionCheckFailed) {
      router.push(
        signedOut ? '/login' : loginPathFor(window.location.pathname + window.location.search)
      );
    }
  }, [isLoading, isAuthenticated, signedOut, sessionCheckFailed, router]);

  // ── Loading states ──────────────────────────────────────────────────

  // Standalone: still checking auth
  if (isLoading) {
    return <LoadingScreen />;
  }

  // Standalone: no answer about the session (try again), or not authenticated (will redirect
  // via useEffect above)
  if (!isAuthenticated) {
    return sessionCheckFailed ? <SessionCheckFailed onRetry={checkAuth} /> : null;
  }

  // ── Authenticated — render dashboard ────────────────────────────────

  return (
    <DashboardShell>
      <ErrorBoundary>
        {children}
      </ErrorBoundary>
    </DashboardShell>
  );
}

// ─── Shared loading component ────────────────────────────────────────

function LoadingScreen({ message = 'Loading...' }: { message?: string }) {
  return (
    <div className="min-h-screen bg-gray-50 flex items-center justify-center">
      <div className="text-center">
        <div className="w-8 h-8 border-4 border-blue-600 border-t-transparent rounded-full animate-spin mx-auto mb-4" />
        <p className="text-sm text-gray-500">{message}</p>
      </div>
    </div>
  );
}



'use client';

// frontend/lib/context/shopify-embedded.tsx

/**
 * Shopify Embedded Context
 *
 * Whether ActualPrice runs inside the Shopify admin, and its sign-in there, for all dashboard
 * components.
 *
 * Usage in any component:
 *   const { isEmbedded, shopDomain } = useShopifyEmbedded();
 *
 * - Embedded means framed, or in the web view in which Shopify's mobile app shows the app without
 *   a frame. Any other top-level document is not, whatever its URL says (documentMode,
 *   lib/domain/embedded.ts).
 * - In embedded mode the sign-in is useEmbeddedSession (lib/hooks/use-embedded-session.ts): the
 *   Shopify ID token of App Bridge is exchanged for the app JWT, which lib/auth/embedded-session.ts
 *   holds in memory. `session` carries its state and actions for the embedded gate.
 * - Exposes isEmbedded so billing, payments and auth pages can render conditionally.
 * - Keeps the standalone (non-Shopify) auth flow untouched.
 *
 * CHANGED (2026-12-21, R10-D1; BUG-902's frontend half, design R9 4.2, 4.5 and 4.6):
 * - The mode came from `?embedded=1&shop&host`: a top-level page with those parameters ran as
 *   embedded (and put a Shopify token into the bearer slot of a page whose cookies were valid),
 *   and the app inside the admin lost the mode on any link without them. It is "framed" now.
 * - The raw Shopify ID token was stored as the bearer (setTokens(token, token)) and sent to every
 *   route, none of which accepts it. It now goes only to the exchange and the install start.
 * - refreshSessionToken is gone: the API client renews the app JWT through the renewer the hook
 *   registers. hostParam is gone (no consumer; App Bridge reads `host` itself).
 * - The session mode of lib/auth/embedded-session.ts is set while this provider renders, before
 *   any child's effect can call the API (in a framed page, no cookie may ever be sent).
 */

import { createContext, useContext, useMemo, useSyncExternalStore, type ReactNode } from 'react';
import { setSessionMode } from '@/lib/auth/embedded-session';
import { documentMode, shopDomainOrNull, type DocumentMode } from '@/lib/domain/embedded';
import {
  embeddedSessionMessage,
  initialEmbeddedSessionState,
  isSessionSettled,
} from '@/lib/domain/embedded-session';
import { useEmbeddedSession, type EmbeddedSession } from '@/lib/hooks/use-embedded-session';

// ─── Types ───────────────────────────────────────────────────────────

export interface ShopifyEmbeddedState {
  /**
   * 'embedded' inside Shopify (framed in the admin, or in the mobile app's web view), 'standalone'
   * in any other top-level document, 'unknown' until the browser has said which (the server render
   * and the first render of a hydration).
   */
  mode: DocumentMode;
  /** True when running inside the Shopify admin (mode 'embedded'). */
  isEmbedded: boolean;
  /**
   * The shop host (e.g. "cool-store.myshopify.com"), in embedded mode only: the exchange's once
   * it answered, else the URL's or App Bridge's. Null in standalone mode.
   */
  shopDomain: string | null;
  /**
   * True once the mode is known and, in embedded mode, the sign-in has settled (any state but
   * connecting and needs_install): ready, or a state the gate shows instead of the app.
   */
  isSessionReady: boolean;
  /** In embedded mode, the fixed text of a settled state other than ready; null otherwise. */
  sessionError: string | null;
  /** The embedded sign-in: its state (table 4.4) and actions, for the embedded gate. */
  session: EmbeddedSession;
}

function doNothing(): void {}

const defaultState: ShopifyEmbeddedState = {
  mode: 'unknown',
  isEmbedded: false,
  shopDomain: null,
  isSessionReady: false,
  sessionError: null,
  session: {
    ...initialEmbeddedSessionState(),
    message: embeddedSessionMessage('connecting'),
    retryAction: null,
    banner: null,
    retry: doNothing,
    refresh: doNothing,
    connectStore: doNothing,
  },
};

// ─── Context ─────────────────────────────────────────────────────────

const ShopifyEmbeddedContext = createContext<ShopifyEmbeddedState>(defaultState);

export function useShopifyEmbedded(): ShopifyEmbeddedState {
  return useContext(ShopifyEmbeddedContext);
}

// ─── Provider ────────────────────────────────────────────────────────

interface Props {
  children: ReactNode;
}

export function ShopifyEmbeddedProvider({ children }: Props) {
  const mode = useDocumentMode();
  const isEmbedded = mode === 'embedded';
  const urlShop = useSyncExternalStore(subscribeToNothing, readUrlShop, readNoShop);

  // The sign-in inside the admin. It runs only in embedded mode, and stops on unmount (BUG-103):
  // the App Bridge poll is cleared, and nothing that answers later is stored or shown.
  const session = useEmbeddedSession({ enabled: isEmbedded, shopHint: urlShop });

  const value = useMemo<ShopifyEmbeddedState>(() => {
    const isSessionReady = isEmbedded ? isSessionSettled(session.status) : mode === 'standalone';
    return {
      mode,
      isEmbedded,
      shopDomain: isEmbedded ? session.shop : null,
      isSessionReady,
      sessionError: isEmbedded && isSessionReady && session.status !== 'ready' ? session.message : null,
      session,
    };
  }, [mode, isEmbedded, session]);

  return (
    <ShopifyEmbeddedContext.Provider value={value}>
      {children}
    </ShopifyEmbeddedContext.Provider>
  );
}

// ─── Helpers ─────────────────────────────────────────────────────────

/**
 * Nothing to subscribe to: a document is framed or top-level for its whole life, and the mobile
 * web view has its user agent and `MobileWebView` before any script of the page runs (App Bridge,
 * the page's first script, reads them only once, as it loads).
 */
function subscribeToNothing(): () => void {
  return doNothing;
}

function clientDocumentMode(): DocumentMode {
  return documentMode(window);
}

function serverDocumentMode(): DocumentMode {
  return 'unknown';
}

/** The URL's `shop`, if it is a shop host: shown while connecting, never trusted for anything. */
function readUrlShop(): string | null {
  return shopDomainOrNull(new URLSearchParams(window.location.search).get('shop'));
}

function readNoShop(): string | null {
  return null;
}

/**
 * The mode of this document: 'unknown' on the server and in the first render of a hydration
 * (so that both render the same), then 'embedded' or 'standalone'.
 *
 * Also sets the session mode of lib/auth/embedded-session.ts, which the API client and the token
 * module decide by, while this provider renders: a child's effect runs before this provider's
 * own, so an effect would be too late, and a child that called the API first (the dashboard
 * gate's checkAuth, for example) would run as a standalone page: with the browser's cookies,
 * /auth/refresh, and /login on a refusal. Idempotent: the value never changes in one document.
 */
function useDocumentMode(): DocumentMode {
  if (typeof window !== 'undefined') {
    const mode = documentMode(window);
    if (mode !== 'unknown') setSessionMode(mode);
  }
  return useSyncExternalStore(subscribeToNothing, clientDocumentMode, serverDocumentMode);
}


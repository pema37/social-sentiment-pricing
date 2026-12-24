'use client';

// frontend/lib/hooks/use-embedded-session.ts

/**
 * The sign-in of the app inside the Shopify admin (BUG-902's frontend half, design R9 4.4-4.6).
 *
 * In a framed document the only credential is the app JWT that
 * POST /api/v1/auth/shopify/session answers for a Shopify ID token of App Bridge. This hook:
 *
 * - registers the renewer of lib/auth/embedded-session.ts: wait for App Bridge (10 s), ask it for
 *   an ID token (10 s), exchange it, and once more with a new ID token after a 401. The session
 *   module stores the app JWT the renewer reports; the API client calls the same renewer, through
 *   one shared flight, when the JWT is missing, nearly expired, or refused with a 401;
 * - signs in on mount through that same flight, then reads the account (the auth store's
 *   checkAuth(), GET /auth/me with the app JWT) and only then is `ready`;
 * - gives that read, and the install start, 30 s each (SIGN_IN_CALL_TIMEOUT_MS): the card shows no
 *   button while they run. After that the call has failed, and its answer is not used;
 * - keeps the states of table 4.4 (lib/domain/embedded-session.ts), and listens for "session lost";
 * - signs in again when a renewal of a ready app names another integration of the shop (the store
 *   was connected again or claimed meanwhile, maybe by another account): the app is taken down at
 *   once and shows again only with the account that the new app JWT is for;
 * - for a shop that is not linked and has nothing to claim, when a sign-in (the first one, or
 *   "Try again") ends so, starts connecting it at once: the install start answers Shopify's
 *   authorize page, which is opened at top level (open(url, '_top')) after R10-E's check of the
 *   address. When the backend answers that an attempt has just failed, nothing is opened:
 *   `connectStore()` (a person's "Try again") sends retry=1. When a renewal of a working app answers
 *   so (e.g. after Disconnect), nothing starts on its own: the state is `needs_connect`, and
 *   `connectStore()` (a person's "Connect") does it (design 4.4.3: a working merchant is not
 *   pulled out of the page).
 *
 * Nothing is stored anywhere but in lib/auth/embedded-session.ts's memory: the raw ID token is a
 * local value of one call; the app JWT never enters React state. Nothing navigates the frame,
 * except the authorize page opened at top level. Mount it once per document (the
 * ShopifyEmbeddedProvider does), with `enabled` only in embedded mode.
 *
 * Unmounting stops everything (BUG-103): the App Bridge poll, the ID-token wait and the time limits
 * are cleared, the exchange is aborted, and nothing that answers later is stored or set. React
 * Strict Mode's remount carries on with the sign-in the first mount started.
 */

import { useCallback, useEffect, useMemo, useReducer, useRef } from 'react';
import { exchangeShopifySession, refusalOf, startEmbeddedInstall } from '@/lib/api/shopify-session';
import {
  onEmbeddedSessionLost,
  registerEmbeddedRenewer,
  renewEmbeddedSession,
  type EmbeddedRenewal,
  type EmbeddedSessionLostReason,
} from '@/lib/auth/embedded-session';
import { withinTheLimit } from '@/lib/auth/sign-in-call';
import {
  APP_BRIDGE_FIRST_POLL_MS,
  APP_BRIDGE_WAIT_MS,
  ID_TOKEN_TIMEOUT_MS,
  bannerOf,
  embeddedSessionMessage,
  embeddedSessionReducer,
  exchangeVerdict,
  initialEmbeddedSessionState,
  installVerdict,
  nextAppBridgePoll,
  renewalOf,
  retryActionOf,
  signsInAgain,
  startsInstallAutomatically,
  type EmbeddedSessionEvent,
  type EmbeddedSessionState,
  type FinalExchangeVerdict,
  type RetryAction,
  type ShopifyAttempt,
} from '@/lib/domain/embedded-session';
import { useAuthStore } from '@/lib/stores/auth-store';
import type { ShopifyAppBridge } from '@/types/shopify-session';

export type {
  EmbeddedSessionState,
  EmbeddedSessionStatus,
  InstallFailureStatus,
  InstallPhase,
  InstallProgress,
  LinkedShopSession,
  RetryAction,
} from '@/lib/domain/embedded-session';

// ─────────────────────────────────────────────────────────────────────────────
// Types
// ─────────────────────────────────────────────────────────────────────────────

/** What the embedded gate (item R10-D2) can do. Each is a no-op when the hook is not enabled. */
export interface EmbeddedSessionActions {
  /**
   * "Try again": sign in again in place, without reloading the frame (retryAction 'sign_in').
   * Also after a claim from `needs_account`: the exchange then answers 200.
   */
  retry: () => void;
  /**
   * Run the exchange again and keep a ready app while it runs (after a claim from the claim
   * banner). When the answer names another integration (the claimed one took the place of the
   * linked one), the app is signed in again before it shows. Outside `ready` it is `retry`.
   *
   * `onAnswered` is called once it is over: the state holds what the exchange said, or what it was
   * when the exchange could not be done. Not after an unmount.
   */
  refresh: (onAnswered?: () => void) => void;
  /**
   * Connect the store again: the install start with retry=1, then Shopify's authorize page at top
   * level. "Try again" of `connect_failed` and "Connect" of `needs_connect` (both retryAction
   * 'connect_store'), and the Reconnect banner. Ignored while a start is running.
   */
  connectStore: () => void;
}

/** The hook's state, what the gate shows for it, and its actions. */
export interface EmbeddedSession extends EmbeddedSessionState, EmbeddedSessionActions {
  /** The fixed text of `status` (null in `ready`). */
  message: string | null;
  /** What "Try again" does in `status`, or null where there is none. */
  retryAction: RetryAction | null;
  /** In `ready`: the banner over the app ('claim' before 'reconnect'), or null. */
  banner: 'claim' | 'reconnect' | null;
}

export interface UseEmbeddedSessionOptions {
  /** True in embedded mode (a framed document). Nothing runs otherwise. */
  enabled: boolean;
  /** A shop host to show until the exchange names the shop (the URL's `shop`), or null. */
  shopHint?: string | null;
}

// ─────────────────────────────────────────────────────────────────────────────
// App Bridge
// ─────────────────────────────────────────────────────────────────────────────

function appBridgeNow(): ShopifyAppBridge | null {
  return typeof window !== 'undefined' && window.shopify ? window.shopify : null;
}

/**
 * Polls for App Bridge's global (window.shopify). The page waits for its script tag
 * (app/layout.tsx), so the first look finds it, unless the script could not be loaded or refused
 * to start. Polls from 50 ms, doubling up to 500 ms (nextAppBridgePoll). Resolves null after `timeoutMs`,
 * or at once when `signal` aborts (the pending poll is cleared then: no timer outlives the hook,
 * BUG-103).
 */
function waitForAppBridge(timeoutMs: number, signal: AbortSignal): Promise<ShopifyAppBridge | null> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve(null);
      return;
    }
    const loaded = appBridgeNow();
    if (loaded) {
      resolve(loaded);
      return;
    }

    let interval = APP_BRIDGE_FIRST_POLL_MS;
    let elapsed = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const onAbort = () => {
      clearTimeout(timer);
      resolve(null);
    };
    const settle = (appBridge: ShopifyAppBridge | null) => {
      signal.removeEventListener('abort', onAbort);
      resolve(appBridge);
    };
    const poll = () => {
      elapsed += interval;
      const appBridge = appBridgeNow();
      if (appBridge) {
        settle(appBridge);
        return;
      }
      if (elapsed >= timeoutMs) {
        settle(null);
        return;
      }
      interval = nextAppBridgePoll(interval);
      timer = setTimeout(poll, interval);
    };

    signal.addEventListener('abort', onAbort, { once: true });
    timer = setTimeout(poll, interval);
  });
}

/**
 * A new ID token from App Bridge, or null when idToken() throws, rejects, answers nothing usable,
 * or has not answered within `timeoutMs`; null at once when `signal` aborts. An answer that comes
 * later is dropped. The token is returned, never kept.
 */
function idTokenWithin(appBridge: ShopifyAppBridge, timeoutMs: number, signal: AbortSignal): Promise<string | null> {
  return new Promise((resolve) => {
    if (signal.aborted || typeof appBridge.idToken !== 'function') {
      resolve(null);
      return;
    }
    let settled = false;
    // Called only once `timer` is set: by the timer, the abort listener (added after it) or idToken().
    const finish = (idToken: string | null) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal.removeEventListener('abort', onAbort);
      resolve(idToken);
    };
    const onAbort = () => finish(null);

    const timer = setTimeout(() => finish(null), timeoutMs);
    signal.addEventListener('abort', onAbort, { once: true });
    try {
      appBridge.idToken().then(
        (idToken) => finish(typeof idToken === 'string' && idToken !== '' ? idToken : null),
        () => finish(null)
      );
    } catch {
      finish(null);
    }
  });
}

/**
 * One attempt with Shopify: App Bridge (waited for), a new ID token, then `call` with it. The
 * shop App Bridge names is reported to `onShop` (a hint until the exchange names it). An abort
 * at any point gives `no_answer`, which the caller drops.
 */
async function shopifyAttempt<T>(
  signal: AbortSignal,
  call: (idToken: string) => Promise<T>,
  onShop: (shop: string | null) => void
): Promise<ShopifyAttempt<T>> {
  const appBridge = await waitForAppBridge(APP_BRIDGE_WAIT_MS, signal);
  if (signal.aborted) return { kind: 'no_answer' };
  if (!appBridge || typeof appBridge.idToken !== 'function') return { kind: 'bridge_unavailable' };
  onShop(typeof appBridge.config?.shop === 'string' ? appBridge.config.shop : null);

  const idToken = await idTokenWithin(appBridge, ID_TOKEN_TIMEOUT_MS, signal);
  if (signal.aborted) return { kind: 'no_answer' };
  if (idToken === null) return { kind: 'bridge_unavailable' };

  try {
    return { kind: 'answered', body: await call(idToken) };
  } catch (error) {
    return refusalOf(error);
  }
}

/** The exchange, once more with a new ID token after a first 401 (exchangeVerdict decides). */
async function exchangeWithShopify(
  signal: AbortSignal,
  onShop: (shop: string | null) => void
): Promise<FinalExchangeVerdict> {
  for (let attemptNumber = 1; ; attemptNumber += 1) {
    const attempt = await shopifyAttempt(signal, (idToken) => exchangeShopifySession(idToken, signal), onShop);
    const verdict = exchangeVerdict(attempt, attemptNumber);
    if (verdict.kind !== 'try_again_with_a_new_id_token') return verdict;
    // Unmounted meanwhile: the verdict of no answer (the caller drops it).
    if (signal.aborted) return { kind: 'not_signed_in', status: 'error', claimIntegrationId: null, renewal: 'unavailable' };
  }
}

/** Sends the top window to `url` (App Bridge carries open(url, '_top') out of the admin's frame). */
function openAtTop(url: string): void {
  window.open(url, '_top');
}

// ─────────────────────────────────────────────────────────────────────────────
// The hook
// ─────────────────────────────────────────────────────────────────────────────

export function useEmbeddedSession({ enabled, shopHint = null }: UseEmbeddedSessionOptions): EmbeddedSession {
  const [state, dispatch] = useReducer(embeddedSessionReducer, undefined, initialEmbeddedSessionState);
  const checkAuth = useAuthStore((store) => store.checkAuth);

  // Aborted when the hook unmounts; renewed by React Strict Mode's remount (see the main effect).
  const lifetime = useRef<AbortController | null>(null);
  // Set when this hook's renewer reported an exchange verdict with a live lifetime (signIn).
  const verdictSeen = useRef(false);
  // How many runs of this hook's renewer are under way.
  const renewersRunning = useRef(0);
  // True while an install start runs.
  const installing = useRef(false);
  // The number of the newest sign-in: an earlier one that is still waiting reports nothing.
  const newestSignIn = useRef(0);

  /** The live lifetime's signal, or null after the unmount (or before the mount). */
  const liveSignal = useCallback((): AbortSignal | null => {
    const controller = lifetime.current;
    return controller && !controller.signal.aborted ? controller.signal : null;
  }, []);

  const dispatchWhileLive = useCallback(
    (signal: AbortSignal, event: EmbeddedSessionEvent) => {
      if (!signal.aborted) dispatch(event);
    },
    []
  );

  /** The install start, then Shopify's authorize page at top level (4.4.1 and 4.4.3). */
  const startInstall = useCallback(
    async (retry: boolean) => {
      const signal = liveSignal();
      if (signal === null || installing.current) return;
      installing.current = true;
      dispatch({ type: 'install_started' });
      try {
        const attempt = await shopifyAttempt(
          signal,
          (idToken) => withinTheLimit(signal, (limited) => startEmbeddedInstall(idToken, retry, limited)),
          (shop) => dispatchWhileLive(signal, { type: 'shop_hint', shop })
        );
        if (signal.aborted) return;
        const verdict = installVerdict(attempt);
        if (verdict.kind === 'failed') {
          dispatch({ type: 'install_failed', status: verdict.status });
          return;
        }
        dispatch({ type: 'install_opened' });
        try {
          openAtTop(verdict.url);
        } catch {
          dispatch({ type: 'install_failed', status: 'error' });
        }
      } finally {
        installing.current = false;
      }
    },
    [liveSignal, dispatchWhileLive]
  );

  /**
   * The renewer registered with lib/auth/embedded-session.ts. It reports the app JWT of a 200 to
   * that module (which stores it) and every verdict to this hook's state. It starts nothing itself:
   * the automatic step of a shop that is not linked follows the state (the effect below), so a
   * renewal of a working app never sends the merchant out of the admin.
   */
  const renewer = useCallback(async (): Promise<EmbeddedRenewal> => {
    renewersRunning.current += 1;
    try {
      for (;;) {
        const signal = liveSignal();
        if (signal === null) return { outcome: 'unavailable' };
        const verdict = await exchangeWithShopify(signal, (shop) => dispatchWhileLive(signal, { type: 'shop_hint', shop }));
        // Aborted meanwhile: unmounted (liveSignal is null now), or Strict Mode's remount, which
        // made a new lifetime: carry on with that one.
        if (signal.aborted) continue;
        verdictSeen.current = true;
        dispatch({ type: 'exchange_verdict', verdict });
        return renewalOf(verdict);
      }
    } finally {
      renewersRunning.current -= 1;
    }
  }, [liveSignal, dispatchWhileLive]);

  /** Sign in (on mount, and "Try again"): one renewal through the shared flight, then the account. */
  const signIn = useCallback(async () => {
    const signal = liveSignal();
    if (signal === null) return;
    newestSignIn.current += 1;
    const thisSignIn = newestSignIn.current;
    // Unmounted, or signing in again meanwhile: that sign-in says how it ended.
    const isOver = () => signal.aborted || thisSignIn !== newestSignIn.current;
    dispatch({ type: 'connecting' });
    verdictSeen.current = false;

    let outcome = await renewEmbeddedSession();
    if (isOver()) return;
    if (!verdictSeen.current && renewersRunning.current === 0) {
      // The flight joined was not this hook's (one an earlier mount was ending): once more.
      outcome = await renewEmbeddedSession();
      if (isOver()) return;
    }
    if (outcome !== 'renewed') {
      dispatch({ type: 'sign_in_failed' });
      return;
    }

    // The app JWT is held: read the account with it (GET /auth/me), as the shell needs it.
    try {
      await withinTheLimit(signal, () => checkAuth());
    } catch {
      if (!isOver()) dispatch({ type: 'sign_in_failed' });
      return;
    }
    if (isOver()) return;
    // Without an answer the store keeps the account it had, which may be another one's.
    const { isAuthenticated, sessionCheckFailed } = useAuthStore.getState();
    dispatch(isAuthenticated && !sessionCheckFailed ? { type: 'signed_in' } : { type: 'sign_in_failed' });
  }, [liveSignal, checkAuth]);

  /** The API client reported that the session ended: leave `ready`, and let the auth store know. */
  const onSessionLost = useCallback(
    (reason: EmbeddedSessionLostReason) => {
      if (liveSignal() === null) return;
      dispatch({ type: 'session_lost', reason });
      // The bearer is already cleared: checkAuth() sends nothing and records "not signed in".
      void checkAuth();
    },
    [liveSignal, checkAuth]
  );

  useEffect(() => {
    if (!enabled) return;
    // React Strict Mode unmounts and remounts once in development: the remount needs a live one.
    if (lifetime.current === null || lifetime.current.signal.aborted) {
      lifetime.current = new AbortController();
    }
    const controller = lifetime.current;
    const unregister = registerEmbeddedRenewer(renewer);
    const unsubscribe = onEmbeddedSessionLost(onSessionLost);
    void signIn();
    return () => {
      controller.abort();
      unregister();
      unsubscribe();
    };
  }, [enabled, renewer, onSessionLost, signIn]);

  useEffect(() => {
    if (enabled && shopHint) dispatch({ type: 'shop_hint', shop: shopHint });
  }, [enabled, shopHint]);

  // 4.4.1: a sign-in that ended with the shop not linked and nothing to claim connects the store at
  // once. Only a sign-in leads there (anywhere else the reducer gives needs_connect, a button), and
  // the start's own phase keeps it from running twice.
  const installsNow = startsInstallAutomatically(state);
  useEffect(() => {
    if (enabled && installsNow) void startInstall(false);
  }, [enabled, installsNow, startInstall]);

  // A renewal of a ready app named another integration: the reducer took the app down. A whole
  // sign-in, not only the account: the renewal that said so may still be running (signIn joins it,
  // then renews once more), or may have answered too late for its app JWT to be stored.
  const signsInNow = signsInAgain(state);
  useEffect(() => {
    if (enabled && signsInNow) void signIn();
  }, [enabled, signsInNow, signIn]);

  const status = state.status;

  const retry = useCallback(() => {
    void signIn();
  }, [signIn]);

  const refresh = useCallback(
    (onAnswered?: () => void) => {
      const signal = liveSignal();
      if (signal === null) return;
      const renew = async () => {
        const outcome = await renewEmbeddedSession();
        // A refusal ended the session (the verdict set the state): the auth store forgets it too.
        if (outcome === 'refused' && !signal.aborted) void checkAuth();
      };
      void (status === 'ready' ? renew() : signIn()).then(() => {
        if (!signal.aborted) onAnswered?.();
      });
    },
    [status, signIn, liveSignal, checkAuth]
  );

  const connectStore = useCallback(() => {
    void startInstall(true);
  }, [startInstall]);

  return useMemo(
    () => ({
      ...state,
      message: embeddedSessionMessage(state.status),
      retryAction: retryActionOf(state.status),
      banner: state.status === 'ready' ? bannerOf(state.session) : null,
      retry,
      refresh,
      connectStore,
    }),
    [state, retry, refresh, connectStore]
  );
}

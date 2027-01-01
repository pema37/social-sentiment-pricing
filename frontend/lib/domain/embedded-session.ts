// frontend/lib/domain/embedded-session.ts
//
// Pure rules of the sign-in inside the Shopify admin (BUG-902's frontend half; design R9,
// sections 4.4 and 4.5). No React, no fetch, no timers, no storage: the hook
// lib/hooks/use-embedded-session.ts does the calls and feeds their outcomes in here.
//
//   exchangeVerdict        an answer of POST /api/v1/auth/shopify/session -> the gate's state (table 4.4)
//   installVerdict         an answer of POST /api/v1/integrations/shopify/install/session (4.4.1)
//   renewalOf              what the renewer reports to lib/auth/embedded-session.ts
//   embeddedSessionReducer how the hook's state moves
//   embeddedSessionMessage the fixed text of each state; retryActionOf, bannerOf, isSessionSettled
//   startsInstallAutomatically, signsInAgain   what the hook does on its own in a state
//   nextAppBridgePoll and the time limits (when a renewal is due: lib/auth/embedded-session.ts)

import type { IntegrationStatus } from '@/types/integration';
import { checkedShopifyAuthorizeUrl, shopDomainOrNull } from './embedded';

// ---------------------------------------------------------------------------
// States
// ---------------------------------------------------------------------------

/**
 * The state of the embedded sign-in (the gate shows one screen per state; only `ready` shows the
 * app). Meaningful in embedded mode only.
 */
export type EmbeddedSessionStatus =
  /** Waiting for App Bridge, for an ID token or for the exchange's answer. */
  | 'connecting'
  /** No App Bridge after 10 s, or no ID token from it within 10 s. */
  | 'bridge_unavailable'
  /** The exchange answered 200 and the account was read: the app. */
  | 'ready'
  /** 401 twice, with two ID tokens; or "session lost" while ready. */
  | 'session_refused'
  /**
   * 409 SHOP_NOT_LINKED without an integration to claim, ending a sign-in (the first one, or "Try
   * again"): connecting the store at once (OAuth at top level, 4.4.1). Also while a Connect runs.
   */
  | 'needs_install'
  /**
   * 409 SHOP_NOT_LINKED without an integration to claim, outside a sign-in: a renewal of a working
   * app (e.g. after Disconnect), or one while a card shows. The store is no longer linked; it is
   * connected only on a click ("Connect" sends retry=1), never automatically (4.4.3: a working
   * merchant is not pulled out of the page).
   */
  | 'needs_connect'
  /** The install start answered 409 SHOPIFY_CONNECT_JUST_FAILED: "Try again" sends retry=1. */
  | 'connect_failed'
  /** 409 SHOP_NOT_LINKED with an integration to claim: sign in or create an account, then confirm. */
  | 'needs_account'
  /** 409 SHOP_LINK_AMBIGUOUS. */
  | 'ambiguous'
  /** 403 ACCOUNT_INACTIVE. */
  | 'inactive'
  /** 403 ADMIN_ACCOUNT: the store is linked to an administrator's account, which never opens here. */
  | 'admin_account'
  /** 503 SHOPIFY_SESSION_UNAVAILABLE. */
  | 'unavailable'
  /** 429. */
  | 'rate_limited'
  /** The network, a 5xx, an answer that cannot be used, anything else. */
  | 'error';

export const EMBEDDED_SESSION_STATUSES: readonly EmbeddedSessionStatus[] = [
  'connecting',
  'bridge_unavailable',
  'ready',
  'session_refused',
  'needs_install',
  'needs_connect',
  'connect_failed',
  'needs_account',
  'ambiguous',
  'inactive',
  'admin_account',
  'unavailable',
  'rate_limited',
  'error',
];

/**
 * The states an exchange that did not sign in can end in. (`needs_connect` is not one: the reducer
 * makes it of a `needs_install` verdict that does not end a sign-in.)
 */
export type NotSignedInStatus = Exclude<EmbeddedSessionStatus, 'connecting' | 'ready' | 'connect_failed' | 'needs_connect'>;

/** The states a failed install start ends in. */
export type InstallFailureStatus = 'connect_failed' | 'bridge_unavailable' | 'session_refused' | 'unavailable' | 'rate_limited' | 'error';

// ---------------------------------------------------------------------------
// What the hook saw
// ---------------------------------------------------------------------------

/**
 * How one of the two calls failed (lib/api/shopify-session.ts, refusalOf):
 * - `refused`: an error status, with the structured detail's `error_code` (null without one) and
 *   `claim_integration_id` (as sent: checked here);
 * - `no_answer`: the network, or nothing that could be read.
 */
export type ShopifyCallFailure =
  | { kind: 'refused'; status: number; errorCode: string | null; claimIntegrationId: unknown }
  | { kind: 'no_answer' };

/**
 * One attempt with Shopify: App Bridge, an ID token, and one call. `answered` is a 2xx with its
 * body (checked here, not trusted); `bridge_unavailable` means no call was made.
 */
export type ShopifyAttempt<TBody = unknown> =
  | { kind: 'answered'; body: TBody }
  | ShopifyCallFailure
  | { kind: 'bridge_unavailable' };

/** The shop's link as the exchange's 200 tells it. Never the token. */
export interface LinkedShopSession {
  /** The shop host of the verified ID token, in lower case. */
  shop: string;
  integrationId: string;
  integrationStatus: IntegrationStatus;
  needsReconnect: boolean;
  /** An unowned integration of the shop the linked account can claim (a UUID), or null. */
  claimIntegrationId: string | null;
}

/** The app JWT of a 200, for lib/auth/embedded-session.ts only (never React state). */
export interface AppJwtGrant {
  accessToken: string;
  /** Seconds. */
  expiresIn: number;
}

/**
 * What an exchange attempt means:
 * - `try_again_with_a_new_id_token`: a first 401; ask App Bridge for a new ID token and exchange once more;
 * - `signed_in`: a usable 200;
 * - `not_signed_in`: the state to show, the claim id of needs_account, and what the renewal
 *   reports: `refused` when the shop has no session (the bearer is dropped), `unavailable` when it
 *   could not be had now (the bearer is kept until its deadline).
 */
export type ExchangeVerdict =
  | { kind: 'try_again_with_a_new_id_token' }
  | { kind: 'signed_in'; grant: AppJwtGrant; session: LinkedShopSession }
  | { kind: 'not_signed_in'; status: NotSignedInStatus; claimIntegrationId: string | null; renewal: 'refused' | 'unavailable' };

/** A verdict that ends an exchange. */
export type FinalExchangeVerdict = Exclude<ExchangeVerdict, { kind: 'try_again_with_a_new_id_token' }>;

/** A 401 gets one more try with a new ID token: two attempts in all. */
export const MAX_EXCHANGE_ATTEMPTS = 2;

// The backend's integration ids: UUIDs (any version), as str(uuid) writes them or in upper case.
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const INTEGRATION_STATUSES: ReadonlySet<string> = new Set<IntegrationStatus>(['active', 'error', 'paused', 'disconnected']);

function uuidOrNull(value: unknown): string | null {
  return typeof value === 'string' && UUID_PATTERN.test(value) ? value : null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function notSignedIn(
  status: NotSignedInStatus,
  renewal: 'refused' | 'unavailable',
  claimIntegrationId: string | null = null
): FinalExchangeVerdict {
  return { kind: 'not_signed_in', status, claimIntegrationId, renewal };
}

/** The 200 body, if every field this app relies on is there and well formed. */
function signedInOf(body: unknown): FinalExchangeVerdict | null {
  if (!isRecord(body)) return null;
  const {
    access_token: accessToken,
    expires_in: expiresIn,
    shop,
    integration_id: integrationId,
    integration_status: integrationStatus,
    needs_reconnect: needsReconnect,
    claim_integration_id: claimIntegrationId,
  } = body;
  const shopHost = shopDomainOrNull(shop);
  if (typeof accessToken !== 'string' || accessToken === '') return null;
  if (typeof expiresIn !== 'number' || !Number.isFinite(expiresIn) || expiresIn <= 0) return null;
  if (shopHost === null) return null;
  if (typeof integrationId !== 'string' || integrationId === '') return null;
  if (typeof integrationStatus !== 'string' || !INTEGRATION_STATUSES.has(integrationStatus)) return null;
  if (typeof needsReconnect !== 'boolean') return null;
  return {
    kind: 'signed_in',
    grant: { accessToken, expiresIn },
    session: {
      shop: shopHost,
      integrationId,
      integrationStatus: integrationStatus as IntegrationStatus,
      needsReconnect,
      // A claim id that is not a UUID is dropped: the app works without the banner.
      claimIntegrationId: uuidOrNull(claimIntegrationId),
    },
  };
}

/**
 * The verdict of exchange attempt number `attemptNumber` (1 for the first): the table of 4.4.
 *
 *   200 (usable)                         signed_in
 *   200 (unusable body)                  error            unavailable
 *   401 (any), attempt 1                 try again with a new ID token
 *   401 (any), attempt 2 or later        session_refused  refused
 *   409 SHOP_NOT_LINKED, claim null      needs_install    refused  (the reducer: needs_connect outside a sign-in)
 *   409 SHOP_NOT_LINKED, claim UUID      needs_account    refused  (with the claim id)
 *   409 SHOP_NOT_LINKED, other claim     error            refused  (never an automatic install)
 *   409 SHOP_LINK_AMBIGUOUS              ambiguous        refused
 *   403 ACCOUNT_INACTIVE                 inactive         refused
 *   403 ADMIN_ACCOUNT                    admin_account    refused
 *   503 SHOPIFY_SESSION_UNAVAILABLE      unavailable      unavailable
 *   429                                  rate_limited     unavailable
 *   App Bridge missing / no ID token     bridge_unavailable unavailable
 *   anything else, the network           error            unavailable
 */
export function exchangeVerdict(attempt: ShopifyAttempt, attemptNumber: number): ExchangeVerdict {
  switch (attempt.kind) {
    case 'bridge_unavailable':
      return notSignedIn('bridge_unavailable', 'unavailable');
    case 'no_answer':
      return notSignedIn('error', 'unavailable');
    case 'answered':
      return signedInOf(attempt.body) ?? notSignedIn('error', 'unavailable');
    case 'refused':
      break;
  }

  const { status, errorCode, claimIntegrationId } = attempt;
  if (status === 401) {
    return attemptNumber < MAX_EXCHANGE_ATTEMPTS
      ? { kind: 'try_again_with_a_new_id_token' }
      : notSignedIn('session_refused', 'refused');
  }
  if (status === 409 && errorCode === 'SHOP_NOT_LINKED') {
    if (claimIntegrationId === null || claimIntegrationId === undefined) return notSignedIn('needs_install', 'refused');
    const claim = uuidOrNull(claimIntegrationId);
    return claim === null ? notSignedIn('error', 'refused') : notSignedIn('needs_account', 'refused', claim);
  }
  if (status === 409 && errorCode === 'SHOP_LINK_AMBIGUOUS') return notSignedIn('ambiguous', 'refused');
  if (status === 403 && errorCode === 'ACCOUNT_INACTIVE') return notSignedIn('inactive', 'refused');
  if (status === 403 && errorCode === 'ADMIN_ACCOUNT') return notSignedIn('admin_account', 'refused');
  if (status === 503 && errorCode === 'SHOPIFY_SESSION_UNAVAILABLE') return notSignedIn('unavailable', 'unavailable');
  if (status === 429) return notSignedIn('rate_limited', 'unavailable');
  return notSignedIn('error', 'unavailable');
}

/**
 * What the renewer reports to lib/auth/embedded-session.ts (its EmbeddedRenewal): the grant of a
 * 200, which that module stores; `refused` (it drops the bearer) or `unavailable` (it keeps it).
 */
export type RenewalReport =
  | { outcome: 'renewed'; accessToken: string; expiresIn: number }
  | { outcome: 'refused' }
  | { outcome: 'unavailable' };

export function renewalOf(verdict: FinalExchangeVerdict): RenewalReport {
  if (verdict.kind === 'signed_in') {
    return { outcome: 'renewed', accessToken: verdict.grant.accessToken, expiresIn: verdict.grant.expiresIn };
  }
  return { outcome: verdict.renewal };
}

// ---------------------------------------------------------------------------
// The install start (4.4.1)
// ---------------------------------------------------------------------------

/** `open`: the checked authorize URL to open with open(url, '_top'); `failed`: the state to show. */
export type InstallVerdict = { kind: 'open'; url: string } | { kind: 'failed'; status: InstallFailureStatus };

/**
 *   200 with Shopify's authorize page (checkedShopifyAuthorizeUrl)  open
 *   200 with anything else                                          error
 *   409 SHOPIFY_CONNECT_JUST_FAILED                                 connect_failed
 *   401 (any)                                                       session_refused
 *   503 SHOPIFY_SESSION_UNAVAILABLE                                 unavailable
 *   429                                                             rate_limited
 *   App Bridge missing / no ID token                                bridge_unavailable
 *   anything else, the network                                      error
 */
export function installVerdict(attempt: ShopifyAttempt): InstallVerdict {
  switch (attempt.kind) {
    case 'bridge_unavailable':
      return { kind: 'failed', status: 'bridge_unavailable' };
    case 'no_answer':
      return { kind: 'failed', status: 'error' };
    case 'answered': {
      const url = isRecord(attempt.body) ? checkedShopifyAuthorizeUrl(attempt.body.authorization_url) : null;
      return url === null ? { kind: 'failed', status: 'error' } : { kind: 'open', url };
    }
    case 'refused':
      break;
  }
  const { status, errorCode } = attempt;
  if (status === 409 && errorCode === 'SHOPIFY_CONNECT_JUST_FAILED') return { kind: 'failed', status: 'connect_failed' };
  if (status === 401) return { kind: 'failed', status: 'session_refused' };
  if (status === 503 && errorCode === 'SHOPIFY_SESSION_UNAVAILABLE') return { kind: 'failed', status: 'unavailable' };
  if (status === 429) return { kind: 'failed', status: 'rate_limited' };
  return { kind: 'failed', status: 'error' };
}

// ---------------------------------------------------------------------------
// The hook's state
// ---------------------------------------------------------------------------

/**
 * The install start's own progress, apart from the state: the automatic step of needs_install
 * and the Reconnect banner of a ready app both use it (a failed reconnect keeps the app).
 */
export type InstallPhase = 'idle' | 'starting' | 'opened' | 'failed';

export interface InstallProgress {
  phase: InstallPhase;
  /** Why it failed (phase `failed`), else null. */
  failure: InstallFailureStatus | null;
}

export interface EmbeddedSessionState {
  status: EmbeddedSessionStatus;
  /** The shop: the 200's once there is one, else a hint (the URL's, App Bridge's), else null. */
  shop: string | null;
  /** The linked shop of the last 200 (no token); null when the shop has no session. */
  session: LinkedShopSession | null;
  /** needs_account: the unowned integration to claim. Null otherwise. */
  claimIntegrationId: string | null;
  install: InstallProgress;
  /** `connecting` because a renewal of a ready app named another integration (signsInAgain). */
  relinked: boolean;
}

export type EmbeddedSessionEvent =
  /** A shop host from the URL or from App Bridge, used until the exchange names the shop. */
  | { type: 'shop_hint'; shop: string | null }
  /** A sign-in starts (the first one, or "Try again"). */
  | { type: 'connecting' }
  /** A renewal ended: the hook's own sign-in, or one the API client asked for. */
  | { type: 'exchange_verdict'; verdict: FinalExchangeVerdict }
  /** The sign-in ended with the app JWT held and the account read (the auth store's checkAuth). */
  | { type: 'signed_in' }
  /** The sign-in ended without that (no renewal, or the account could not be read). */
  | { type: 'sign_in_failed' }
  /** The API client reported that the session ended (lib/auth/embedded-session.ts). */
  | { type: 'session_lost'; reason: 'renewal_refused' | 'request_refused' }
  | { type: 'install_started' }
  /** The authorize page was opened at top level: the frame is about to go. */
  | { type: 'install_opened' }
  | { type: 'install_failed'; status: InstallFailureStatus };

const IDLE_INSTALL: InstallProgress = { phase: 'idle', failure: null };

export function initialEmbeddedSessionState(): EmbeddedSessionState {
  return { status: 'connecting', shop: null, session: null, claimIntegrationId: null, install: IDLE_INSTALL, relinked: false };
}

/**
 * The next state. Rules beyond the table:
 * - `ready` comes only from `signed_in` after a 200 (the app renders only with the account read);
 * - a renewal that is only "not now" (`unavailable`) leaves a ready app alone: the API client keeps
 *   using the bearer until its deadline, and each request fails on its own after that;
 * - a refused renewal, or "session lost", ends a ready app;
 * - a renewal that names another integration than the ready app's: the store was connected again or
 *   claimed meanwhile, maybe by another account. The app goes at once (`connecting`): the account and
 *   the data on screen may no longer be the app JWT's, and the hook signs in again (signsInAgain);
 * - 409 SHOP_NOT_LINKED without a claim id is `needs_install` (the automatic step, see
 *   startsInstallAutomatically) only when it ends a sign-in (the state is `connecting`). While the
 *   store is already being connected (`needs_install`) it changes nothing. Anywhere else (a ready
 *   app, a card) it is `needs_connect`: a button, never an automatic step;
 * - an install started from a ready app (Reconnect) keeps the app; its failure stays in `install`.
 */
export function embeddedSessionReducer(state: EmbeddedSessionState, event: EmbeddedSessionEvent): EmbeddedSessionState {
  switch (event.type) {
    case 'shop_hint': {
      const shop = shopDomainOrNull(event.shop);
      return state.shop === null && shop !== null ? { ...state, shop } : state;
    }

    case 'connecting':
      return {
        ...state,
        status: 'connecting',
        session: null,
        claimIntegrationId: null,
        install: IDLE_INSTALL,
        relinked: false,
      };

    case 'exchange_verdict': {
      const { verdict } = event;
      if (verdict.kind === 'signed_in') {
        const { session } = verdict;
        const linked = { ...state, shop: session.shop, session, claimIntegrationId: null };
        const isAnother = state.session !== null && state.session.integrationId !== session.integrationId;
        return state.status === 'ready' && isAnother ? { ...linked, status: 'connecting', relinked: true } : linked;
      }
      if (state.status === 'ready' && verdict.renewal === 'unavailable') return state;
      let status: EmbeddedSessionStatus = verdict.status;
      if (verdict.status === 'needs_install' && state.status !== 'connecting') {
        if (state.status === 'needs_install') return state;
        status = 'needs_connect';
      }
      return {
        ...state,
        status,
        session: null,
        claimIntegrationId: verdict.claimIntegrationId,
        install: IDLE_INSTALL,
      };
    }

    case 'signed_in':
      if (state.status !== 'connecting') return state;
      return state.session === null ? { ...state, status: 'error' } : { ...state, status: 'ready' };

    case 'sign_in_failed':
      return state.status === 'connecting' ? { ...state, status: 'error', session: null } : state;

    case 'session_lost':
      return state.status === 'ready' ? { ...state, status: 'session_refused', session: null } : state;

    case 'install_started':
      return {
        ...state,
        status: state.status === 'ready' ? 'ready' : 'needs_install',
        install: { phase: 'starting', failure: null },
      };

    case 'install_opened':
      return { ...state, install: { phase: 'opened', failure: null } };

    case 'install_failed':
      return {
        ...state,
        status: state.status === 'ready' ? 'ready' : event.status,
        install: { phase: 'failed', failure: event.status },
      };
  }
}

/**
 * True when the hook should start connecting the store on its own (4.4.1): a sign-in ended in
 * `needs_install` and no install start has run since. Only the reducer leads there, so a renewal of
 * a working app never does (it gives `needs_connect`), and a Connect click (phase `starting`) is not
 * repeated.
 */
export function startsInstallAutomatically(state: EmbeddedSessionState): boolean {
  return state.status === 'needs_install' && state.install.phase === 'idle';
}

/**
 * True when the hook should sign in again on its own: a renewal of a ready app named another
 * integration of the shop, so the account must be read again before the app shows. The sign-in's
 * own `connecting` ends it.
 */
export function signsInAgain(state: EmbeddedSessionState): boolean {
  return state.status === 'connecting' && state.relinked;
}

// ---------------------------------------------------------------------------
// What the gate shows
// ---------------------------------------------------------------------------

const MESSAGES: Record<EmbeddedSessionStatus, string | null> = {
  connecting: 'Connecting to Shopify...',
  bridge_unavailable:
    "Shopify's app connection did not answer. If an ad or script blocker is on for the Shopify admin, turn it off for this page, then try again.",
  ready: null,
  session_refused: 'Shopify could not confirm your session. Try again, or reload the app from your Shopify admin.',
  needs_install: 'Connecting your store...',
  needs_connect: 'This store is no longer connected to ActualPrice. Connect it to keep using the app.',
  connect_failed: 'Connecting your store did not finish. Try again to connect it.',
  needs_account: 'Sign in to ActualPrice, or create an account, to link this store.',
  ambiguous:
    'This store is connected to more than one ActualPrice account. In the account you want to use, disconnect the store and connect it again, or contact support.',
  inactive: 'This ActualPrice account has been deactivated. Please contact support.',
  admin_account:
    "Administrator accounts cannot be used inside Shopify: everyone who can open this store's admin would share the administrator's rights. Disconnect the store in that account and sign out of ActualPrice in this browser, then open the app here again and link another account.",
  unavailable: 'Sign-in from the Shopify admin is not available right now. Please try again later.',
  rate_limited: 'Too many attempts. Wait a minute, then try again.',
  error: 'Something went wrong while connecting to ActualPrice. Try again.',
};

/** The fixed text of a state (null for `ready`). Never a server's or a browser's text. */
export function embeddedSessionMessage(status: EmbeddedSessionStatus): string | null {
  return MESSAGES[status];
}

/**
 * What "Try again" does in a state: `sign_in` repeats the sign-in in place (no reload);
 * `connect_store` asks the install start again with retry=1; null where the state offers no
 * "Try again" (it is working, or needs a person: support, a sign-in card).
 */
export type RetryAction = 'sign_in' | 'connect_store';

export function retryActionOf(status: EmbeddedSessionStatus): RetryAction | null {
  switch (status) {
    case 'bridge_unavailable':
    case 'session_refused':
    case 'unavailable':
    case 'rate_limited':
    case 'error':
      return 'sign_in';
    case 'connect_failed':
    case 'needs_connect':
      return 'connect_store';
    default:
      return null;
  }
}

/**
 * The banner over a ready app: the claim confirmation (4.4.2) before the reconnect (4.4.3), or none.
 */
export function bannerOf(session: LinkedShopSession | null): 'claim' | 'reconnect' | null {
  if (session === null) return null;
  if (session.claimIntegrationId !== null) return 'claim';
  return session.needsReconnect ? 'reconnect' : null;
}

/** False while the sign-in is still working (connecting, or connecting the store). */
export function isSessionSettled(status: EmbeddedSessionStatus): boolean {
  return status !== 'connecting' && status !== 'needs_install';
}

// ---------------------------------------------------------------------------
// Timing
// ---------------------------------------------------------------------------

/** How long the sign-in waits for App Bridge's global to appear. */
export const APP_BRIDGE_WAIT_MS = 10_000;
/** How long App Bridge may take to answer idToken(). */
export const ID_TOKEN_TIMEOUT_MS = 10_000;
export const APP_BRIDGE_FIRST_POLL_MS = 50;
export const APP_BRIDGE_MAX_POLL_MS = 500;

/**
 * How long one call of the sign-in may take before it counts as failed, so that its card gets a
 * button: the install start, reading the account after the exchange, and the calls that link the
 * store to an account (lib/auth/sign-in-call.ts). (The exchange has the renewal's own limit,
 * lib/auth/embedded-session.ts.)
 */
export const SIGN_IN_CALL_TIMEOUT_MS = 30_000;

/** The next poll for App Bridge after one of `interval` ms: doubled, at most 500 ms. */
export function nextAppBridgePoll(interval: number): number {
  return Math.min(interval * 2, APP_BRIDGE_MAX_POLL_MS);
}

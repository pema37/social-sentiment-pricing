// frontend/lib/auth/embedded-session.ts

/**
 * The embedded session: what a document framed in the Shopify admin holds to call the API.
 *
 * Inside the admin the app runs in a frame of another site, where the browser sends no cookie of
 * the app. There the only credential is the app JWT that POST /api/v1/auth/shopify/session
 * answers (a 5-minute ActualPrice access token, `expires_in` 300) for a Shopify ID token from App
 * Bridge. This module keeps that JWT in memory, and nothing else does (design R9 4.5 and 4.6;
 * BUG-902's frontend half):
 *
 * - The session mode of the document, set once ({@link setSessionMode}). lib/auth/token.ts and
 *   lib/api/client.ts decide by it: in embedded mode no cookie is sent (`credentials: 'omit'`),
 *   the bearer is the embedded one, /auth/refresh is never called and nothing navigates.
 * - The embedded bearer, with a deadline counted on the page's monotonic clock
 *   (`performance.now()`), so a wrong wall clock does not matter and nobody reads the JWT. It is
 *   never written to web storage, IndexedDB, a cookie, a URL or a property of `window`. It is
 *   held for the life of the document, and written only by a renewal ({@link renewEmbeddedSession}).
 * - The renewer: the function that gets a new ID token from App Bridge and exchanges it. Its
 *   owner registers it ({@link registerEmbeddedRenewer}); the API client calls it, through one
 *   shared flight, when the bearer is missing or nearly expired and after a 401.
 * - "Session lost": the API client reports with {@link endEmbeddedSession} that the session ended
 *   (a refused renewal, or a 401 for a request sent again after a renewal); the embedded gate
 *   subscribes with {@link onEmbeddedSessionLost} and leaves its ready state. Nothing navigates.
 *
 * A standalone document (a top-level page: WooCommerce merchants, e-mail sign-in) never sets
 * the embedded mode and never uses anything here.
 */

// ─────────────────────────────────────────────────────────────────────────────
// The session mode
// ─────────────────────────────────────────────────────────────────────────────

/** 'embedded': the document runs framed in the Shopify admin. 'standalone': any other document. */
export type SessionMode = 'standalone' | 'embedded';

let sessionMode: SessionMode | null = null;

/**
 * Sets the session mode of this document. Call it once, before anything calls the API: the
 * embedded provider does, from whether the document is framed (a document is framed or top-level
 * for its whole life). Setting the same value again does nothing (a remount under Strict Mode).
 *
 * @throws Error when the mode was already set to the other value: one document cannot change
 *   mode, so that a token of one session can never be sent by the other.
 */
export function setSessionMode(mode: SessionMode): void {
  if (sessionMode !== null && sessionMode !== mode) {
    throw new Error(`The session mode of this document is already '${sessionMode}'; it cannot become '${mode}'.`);
  }
  sessionMode = mode;
}

/** The session mode of this document: 'standalone' until {@link setSessionMode} says otherwise. */
export function getSessionMode(): SessionMode {
  return sessionMode ?? 'standalone';
}

/** True when this document was set to embedded mode. */
export function isEmbeddedSession(): boolean {
  return sessionMode === 'embedded';
}

// ─────────────────────────────────────────────────────────────────────────────
// The embedded bearer
// ─────────────────────────────────────────────────────────────────────────────

/** A renewal is due when the bearer has this many milliseconds or fewer left. */
export const EMBEDDED_RENEWAL_MARGIN_MS = 30_000;

interface EmbeddedBearer {
  token: string;
  /** When it expires, on the clock of performance.now(), in milliseconds. */
  deadline: number;
}

let embeddedBearer: EmbeddedBearer | null = null;

/** The app JWT of the embedded session, or null. Held as it is, also past its deadline. */
export function getEmbeddedBearer(): string | null {
  return embeddedBearer?.token ?? null;
}

/** True while an embedded bearer is held and its deadline has not come. */
export function hasUnexpiredEmbeddedBearer(): boolean {
  return embeddedBearer !== null && performance.now() < embeddedBearer.deadline;
}

/**
 * True when a request should wait for a renewal first: no bearer is held, or it has
 * {@link EMBEDDED_RENEWAL_MARGIN_MS} (30 s) or less left.
 */
export function embeddedBearerNeedsRenewal(): boolean {
  return embeddedBearer === null || embeddedBearer.deadline - performance.now() <= EMBEDDED_RENEWAL_MARGIN_MS;
}

/** Forgets the embedded bearer. Nothing else is cleared, and nobody is told. */
export function clearEmbeddedBearer(): void {
  embeddedBearer = null;
}

// ─────────────────────────────────────────────────────────────────────────────
// The renewer
// ─────────────────────────────────────────────────────────────────────────────

/**
 * What a renewal ended with, as the renewer reports it:
 * - `renewed`: the exchange answered 200; `accessToken` and `expiresIn` (seconds) are its
 *   `access_token` and `expires_in`. This module stores them; the renewer keeps no copy.
 * - `refused`: the shop's session is gone for now: the exchange refused it (a second 401 with a
 *   new ID token, 409 not linked or ambiguous, 403 inactive). The bearer is cleared.
 * - `unavailable`: it could not be done now (App Bridge did not answer, the network, a 5xx, a
 *   429, 503 SHOPIFY_SESSION_UNAVAILABLE). The bearer is kept and used until its deadline.
 */
export type EmbeddedRenewal =
  | { outcome: 'renewed'; accessToken: string; expiresIn: number }
  | { outcome: 'refused' }
  | { outcome: 'unavailable' };

/** The outcome of {@link renewEmbeddedSession}. */
export type EmbeddedRenewalOutcome = EmbeddedRenewal['outcome'];

/**
 * Gets a new Shopify ID token from App Bridge (`shopify.idToken()`), sends it to
 * POST /api/v1/auth/shopify/session, and reports the result. It must not store the token itself,
 * and it may reject: a rejection counts as `unavailable`.
 *
 * It MUST send the exchange with apiClient's per-request `bearer` option (the ID token). In
 * embedded mode a request without that option first waits for the renewal in progress, and on a
 * 401 for a renewal too: called from the renewer, that renewal is this one, so it would wait for
 * itself until the time limit ({@link EMBEDDED_RENEWAL_TIMEOUT_MS}) and fail. With the option, the
 * exchange is sent at once and its 401 comes back as it is.
 */
export type EmbeddedRenewer = () => Promise<EmbeddedRenewal>;

/**
 * How long a renewal may take before it counts as `unavailable`, so that the requests waiting
 * for it fail (retryably) instead of hanging. Longer than the renewer's own waits together (10 s
 * for App Bridge and 10 s for each of at most two ID tokens, lib/hooks/use-embedded-session.ts),
 * which leaves 15 s for its two exchanges: with 30 s, a renewal that was still working could be
 * given up. An answer that comes later is ignored.
 */
export const EMBEDDED_RENEWAL_TIMEOUT_MS = 45_000;

let registeredRenewer: EmbeddedRenewer | null = null;
let renewalInFlight: Promise<EmbeddedRenewalOutcome> | null = null;

/**
 * Registers the renewer of this document's embedded session; the last one registered is used.
 * Returns a function that unregisters it, and only it (a later registration stays).
 */
export function registerEmbeddedRenewer(renewer: EmbeddedRenewer): () => void {
  registeredRenewer = renewer;
  return () => {
    if (registeredRenewer === renewer) registeredRenewer = null;
  };
}

/** True while a renewer is registered. */
export function hasEmbeddedRenewer(): boolean {
  return registeredRenewer !== null;
}

/**
 * Runs the registered renewer and stores what it got: one renewal at a time, shared by every
 * caller that asks while it runs (the API client's requests, and the gate's first sign-in and
 * "Try again", which should call this too so that they never run a second exchange beside it).
 *
 * Resolves with the outcome, never rejects: `unavailable` when no renewer is registered, when the
 * renewer rejects or has not answered within {@link EMBEDDED_RENEWAL_TIMEOUT_MS}, and for a
 * `renewed` answer without a token or a positive lifetime. A `refused`
 * outcome clears the bearer; nobody is told here: the caller decides (the API client reports it
 * with {@link endEmbeddedSession}).
 */
export function renewEmbeddedSession(): Promise<EmbeddedRenewalOutcome> {
  if (!renewalInFlight) {
    renewalInFlight = runRenewer().finally(() => {
      renewalInFlight = null;
    });
  }
  return renewalInFlight;
}

async function runRenewer(): Promise<EmbeddedRenewalOutcome> {
  // The caller stores this flight first: a renewer that asked for a renewal at once (a request
  // without the `bearer` option, see EmbeddedRenewer) would otherwise start another one, which
  // would start another, without end. It joins this one, and fails at the time limit.
  await null;
  const renewer = registeredRenewer;
  if (!renewer) return 'unavailable';

  let renewal: EmbeddedRenewal | null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    renewal = await Promise.race([
      renewer(),
      new Promise<null>((resolve) => {
        timer = setTimeout(() => resolve(null), EMBEDDED_RENEWAL_TIMEOUT_MS);
      }),
    ]);
  } catch {
    return 'unavailable';
  } finally {
    clearTimeout(timer);
  }
  if (renewal === null) return 'unavailable'; // too late: whatever it answers now is ignored

  switch (renewal?.outcome) {
    case 'renewed': {
      const { accessToken, expiresIn } = renewal;
      if (typeof accessToken !== 'string' || !accessToken || !Number.isFinite(expiresIn) || expiresIn <= 0) {
        return 'unavailable';
      }
      embeddedBearer = { token: accessToken, deadline: performance.now() + expiresIn * 1000 };
      return 'renewed';
    }
    case 'refused':
      clearEmbeddedBearer();
      return 'refused';
    default:
      return 'unavailable';
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// "Session lost"
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Why the embedded session ended:
 * - `renewal_refused`: a renewal the API client asked for was refused (the renewer has already
 *   seen the exchange's answer and can tell which one);
 * - `request_refused`: the API answered 401 to a request sent again after a renewal.
 */
export type EmbeddedSessionLostReason = 'renewal_refused' | 'request_refused';

export type EmbeddedSessionLostListener = (reason: EmbeddedSessionLostReason) => void;

const sessionLostListeners = new Set<EmbeddedSessionLostListener>();

/**
 * Calls `listener` each time the embedded session ends ({@link endEmbeddedSession}), with the
 * reason. Returns the function that unsubscribes it. Used by the embedded gate, which then stops
 * showing the app and shows why; nothing navigates.
 */
export function onEmbeddedSessionLost(listener: EmbeddedSessionLostListener): () => void {
  sessionLostListeners.add(listener);
  return () => {
    sessionLostListeners.delete(listener);
  };
}

/**
 * Ends the embedded session: clears the bearer and tells every subscriber, with `reason`. The API
 * client calls it where a standalone session would sign out (its handleAuthError). A listener
 * that throws is reported on the console and does not stop the others.
 */
export function endEmbeddedSession(reason: EmbeddedSessionLostReason): void {
  clearEmbeddedBearer();
  for (const listener of [...sessionLostListeners]) {
    try {
      listener(reason);
    } catch (error) {
      console.error('An embedded session listener failed:', error);
    }
  }
}

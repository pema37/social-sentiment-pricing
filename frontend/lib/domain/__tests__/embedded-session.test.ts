// frontend/lib/domain/__tests__/embedded-session.test.ts

/**
 * lib/domain/embedded-session.ts: the pure rules of the embedded sign-in (BUG-902's frontend
 * half, design R9 4.4 and 4.5):
 *
 * - exchangeVerdict: every row of the table in 4.4 (the exchange's answer -> the gate's state);
 * - installVerdict: the answers of the install start (4.4.1);
 * - renewalOf: what the renewer reports to lib/auth/embedded-session.ts;
 * - embeddedSessionReducer: how the hook's state moves;
 * - the texts, the "Try again" action of each state, and the time limits.
 */

import { describe, it, expect } from 'vitest';
import {
  APP_BRIDGE_FIRST_POLL_MS,
  APP_BRIDGE_MAX_POLL_MS,
  APP_BRIDGE_WAIT_MS,
  EMBEDDED_SESSION_STATUSES,
  SIGN_IN_CALL_TIMEOUT_MS,
  ID_TOKEN_TIMEOUT_MS,
  MAX_EXCHANGE_ATTEMPTS,
  bannerOf,
  embeddedSessionMessage,
  embeddedSessionReducer,
  exchangeVerdict,
  initialEmbeddedSessionState,
  installVerdict,
  isSessionSettled,
  nextAppBridgePoll,
  renewalOf,
  retryActionOf,
  signsInAgain,
  startsInstallAutomatically,
  type EmbeddedSessionEvent,
  type EmbeddedSessionState,
  type ExchangeVerdict,
  type FinalExchangeVerdict,
  type LinkedShopSession,
  type ShopifyAttempt,
} from '../embedded-session';

const INTEGRATION_ID = '0b9f3c1e-5d2a-4f6b-9c8d-7e6f5a4b3c2d';
const CLAIM_ID = '11111111-2222-4333-8444-555555555555';

const BODY = {
  access_token: 'app-jwt',
  token_type: 'bearer',
  expires_in: 300,
  shop: 'cool-store.myshopify.com',
  integration_id: INTEGRATION_ID,
  integration_status: 'active',
  needs_reconnect: false,
  claim_integration_id: null,
};

function answered(body: unknown): ShopifyAttempt {
  return { kind: 'answered', body };
}

function refused(status: number, errorCode: string | null = null, claimIntegrationId?: unknown): ShopifyAttempt {
  return { kind: 'refused', status, errorCode, claimIntegrationId };
}

/** The verdict of a first attempt that is not a retry. */
function finalVerdict(attempt: ShopifyAttempt, attemptNumber = 1): FinalExchangeVerdict {
  const verdict = exchangeVerdict(attempt, attemptNumber);
  if (verdict.kind === 'try_again_with_a_new_id_token') throw new Error('unexpected retry');
  return verdict;
}

function notSignedIn(status: string, renewal: 'refused' | 'unavailable', claimIntegrationId: string | null = null): ExchangeVerdict {
  return { kind: 'not_signed_in', status, renewal, claimIntegrationId } as ExchangeVerdict;
}

// ─────────────────────────────────────────────────────────────────────────────
// exchangeVerdict: the table of 4.4
// ─────────────────────────────────────────────────────────────────────────────

describe('exchangeVerdict: 200', () => {
  it('signs in: the grant for the session module, the linked shop for the state', () => {
    expect(exchangeVerdict(answered(BODY), 1)).toEqual({
      kind: 'signed_in',
      grant: { accessToken: 'app-jwt', expiresIn: 300 },
      session: {
        shop: 'cool-store.myshopify.com',
        integrationId: INTEGRATION_ID,
        integrationStatus: 'active',
        needsReconnect: false,
        claimIntegrationId: null,
      },
    });
  });

  it('keeps the session apart from the token: the state never holds the app JWT', () => {
    const verdict = finalVerdict(answered(BODY));
    expect(verdict.kind).toBe('signed_in');
    if (verdict.kind !== 'signed_in') return;
    expect(JSON.stringify(verdict.session)).not.toContain('app-jwt');
  });

  it('carries needs_reconnect and a claim id', () => {
    const reconnect = finalVerdict(answered({ ...BODY, needs_reconnect: true, integration_status: 'error' }));
    expect(reconnect).toMatchObject({ kind: 'signed_in', session: { needsReconnect: true, integrationStatus: 'error', claimIntegrationId: null } });

    const claim = finalVerdict(answered({ ...BODY, claim_integration_id: CLAIM_ID }));
    expect(claim).toMatchObject({ kind: 'signed_in', session: { needsReconnect: false, claimIntegrationId: CLAIM_ID } });

    const both = finalVerdict(answered({ ...BODY, needs_reconnect: true, claim_integration_id: CLAIM_ID }));
    expect(both).toMatchObject({ kind: 'signed_in', session: { needsReconnect: true, claimIntegrationId: CLAIM_ID } });
  });

  it('writes the shop in lower case', () => {
    expect(finalVerdict(answered({ ...BODY, shop: 'Cool-Store.MyShopify.com' }))).toMatchObject({
      session: { shop: 'cool-store.myshopify.com' },
    });
  });

  it('drops a claim id that is not a UUID, and keeps the session', () => {
    for (const claim of ['../../users/me', '', 'not-a-uuid', 42, {}, `${CLAIM_ID}/x`]) {
      expect(finalVerdict(answered({ ...BODY, claim_integration_id: claim }))).toMatchObject({
        kind: 'signed_in',
        session: { claimIntegrationId: null },
      });
    }
  });

  it('is an error (the session is kept for now) for a body it cannot use', () => {
    const unusable: unknown[] = [
      null,
      'app-jwt',
      [BODY],
      { ...BODY, access_token: '' },
      { ...BODY, access_token: 42 },
      { ...BODY, access_token: undefined },
      { ...BODY, expires_in: 0 },
      { ...BODY, expires_in: -5 },
      { ...BODY, expires_in: Number.NaN },
      { ...BODY, expires_in: Number.POSITIVE_INFINITY },
      { ...BODY, expires_in: '300' },
      { ...BODY, shop: 'evil.example.com' },
      { ...BODY, shop: 'cool-store.myshopify.com.evil.example.com' },
      { ...BODY, shop: undefined },
      { ...BODY, integration_id: '' },
      { ...BODY, integration_id: 7 },
      { ...BODY, integration_status: 'archived' },
      { ...BODY, needs_reconnect: 'false' },
      { ...BODY, needs_reconnect: undefined },
    ];
    for (const body of unusable) {
      expect(exchangeVerdict(answered(body), 1)).toEqual(notSignedIn('error', 'unavailable'));
    }
  });
});

describe('exchangeVerdict: 401', () => {
  it('asks once more with a new ID token, then refuses the session', () => {
    expect(MAX_EXCHANGE_ATTEMPTS).toBe(2);
    expect(exchangeVerdict(refused(401, 'SHOPIFY_SESSION_INVALID'), 1)).toEqual({ kind: 'try_again_with_a_new_id_token' });
    expect(exchangeVerdict(refused(401, 'SHOPIFY_SESSION_INVALID'), 2)).toEqual(notSignedIn('session_refused', 'refused'));
  });

  it('reads any 401 so, with or without its code', () => {
    expect(exchangeVerdict(refused(401), 1)).toEqual({ kind: 'try_again_with_a_new_id_token' });
    expect(exchangeVerdict(refused(401), 2)).toEqual(notSignedIn('session_refused', 'refused'));
    expect(exchangeVerdict(refused(401, 'SOMETHING_ELSE'), 3)).toEqual(notSignedIn('session_refused', 'refused'));
  });
});

describe('exchangeVerdict: 409, 403, 503, 429 and the rest', () => {
  it('409 SHOP_NOT_LINKED without a claim id: needs_install', () => {
    expect(exchangeVerdict(refused(409, 'SHOP_NOT_LINKED', null), 1)).toEqual(notSignedIn('needs_install', 'refused'));
    expect(exchangeVerdict(refused(409, 'SHOP_NOT_LINKED', undefined), 1)).toEqual(notSignedIn('needs_install', 'refused'));
  });

  it('409 SHOP_NOT_LINKED with a claim id: needs_account, with the id', () => {
    expect(exchangeVerdict(refused(409, 'SHOP_NOT_LINKED', CLAIM_ID), 1)).toEqual(
      notSignedIn('needs_account', 'refused', CLAIM_ID)
    );
    expect(exchangeVerdict(refused(409, 'SHOP_NOT_LINKED', CLAIM_ID.toUpperCase()), 2)).toEqual(
      notSignedIn('needs_account', 'refused', CLAIM_ID.toUpperCase())
    );
  });

  it('409 SHOP_NOT_LINKED with a claim id that is not a UUID: an error, and no automatic install', () => {
    for (const claim of ['', '../x', 'abc', 42, {}, [CLAIM_ID]]) {
      expect(exchangeVerdict(refused(409, 'SHOP_NOT_LINKED', claim), 1)).toEqual(notSignedIn('error', 'refused'));
    }
  });

  it('409 SHOP_LINK_AMBIGUOUS: ambiguous', () => {
    expect(exchangeVerdict(refused(409, 'SHOP_LINK_AMBIGUOUS'), 1)).toEqual(notSignedIn('ambiguous', 'refused'));
  });

  it('403 ACCOUNT_INACTIVE: inactive', () => {
    expect(exchangeVerdict(refused(403, 'ACCOUNT_INACTIVE'), 1)).toEqual(notSignedIn('inactive', 'refused'));
  });

  it('403 ADMIN_ACCOUNT: admin_account', () => {
    expect(exchangeVerdict(refused(403, 'ADMIN_ACCOUNT'), 1)).toEqual(notSignedIn('admin_account', 'refused'));
  });

  it('503 SHOPIFY_SESSION_UNAVAILABLE: unavailable', () => {
    expect(exchangeVerdict(refused(503, 'SHOPIFY_SESSION_UNAVAILABLE'), 1)).toEqual(notSignedIn('unavailable', 'unavailable'));
  });

  it('429, with or without a code: rate_limited', () => {
    expect(exchangeVerdict(refused(429), 1)).toEqual(notSignedIn('rate_limited', 'unavailable'));
    expect(exchangeVerdict(refused(429, 'RATE_LIMITED'), 2)).toEqual(notSignedIn('rate_limited', 'unavailable'));
  });

  it('a code on the wrong status, an unknown code, a 5xx, the network: error', () => {
    const others: ShopifyAttempt[] = [
      refused(409),
      refused(409, 'SOMETHING_NEW'),
      refused(409, 'ACCOUNT_INACTIVE'),
      refused(409, 'ADMIN_ACCOUNT'),
      refused(403),
      refused(403, 'SHOP_NOT_LINKED'),
      refused(503),
      refused(500, 'SHOPIFY_SESSION_UNAVAILABLE'),
      refused(500),
      refused(502),
      refused(400, 'SHOP_NOT_LINKED'),
      refused(404),
      { kind: 'no_answer' },
    ];
    for (const attempt of others) {
      expect(exchangeVerdict(attempt, 1)).toEqual(notSignedIn('error', 'unavailable'));
    }
  });

  it('App Bridge missing, or no ID token in time: bridge_unavailable', () => {
    expect(exchangeVerdict({ kind: 'bridge_unavailable' }, 1)).toEqual(notSignedIn('bridge_unavailable', 'unavailable'));
    expect(exchangeVerdict({ kind: 'bridge_unavailable' }, 2)).toEqual(notSignedIn('bridge_unavailable', 'unavailable'));
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// renewalOf
// ─────────────────────────────────────────────────────────────────────────────

describe('renewalOf', () => {
  it('reports the grant of a 200 and nothing else', () => {
    expect(renewalOf(finalVerdict(answered(BODY)))).toEqual({ outcome: 'renewed', accessToken: 'app-jwt', expiresIn: 300 });
  });

  it('refused: the shop has no session (a second 401, not linked, ambiguous, inactive)', () => {
    expect(renewalOf(finalVerdict(refused(401), 2))).toEqual({ outcome: 'refused' });
    expect(renewalOf(finalVerdict(refused(409, 'SHOP_NOT_LINKED', null)))).toEqual({ outcome: 'refused' });
    expect(renewalOf(finalVerdict(refused(409, 'SHOP_NOT_LINKED', CLAIM_ID)))).toEqual({ outcome: 'refused' });
    expect(renewalOf(finalVerdict(refused(409, 'SHOP_LINK_AMBIGUOUS')))).toEqual({ outcome: 'refused' });
    expect(renewalOf(finalVerdict(refused(403, 'ACCOUNT_INACTIVE')))).toEqual({ outcome: 'refused' });
  });

  it('unavailable: not now (App Bridge, the network, a 5xx, a 429, a 503)', () => {
    expect(renewalOf(finalVerdict({ kind: 'bridge_unavailable' }))).toEqual({ outcome: 'unavailable' });
    expect(renewalOf(finalVerdict({ kind: 'no_answer' }))).toEqual({ outcome: 'unavailable' });
    expect(renewalOf(finalVerdict(refused(500)))).toEqual({ outcome: 'unavailable' });
    expect(renewalOf(finalVerdict(refused(429)))).toEqual({ outcome: 'unavailable' });
    expect(renewalOf(finalVerdict(refused(503, 'SHOPIFY_SESSION_UNAVAILABLE')))).toEqual({ outcome: 'unavailable' });
    expect(renewalOf(finalVerdict(answered({})))).toEqual({ outcome: 'unavailable' });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// installVerdict (4.4.1)
// ─────────────────────────────────────────────────────────────────────────────

describe('installVerdict', () => {
  const AUTHORIZE = 'https://admin.shopify.com/store/cool-store/oauth/authorize?client_id=abc&scope=read_products';

  it('opens the authorize page of the Shopify admin, as checked', () => {
    expect(installVerdict(answered({ authorization_url: AUTHORIZE }))).toEqual({ kind: 'open', url: AUTHORIZE });
  });

  it('opens nothing that is not that page', () => {
    const others: unknown[] = [
      { authorization_url: 'https://evil.example.com/store/cool-store/oauth/authorize' },
      { authorization_url: 'https://admin.shopify.com.evil.example.com/store/x/oauth/authorize' },
      { authorization_url: 'http://admin.shopify.com/store/cool-store/oauth/authorize' },
      { authorization_url: 'https://admin.shopify.com/store/cool-store/settings' },
      { authorization_url: 'javascript:alert(1)' },
      { authorization_url: '' },
      { authorization_url: 42 },
      {},
      null,
      AUTHORIZE,
    ];
    for (const body of others) {
      expect(installVerdict(answered(body))).toEqual({ kind: 'failed', status: 'error' });
    }
  });

  it('409 SHOPIFY_CONNECT_JUST_FAILED: connect_failed (a button that sends retry=1)', () => {
    expect(installVerdict(refused(409, 'SHOPIFY_CONNECT_JUST_FAILED'))).toEqual({ kind: 'failed', status: 'connect_failed' });
  });

  it("the ID token's refusals, the rate limit and the rest", () => {
    expect(installVerdict(refused(401, 'SHOPIFY_SESSION_INVALID'))).toEqual({ kind: 'failed', status: 'session_refused' });
    expect(installVerdict(refused(401))).toEqual({ kind: 'failed', status: 'session_refused' });
    expect(installVerdict(refused(503, 'SHOPIFY_SESSION_UNAVAILABLE'))).toEqual({ kind: 'failed', status: 'unavailable' });
    expect(installVerdict(refused(429))).toEqual({ kind: 'failed', status: 'rate_limited' });
    expect(installVerdict({ kind: 'bridge_unavailable' })).toEqual({ kind: 'failed', status: 'bridge_unavailable' });
    for (const attempt of [refused(409), refused(400), refused(500), refused(503), { kind: 'no_answer' } as const]) {
      expect(installVerdict(attempt)).toEqual({ kind: 'failed', status: 'error' });
    }
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// embeddedSessionReducer
// ─────────────────────────────────────────────────────────────────────────────

const LINKED: LinkedShopSession = {
  shop: 'cool-store.myshopify.com',
  integrationId: INTEGRATION_ID,
  integrationStatus: 'active',
  needsReconnect: false,
  claimIntegrationId: null,
};

const SIGNED_IN: FinalExchangeVerdict = { kind: 'signed_in', grant: { accessToken: 'app-jwt', expiresIn: 300 }, session: LINKED };

/** 409 SHOP_NOT_LINKED without a claim id. */
const NOT_LINKED = notSignedIn('needs_install', 'refused') as FinalExchangeVerdict;

function run(events: EmbeddedSessionEvent[], from: EmbeddedSessionState = initialEmbeddedSessionState()): EmbeddedSessionState {
  return events.reduce(embeddedSessionReducer, from);
}

function readyState(): EmbeddedSessionState {
  return run([{ type: 'connecting' }, { type: 'exchange_verdict', verdict: SIGNED_IN }, { type: 'signed_in' }]);
}

describe('embeddedSessionReducer', () => {
  it('starts connecting, with nothing known', () => {
    expect(initialEmbeddedSessionState()).toEqual({
      status: 'connecting',
      shop: null,
      session: null,
      claimIntegrationId: null,
      install: { phase: 'idle', failure: null },
      relinked: false,
    });
  });

  it('takes a shop hint only while no shop is known, and only a shop host', () => {
    const hinted = run([{ type: 'shop_hint', shop: 'Hint.myshopify.com' }]);
    expect(hinted.shop).toBe('hint.myshopify.com');
    expect(run([{ type: 'shop_hint', shop: 'other.myshopify.com' }], hinted).shop).toBe('hint.myshopify.com');
    expect(run([{ type: 'shop_hint', shop: 'evil.example.com' }]).shop).toBeNull();
    expect(run([{ type: 'shop_hint', shop: null }]).shop).toBeNull();
  });

  it('becomes ready only when the sign-in ends (the account read), not at the 200 itself', () => {
    const answered200 = run([{ type: 'connecting' }, { type: 'exchange_verdict', verdict: SIGNED_IN }]);
    expect(answered200.status).toBe('connecting');
    expect(answered200.session).toEqual(LINKED);
    expect(answered200.shop).toBe('cool-store.myshopify.com');

    const ready = run([{ type: 'signed_in' }], answered200);
    expect(ready.status).toBe('ready');
    expect(ready.session).toEqual(LINKED);
  });

  it('the shop of the 200 wins over a hint', () => {
    const state = run([
      { type: 'shop_hint', shop: 'hint.myshopify.com' },
      { type: 'exchange_verdict', verdict: SIGNED_IN },
    ]);
    expect(state.shop).toBe('cool-store.myshopify.com');
  });

  it('is an error when the sign-in "ends" without a 200 of its own', () => {
    expect(run([{ type: 'connecting' }, { type: 'signed_in' }]).status).toBe('error');
    expect(run([{ type: 'connecting' }, { type: 'sign_in_failed' }]).status).toBe('error');
  });

  it('sign_in_failed keeps the state a verdict already set', () => {
    const state = run([
      { type: 'connecting' },
      { type: 'exchange_verdict', verdict: notSignedIn('rate_limited', 'unavailable') as FinalExchangeVerdict },
      { type: 'sign_in_failed' },
    ]);
    expect(state.status).toBe('rate_limited');
  });

  it('a refusal while connecting sets its state and its claim id', () => {
    const state = run([
      { type: 'connecting' },
      { type: 'exchange_verdict', verdict: notSignedIn('needs_account', 'refused', CLAIM_ID) as FinalExchangeVerdict },
    ]);
    expect(state).toMatchObject({ status: 'needs_account', claimIntegrationId: CLAIM_ID, session: null });
  });

  it('a renewal that is only "not now" keeps a ready app (the bearer is used until its deadline)', () => {
    for (const status of ['bridge_unavailable', 'unavailable', 'rate_limited', 'error']) {
      const state = run([{ type: 'exchange_verdict', verdict: notSignedIn(status, 'unavailable') as FinalExchangeVerdict }], readyState());
      expect(state.status).toBe('ready');
      expect(state.session).toEqual(LINKED);
    }
  });

  it('a refused renewal ends a ready app with its state', () => {
    // SHOP_NOT_LINKED without a claim id ends it as needs_connect, not needs_install: see below.
    for (const [status, claim] of [
      ['needs_account', CLAIM_ID],
      ['ambiguous', null],
      ['inactive', null],
      ['admin_account', null],
      ['session_refused', null],
    ] as const) {
      const state = run(
        [{ type: 'exchange_verdict', verdict: notSignedIn(status, 'refused', claim) as FinalExchangeVerdict }],
        readyState()
      );
      expect(state).toMatchObject({ status, session: null, claimIntegrationId: claim });
    }
  });

  it('SHOP_NOT_LINKED without a claim id ends a sign-in in needs_install: the automatic step of 4.4.1', () => {
    const state = run([{ type: 'connecting' }, { type: 'exchange_verdict', verdict: NOT_LINKED }]);
    expect(state).toMatchObject({
      status: 'needs_install',
      session: null,
      claimIntegrationId: null,
      install: { phase: 'idle', failure: null },
    });
    expect(startsInstallAutomatically(state)).toBe(true);
  });

  it('SHOP_NOT_LINKED without a claim id outside a sign-in: needs_connect, a button, never the automatic step (4.4.3)', () => {
    // A background renewal, or refresh(), of a working app: e.g. after Disconnect on the integrations page.
    const fromReady = run([{ type: 'exchange_verdict', verdict: NOT_LINKED }], readyState());
    expect(fromReady).toMatchObject({
      status: 'needs_connect',
      session: null,
      claimIntegrationId: null,
      install: { phase: 'idle', failure: null },
    });
    expect(startsInstallAutomatically(fromReady)).toBe(false);
    expect(retryActionOf(fromReady.status)).toBe('connect_store');
    expect(isSessionSettled(fromReady.status)).toBe(true);

    // A ready app whose Reconnect failed: the same.
    const reconnectFailed = run([{ type: 'install_started' }, { type: 'install_failed', status: 'rate_limited' }], readyState());
    expect(run([{ type: 'exchange_verdict', verdict: NOT_LINKED }], reconnectFailed)).toMatchObject({
      status: 'needs_connect',
      install: { phase: 'idle', failure: null },
    });

    // A renewal the API client asks for while a card shows instead of the app.
    const cards: EmbeddedSessionState[] = [
      ...(['bridge_unavailable', 'session_refused', 'unavailable', 'rate_limited', 'error', 'ambiguous', 'inactive', 'admin_account'] as const).map(
        (status) => run([{ type: 'connecting' }, { type: 'exchange_verdict', verdict: notSignedIn(status, 'refused') as FinalExchangeVerdict }])
      ),
      run([{ type: 'connecting' }, { type: 'exchange_verdict', verdict: notSignedIn('needs_account', 'refused', CLAIM_ID) as FinalExchangeVerdict }]),
      run([{ type: 'connecting' }, { type: 'exchange_verdict', verdict: NOT_LINKED }, { type: 'install_started' }, { type: 'install_failed', status: 'connect_failed' }]),
    ];
    for (const card of cards) {
      const state = run([{ type: 'exchange_verdict', verdict: NOT_LINKED }], card);
      expect(state).toMatchObject({ status: 'needs_connect', claimIntegrationId: null, session: null });
      expect(startsInstallAutomatically(state)).toBe(false);
    }
  });

  it('Connect from needs_connect starts the install (needs_install, starting); that is not an automatic step', () => {
    const notConnected = run([{ type: 'exchange_verdict', verdict: NOT_LINKED }], readyState());
    const starting = run([{ type: 'install_started' }], notConnected);
    expect(starting).toMatchObject({ status: 'needs_install', install: { phase: 'starting', failure: null } });
    expect(startsInstallAutomatically(starting)).toBe(false);

    const failed = run([{ type: 'install_failed', status: 'connect_failed' }], starting);
    expect(failed.status).toBe('connect_failed');
  });

  it('SHOP_NOT_LINKED again while the store is being connected changes nothing (no second start)', () => {
    const starting = run([{ type: 'connecting' }, { type: 'exchange_verdict', verdict: NOT_LINKED }, { type: 'install_started' }]);
    expect(embeddedSessionReducer(starting, { type: 'exchange_verdict', verdict: NOT_LINKED })).toBe(starting);

    const opened = run([{ type: 'install_opened' }], starting);
    expect(embeddedSessionReducer(opened, { type: 'exchange_verdict', verdict: NOT_LINKED })).toBe(opened);
    expect(startsInstallAutomatically(opened)).toBe(false);
  });

  it('startsInstallAutomatically: only needs_install with an install not started', () => {
    const base = initialEmbeddedSessionState();
    for (const status of EMBEDDED_SESSION_STATUSES) {
      for (const phase of ['idle', 'starting', 'opened', 'failed'] as const) {
        const state: EmbeddedSessionState = { ...base, status, install: { phase, failure: null } };
        expect(startsInstallAutomatically(state)).toBe(status === 'needs_install' && phase === 'idle');
      }
    }
  });

  it('a later 200 while ready updates the linked session (a claim id or needs_reconnect appears or goes)', () => {
    const updated = run(
      [{ type: 'exchange_verdict', verdict: { ...SIGNED_IN, session: { ...LINKED, needsReconnect: true, claimIntegrationId: CLAIM_ID } } }],
      readyState()
    );
    expect(updated.status).toBe('ready');
    expect(updated.session).toMatchObject({ needsReconnect: true, claimIntegrationId: CLAIM_ID });
  });

  it('a 200 that names another integration takes a ready app down, and asks for a new sign-in', () => {
    const relinked: LinkedShopSession = { ...LINKED, integrationId: CLAIM_ID };
    const verdict: FinalExchangeVerdict = { ...SIGNED_IN, session: relinked };
    const state = run([{ type: 'exchange_verdict', verdict }], readyState());

    expect(state).toMatchObject({ status: 'connecting', session: relinked, relinked: true });
    expect(signsInAgain(state)).toBe(true);
    // Another renewal before the hook has signed in again asks for nothing more.
    expect(run([{ type: 'exchange_verdict', verdict }], state)).toEqual(state);

    // The hook's sign-in ends it, whatever the sign-in ends with.
    const signingIn = run([{ type: 'connecting' }], state);
    expect(signingIn).toMatchObject({ status: 'connecting', session: null, relinked: false });
    const ready = run([{ type: 'exchange_verdict', verdict }, { type: 'signed_in' }], signingIn);
    expect(ready).toMatchObject({ status: 'ready', session: relinked, relinked: false });
    expect(signsInAgain(ready)).toBe(false);
  });

  it('signs in again for nothing else: a sign-in, a card, or the same integration', () => {
    const verdict: FinalExchangeVerdict = { ...SIGNED_IN, session: { ...LINKED, integrationId: CLAIM_ID } };
    const connecting = run([{ type: 'connecting' }, { type: 'exchange_verdict', verdict: SIGNED_IN }]);
    const card = run([{ type: 'sign_in_failed' }], connecting);

    for (const state of [
      run([{ type: 'exchange_verdict', verdict }], connecting), // two exchanges of one sign-in
      run([{ type: 'exchange_verdict', verdict }], card),
      run([{ type: 'exchange_verdict', verdict: SIGNED_IN }], readyState()),
      readyState(),
      initialEmbeddedSessionState(),
    ]) {
      expect(state.relinked).toBe(false);
      expect(signsInAgain(state)).toBe(false);
    }
    expect(card.status).toBe('error');
  });

  it('"session lost" ends a ready app as session_refused, and changes nothing else', () => {
    const lost = run([{ type: 'session_lost', reason: 'request_refused' }], readyState());
    expect(lost).toMatchObject({ status: 'session_refused', session: null });

    const lostAgain = run([{ type: 'session_lost', reason: 'renewal_refused' }], readyState());
    expect(lostAgain.status).toBe('session_refused');

    const install = run([
      { type: 'connecting' },
      { type: 'exchange_verdict', verdict: notSignedIn('needs_install', 'refused') as FinalExchangeVerdict },
      { type: 'session_lost', reason: 'renewal_refused' },
    ]);
    expect(install.status).toBe('needs_install');
  });

  it('connecting again (Try again) forgets the last state', () => {
    const failed = run([
      { type: 'connecting' },
      { type: 'exchange_verdict', verdict: notSignedIn('needs_account', 'refused', CLAIM_ID) as FinalExchangeVerdict },
      { type: 'install_failed', status: 'connect_failed' },
    ]);
    const again = run([{ type: 'connecting' }], failed);
    expect(again).toMatchObject({ status: 'connecting', claimIntegrationId: null, session: null, install: { phase: 'idle', failure: null } });
  });

  it('the automatic install: starting, then opened, or failed with its state', () => {
    const notLinked = run([
      { type: 'connecting' },
      { type: 'exchange_verdict', verdict: notSignedIn('needs_install', 'refused') as FinalExchangeVerdict },
    ]);
    const starting = run([{ type: 'install_started' }], notLinked);
    expect(starting).toMatchObject({ status: 'needs_install', install: { phase: 'starting', failure: null } });

    expect(run([{ type: 'install_opened' }], starting)).toMatchObject({ status: 'needs_install', install: { phase: 'opened' } });

    const failed = run([{ type: 'install_failed', status: 'connect_failed' }], starting);
    expect(failed).toMatchObject({ status: 'connect_failed', install: { phase: 'failed', failure: 'connect_failed' } });

    const retried = run([{ type: 'install_started' }], failed);
    expect(retried).toMatchObject({ status: 'needs_install', install: { phase: 'starting', failure: null } });
  });

  it('a reconnect from a ready app keeps the app: the install has its own phase', () => {
    const starting = run([{ type: 'install_started' }], readyState());
    expect(starting).toMatchObject({ status: 'ready', install: { phase: 'starting' } });

    const failed = run([{ type: 'install_failed', status: 'rate_limited' }], starting);
    expect(failed).toMatchObject({ status: 'ready', install: { phase: 'failed', failure: 'rate_limited' } });
    expect(failed.session).toEqual(LINKED);
  });

  it('returns the same state for an event that changes nothing', () => {
    const ready = readyState();
    expect(embeddedSessionReducer(ready, { type: 'shop_hint', shop: 'other.myshopify.com' })).toBe(ready);
    expect(embeddedSessionReducer(ready, { type: 'sign_in_failed' })).toBe(ready);
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// Texts and actions
// ─────────────────────────────────────────────────────────────────────────────

describe('embeddedSessionMessage, retryActionOf, bannerOf, isSessionSettled', () => {
  it('has a fixed text for every state but ready', () => {
    for (const status of EMBEDDED_SESSION_STATUSES) {
      const message = embeddedSessionMessage(status);
      if (status === 'ready') expect(message).toBeNull();
      else expect(message && message.length > 10).toBe(true);
    }
  });

  it('asks to wait a minute on a 429 (Retry-After cannot be read across origins)', () => {
    expect(embeddedSessionMessage('rate_limited')).toMatch(/wait a minute/i);
  });

  it('says that a store which is no longer linked waits for a click, unlike the automatic step', () => {
    expect(embeddedSessionMessage('needs_connect')).toMatch(/no longer connected/i);
    expect(embeddedSessionMessage('needs_connect')).not.toBe(embeddedSessionMessage('needs_install'));
  });

  it('names support where trying again cannot help', () => {
    expect(embeddedSessionMessage('ambiguous')).toMatch(/support/i);
    expect(embeddedSessionMessage('inactive')).toMatch(/support/i);
    expect(embeddedSessionMessage('bridge_unavailable')).toMatch(/block/i);
  });

  it('says why an administrator account does not open here, and what to do', () => {
    const message = embeddedSessionMessage('admin_account') ?? '';
    expect(message).toMatch(/administrator accounts cannot be used inside Shopify/i);
    expect(message).toMatch(/everyone who can open this store's admin/i);
    expect(message).toMatch(/disconnect the store in that account.*link another account/i);
    // Still signed in there, the link was offered to the administrator's account again (2026-12-31)
    expect(message).toMatch(/sign out of ActualPrice in this browser, then open the app here again/i);
  });

  it('offers "Try again" as a new sign-in, or as connecting the store with retry=1', () => {
    const expected: Record<string, string | null> = {
      connecting: null,
      ready: null,
      needs_install: null,
      needs_account: null,
      ambiguous: null,
      inactive: null,
      admin_account: null,
      connect_failed: 'connect_store',
      needs_connect: 'connect_store',
      bridge_unavailable: 'sign_in',
      session_refused: 'sign_in',
      unavailable: 'sign_in',
      rate_limited: 'sign_in',
      error: 'sign_in',
    };
    expect(Object.keys(expected).sort()).toEqual([...EMBEDDED_SESSION_STATUSES].sort());
    for (const status of EMBEDDED_SESSION_STATUSES) {
      expect(retryActionOf(status)).toBe(expected[status]);
    }
  });

  it('shows the claim banner before the reconnect banner', () => {
    expect(bannerOf(null)).toBeNull();
    expect(bannerOf(LINKED)).toBeNull();
    expect(bannerOf({ ...LINKED, needsReconnect: true })).toBe('reconnect');
    expect(bannerOf({ ...LINKED, claimIntegrationId: CLAIM_ID })).toBe('claim');
    expect(bannerOf({ ...LINKED, needsReconnect: true, claimIntegrationId: CLAIM_ID })).toBe('claim');
  });

  it('is settled in every state but connecting and needs_install', () => {
    for (const status of EMBEDDED_SESSION_STATUSES) {
      expect(isSessionSettled(status)).toBe(status !== 'connecting' && status !== 'needs_install');
    }
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// Timing
// ─────────────────────────────────────────────────────────────────────────────

describe('the time limits', () => {
  it('waits up to 10 s for App Bridge and 10 s for an ID token, polling from 50 ms up to 500 ms', () => {
    expect(APP_BRIDGE_WAIT_MS).toBe(10_000);
    expect(ID_TOKEN_TIMEOUT_MS).toBe(10_000);
    expect(APP_BRIDGE_FIRST_POLL_MS).toBe(50);
    expect(APP_BRIDGE_MAX_POLL_MS).toBe(500);
    expect([50, 100, 200, 400, 500].map(nextAppBridgePoll)).toEqual([100, 200, 400, 500, 500]);
  });

  it('gives the install start and the account read 30 s each', () => {
    expect(SIGN_IN_CALL_TIMEOUT_MS).toBe(30_000);
  });
});

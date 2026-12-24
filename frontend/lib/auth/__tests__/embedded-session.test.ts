// frontend/lib/auth/__tests__/embedded-session.test.ts

/**
 * The embedded session (lib/auth/embedded-session.ts): the state a document framed in the
 * Shopify admin keeps in memory, and nothing else (design R9 4.5, 4.6; BUG-902's frontend half).
 *
 * - The session mode is set once per document; a second, different value is refused.
 * - The embedded bearer is the app JWT of POST /api/v1/auth/shopify/session, with a deadline
 *   counted on performance.now() from the answer's expires_in. It is renewed when it is missing
 *   or has 30 seconds or less left. It is never written to storage, a cookie, the URL or window.
 * - The renewer (App Bridge idToken() and the exchange) is registered by its owner; a renewal is
 *   one flight shared by every caller.
 * - "Session lost" is reported to subscribers by endEmbeddedSession(), which the API client calls.
 *
 * Every test starts from a fresh module: the mode is set once per document, so each test is
 * one document.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import type { EmbeddedRenewal } from '@/lib/auth/embedded-session';

type SessionModule = typeof import('@/lib/auth/embedded-session');

let session: SessionModule;
let now = 1_000_000;

beforeEach(async () => {
  vi.resetModules();
  now = 1_000_000;
  vi.spyOn(performance, 'now').mockImplementation(() => now);
  session = await import('@/lib/auth/embedded-session');
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  sessionStorage.clear();
});

/** A renewer that answers `renewal` and counts its calls. */
function fakeRenewer(renewal: EmbeddedRenewal) {
  return vi.fn(async () => renewal);
}

/** A renewer whose answer the test gives later, with `answer`. */
function pendingRenewer() {
  let answer: (renewal: EmbeddedRenewal) => void = () => {};
  const renewer = vi.fn(
    () =>
      new Promise<EmbeddedRenewal>((resolve) => {
        answer = resolve;
      })
  );
  return { renewer, answer: (renewal: EmbeddedRenewal) => answer(renewal) };
}

describe('the session mode', () => {
  it('is standalone until it is set, and embedded once set so', () => {
    expect(session.getSessionMode()).toBe('standalone');
    expect(session.isEmbeddedSession()).toBe(false);

    session.setSessionMode('embedded');

    expect(session.getSessionMode()).toBe('embedded');
    expect(session.isEmbeddedSession()).toBe(true);
  });

  it('takes the same value again (a remount under Strict Mode)', () => {
    session.setSessionMode('embedded');
    expect(() => session.setSessionMode('embedded')).not.toThrow();
    expect(session.getSessionMode()).toBe('embedded');
  });

  it.each([
    ['embedded', 'standalone'],
    ['standalone', 'embedded'],
  ] as const)('refuses %s then %s: one document cannot change mode', (first, second) => {
    session.setSessionMode(first);

    expect(() => session.setSessionMode(second)).toThrow(/already/i);
    expect(session.getSessionMode()).toBe(first);
  });
});

describe('the embedded bearer and its deadline', () => {
  it('holds nothing at first, and then needs a renewal', () => {
    expect(session.getEmbeddedBearer()).toBeNull();
    expect(session.embeddedBearerNeedsRenewal()).toBe(true);
    expect(session.hasUnexpiredEmbeddedBearer()).toBe(false);
  });

  it('holds the app JWT of a renewal, with a deadline of expires_in seconds on the monotonic clock', async () => {
    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 }));

    await expect(session.renewEmbeddedSession()).resolves.toBe('renewed');

    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
    expect(session.hasUnexpiredEmbeddedBearer()).toBe(true);
    expect(session.embeddedBearerNeedsRenewal()).toBe(false);

    now += 269_999; // 30.001 s left
    expect(session.embeddedBearerNeedsRenewal()).toBe(false);
    now += 1; // 30 s left
    expect(session.embeddedBearerNeedsRenewal()).toBe(true);
    expect(session.hasUnexpiredEmbeddedBearer()).toBe(true);
    now += 30_000; // the deadline
    expect(session.hasUnexpiredEmbeddedBearer()).toBe(false);
    // Held until it is replaced or cleared: the API client decides what to do with it.
    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
  });

  it('does not read the wall clock: a jump of Date.now() changes nothing', async () => {
    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 }));
    await session.renewEmbeddedSession();

    vi.spyOn(Date, 'now').mockReturnValue(Date.UTC(2031, 0, 1));

    expect(session.embeddedBearerNeedsRenewal()).toBe(false);
    expect(session.hasUnexpiredEmbeddedBearer()).toBe(true);
  });

  it('clearEmbeddedBearer forgets it', async () => {
    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 }));
    await session.renewEmbeddedSession();

    session.clearEmbeddedBearer();

    expect(session.getEmbeddedBearer()).toBeNull();
    expect(session.embeddedBearerNeedsRenewal()).toBe(true);
  });

  it('is never written to web storage, a cookie, the URL or window', async () => {
    const token = 'app-jwt-that-must-stay-in-memory';
    session.setSessionMode('embedded');
    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'renewed', accessToken: token, expiresIn: 300 }));
    const setItem = vi.spyOn(Storage.prototype, 'setItem');

    await session.renewEmbeddedSession();

    expect(session.getEmbeddedBearer()).toBe(token);
    expect(setItem).not.toHaveBeenCalled();
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
    expect(document.cookie).not.toContain(token);
    expect(window.location.href).not.toContain(token);
    const onWindow = Object.getOwnPropertyNames(window).filter((name) => {
      try {
        const value: unknown = (window as unknown as Record<string, unknown>)[name];
        return typeof value === 'string' && value.includes(token);
      } catch {
        return false;
      }
    });
    expect(onWindow).toEqual([]);
  });
});

describe('renewEmbeddedSession', () => {
  it('answers unavailable while no renewer is registered, and holds nothing', async () => {
    await expect(session.renewEmbeddedSession()).resolves.toBe('unavailable');
    expect(session.getEmbeddedBearer()).toBeNull();
  });

  it('is one flight: callers that ask while it runs share it, and a new one starts after it answered', async () => {
    const { renewer, answer } = pendingRenewer();
    session.registerEmbeddedRenewer(renewer);

    const first = session.renewEmbeddedSession();
    const second = session.renewEmbeddedSession();
    const third = session.renewEmbeddedSession();
    await vi.waitFor(() => expect(renewer).toHaveBeenCalledTimes(1)); // called one promise turn later
    answer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 });

    await expect(Promise.all([first, second, third])).resolves.toEqual(['renewed', 'renewed', 'renewed']);
    expect(renewer).toHaveBeenCalledTimes(1);

    const later = session.renewEmbeddedSession();
    await vi.waitFor(() => expect(renewer).toHaveBeenCalledTimes(2));
    answer({ outcome: 'renewed', accessToken: 'app-jwt-2', expiresIn: 300 });
    await expect(later).resolves.toBe('renewed');
    expect(renewer).toHaveBeenCalledTimes(2);
    expect(session.getEmbeddedBearer()).toBe('app-jwt-2');
  });

  it('a refused renewal clears the bearer and reports nobody (the API client reports the loss)', async () => {
    const lost = vi.fn();
    session.onEmbeddedSessionLost(lost);
    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 }));
    await session.renewEmbeddedSession();

    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'refused' }));
    await expect(session.renewEmbeddedSession()).resolves.toBe('refused');

    expect(session.getEmbeddedBearer()).toBeNull();
    expect(lost).not.toHaveBeenCalled();
  });

  it('an unavailable renewal keeps the bearer it had, until its deadline', async () => {
    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 }));
    await session.renewEmbeddedSession();
    now += 280_000;

    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'unavailable' }));
    await expect(session.renewEmbeddedSession()).resolves.toBe('unavailable');

    expect(session.getEmbeddedBearer()).toBe('app-jwt-1');
    expect(session.hasUnexpiredEmbeddedBearer()).toBe(true);
  });

  it.each([
    ['a renewer that rejects', () => Promise.reject(new Error('App Bridge did not answer'))],
    ['an empty token', () => Promise.resolve({ outcome: 'renewed' as const, accessToken: '', expiresIn: 300 })],
    ['no lifetime', () => Promise.resolve({ outcome: 'renewed' as const, accessToken: 'app-jwt', expiresIn: 0 })],
    ['a lifetime that is not a number', () => Promise.resolve({ outcome: 'renewed' as const, accessToken: 'app-jwt', expiresIn: Number.NaN })],
    ['an unknown outcome', () => Promise.resolve({ outcome: 'maybe' } as unknown as EmbeddedRenewal)],
  ])('%s counts as unavailable and stores nothing', async (_kind, renewer) => {
    session.registerEmbeddedRenewer(renewer);

    await expect(session.renewEmbeddedSession()).resolves.toBe('unavailable');
    expect(session.getEmbeddedBearer()).toBeNull();
  });

  it('a renewer that does not answer within 45 seconds counts as unavailable; its late answer is ignored', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const { renewer, answer } = pendingRenewer();
      session.registerEmbeddedRenewer(renewer);

      const renewal = session.renewEmbeddedSession();
      await vi.advanceTimersByTimeAsync(session.EMBEDDED_RENEWAL_TIMEOUT_MS - 1);
      let settled = false;
      void renewal.then(() => {
        settled = true;
      });
      await Promise.resolve();
      expect(settled).toBe(false);

      await vi.advanceTimersByTimeAsync(1);
      await expect(renewal).resolves.toBe('unavailable');

      answer({ outcome: 'renewed', accessToken: 'too-late', expiresIn: 300 });
      await Promise.resolve();
      expect(session.getEmbeddedBearer()).toBeNull();
      expect(session.EMBEDDED_RENEWAL_TIMEOUT_MS).toBe(45_000);
    } finally {
      vi.useRealTimers();
    }
  });

  it('a renewer that asks for a renewal itself, at once, joins its own: unavailable at the limit, not endless', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      // E.g. an exchange sent without the API client's `bearer` option.
      const renewer = vi.fn((): Promise<EmbeddedRenewal> =>
        session.renewEmbeddedSession().then((outcome) => ({ outcome }) as EmbeddedRenewal)
      );
      session.registerEmbeddedRenewer(renewer);

      const renewal = session.renewEmbeddedSession();
      await vi.advanceTimersByTimeAsync(session.EMBEDDED_RENEWAL_TIMEOUT_MS);

      await expect(renewal).resolves.toBe('unavailable');
      expect(renewer).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('a renewer that is unregistered is not called; registering again replaces it', async () => {
    const first = fakeRenewer({ outcome: 'renewed', accessToken: 'from-first', expiresIn: 300 });
    const second = fakeRenewer({ outcome: 'renewed', accessToken: 'from-second', expiresIn: 300 });

    const unregisterFirst = session.registerEmbeddedRenewer(first);
    unregisterFirst();
    await expect(session.renewEmbeddedSession()).resolves.toBe('unavailable');
    expect(first).not.toHaveBeenCalled();

    // A remount under Strict Mode: register, unregister the old one late, register again.
    const unregisterAgain = session.registerEmbeddedRenewer(first);
    session.registerEmbeddedRenewer(second);
    unregisterAgain(); // removes only its own renewer, which is no longer the registered one
    await session.renewEmbeddedSession();

    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);
    expect(session.getEmbeddedBearer()).toBe('from-second');
  });
});

describe('"session lost"', () => {
  it('endEmbeddedSession clears the bearer and tells every subscriber why', async () => {
    session.registerEmbeddedRenewer(fakeRenewer({ outcome: 'renewed', accessToken: 'app-jwt-1', expiresIn: 300 }));
    await session.renewEmbeddedSession();
    const gate = vi.fn();
    const other = vi.fn();
    session.onEmbeddedSessionLost(gate);
    session.onEmbeddedSessionLost(other);

    session.endEmbeddedSession('request_refused');

    expect(session.getEmbeddedBearer()).toBeNull();
    expect(gate).toHaveBeenCalledWith('request_refused');
    expect(other).toHaveBeenCalledWith('request_refused');
  });

  it('an unsubscribed listener is not told', () => {
    const listener = vi.fn();
    const unsubscribe = session.onEmbeddedSessionLost(listener);

    unsubscribe();
    session.endEmbeddedSession('renewal_refused');

    expect(listener).not.toHaveBeenCalled();
  });

  it('a listener that throws does not keep the others from being told', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const after = vi.fn();
    session.onEmbeddedSessionLost(() => {
      throw new Error('a broken listener');
    });
    session.onEmbeddedSessionLost(after);

    expect(() => session.endEmbeddedSession('renewal_refused')).not.toThrow();

    expect(after).toHaveBeenCalledWith('renewal_refused');
    expect(consoleError).toHaveBeenCalled();
  });
});

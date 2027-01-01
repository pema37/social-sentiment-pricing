// frontend/lib/auth/other-tabs.ts

/**
 * Whose session the browser holds, from tab to tab (2026-12-31).
 *
 * All tabs of a browser share the session cookies. When one of them signed in as somebody else, the
 * others went on under the first account's name and e-mail address: their lists filled with the
 * second account's data, and what was saved in them went to that account.
 *
 * A tab that signs in, finds its session or signs out writes the account's id (nothing else, and
 * no token) to localStorage, which raises a storage event in the other tabs. The API client looks
 * at each refreshed token too. A tab that shows another account starts again: see the auth store.
 * Pages in the Shopify admin take no part: they have a session of their own, without cookies.
 */

import { isEmbeddedSession } from '@/lib/auth/embedded-session';

const KEY = 'ssp_account';

/** Given the account that has the session now (null: nobody), true when this tab shows another one. */
type Follow = (userId: string | null) => boolean;

let follow: Follow = () => false;

/** The auth store says what this tab does when somebody has signed in, or out, elsewhere. */
export function followSessionWith(listener: Follow): void {
  follow = listener;
}

/** Tells the other tabs who has the session now; null after a Sign Out. */
export function tellOtherTabs(userId: string | null): void {
  if (isEmbeddedSession()) return;
  try {
    if (userId === null) localStorage.removeItem(KEY);
    else localStorage.setItem(KEY, userId);
  } catch {
    // The browser stores nothing for this site: the look at each refreshed token is left.
  }
}

/** Listens to the other tabs until the returned function is called. */
export function listenToOtherTabs(): () => void {
  const hear = ({ key, newValue }: StorageEvent) => {
    if (key === KEY) follow(newValue);
  };
  window.addEventListener('storage', hear);
  return () => window.removeEventListener('storage', hear);
}

/** True when a refreshed access token is not for the account this tab shows, which then starts again. */
export function isForAnotherAccount(accessToken: string): boolean {
  const userId = accountOf(accessToken);
  return userId !== null && follow(userId);
}

/** The account a token names; null when that cannot be read. The API alone checks tokens. */
function accountOf(accessToken: string): string | null {
  try {
    const claims = accessToken.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const { sub } = JSON.parse(atob(claims)) as { sub?: unknown };
    return typeof sub === 'string' ? sub : null;
  } catch {
    return null;
  }
}

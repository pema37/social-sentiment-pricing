// frontend/lib/domain/redirects.ts

/** Where a login without a requested target ends up. */
export const DEFAULT_AFTER_LOGIN = '/dashboard';

// Only used to resolve a path; never requested.
const SITE = 'https://site.invalid';

// URL parsers drop tab, CR and LF, which can turn "/<tab>/host" into "//host".
function hasControlCharacter(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code <= 0x1f || code === 0x7f) {
      return true;
    }
  }
  return false;
}

/**
 * The path to send the user to after login.
 *
 * `?redirect=` on /login is written by our own middleware and by the backend's
 * OAuth callback, but anyone can put it into a link. Only a path on this site is
 * accepted. An absolute URL, a protocol-relative "//host", a "/\host" (which
 * browsers read as "//host"), a `javascript:` URL, or a path that normalises to
 * any of these, gives the fallback instead. So does any backslash, which browsers
 * read as "/" in a path (an encoded one, %5C, is an ordinary character).
 */
export function safeRedirectPath(
  raw: string | null | undefined,
  fallback: string = DEFAULT_AFTER_LOGIN
): string {
  if (!raw || !raw.startsWith('/') || raw.includes('\\') || hasControlCharacter(raw)) {
    return fallback;
  }

  let url: URL;
  try {
    url = new URL(raw, SITE);
  } catch {
    return fallback;
  }

  // "//host" and "/\host" resolve to another origin; "/..//host" stays on this
  // origin but normalises to the path "//host", which the next navigation would
  // read as another host again.
  if (url.origin !== SITE || url.pathname.startsWith('//')) {
    return fallback;
  }

  return url.pathname + url.search + url.hash;
}

// Sending someone to these after they sign in would only bring them back here.
const AUTH_PAGES = ['/login', '/register'];

function isAuthPage(path: string): boolean {
  const pathname = new URL(path, SITE).pathname;
  return AUTH_PAGES.some((page) => pathname === page || pathname.startsWith(`${page}/`));
}

/**
 * `/login`, asking it to come back to `target` once the user has signed in.
 *
 * `target` is the page the user was on, with its query string: the Shopify install
 * flow ends on `/integrations/claim?integration_id=...`, and without the query the
 * store would never be linked. It is kept only if it is a path on this site and not
 * an auth page itself. `extra` adds other parameters for the login page (for example
 * `expired: 'true'`).
 */
export function loginPathFor(
  target: string | null | undefined,
  extra: Record<string, string> = {}
): string {
  const params = new URLSearchParams(extra);
  const path = safeRedirectPath(target, '');
  if (path && !isAuthPage(path)) {
    params.set('redirect', path);
  }
  const query = params.toString();
  return query ? `/login?${query}` : '/login';
}

/** Where a signed-in user who opens the login page should go instead. */
export function afterLoginPath(redirect: string | null | undefined): string {
  const path = safeRedirectPath(redirect);
  return isAuthPage(path) ? DEFAULT_AFTER_LOGIN : path;
}

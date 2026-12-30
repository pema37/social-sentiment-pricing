// frontend/lib/domain/embedded.ts
//
// Pure rules for the app inside the Shopify admin (design R9, sections 4.2 and 4.3).
// No React, no fetch, no storage: every function takes what it decides on as arguments.
//
//   documentMode                    is this document the embedded app? (App Bridge's own test)
//   isFramed                        is this document in a frame?
//   isEmbeddedRequest               may the middleware let a request through without the cookie?
//   isShopifyInstallRequest         is "/?shop&hmac&timestamp" Shopify's top-level install request?
//   shopifyInstallUrl               the backend's install route with that request's query
//   embeddedEntryPath               where "/?embedded=1&shop=.." goes inside the frame
//   shopDomainOrNull                the shop pattern: <name>.myshopify.com, nothing around it
//   checkedShopifyAuthorizeUrl      an OAuth authorize URL of the Shopify admin, or null
//   checkedShopifyAdminUrl          any Shopify admin URL (a billing confirmation URL), or null

/** The Shopify admin. Its pages may frame the app; the app's own pages are opened in it. */
export const SHOPIFY_ADMIN_ORIGIN = 'https://admin.shopify.com';

/**
 * A shop host: <name>.myshopify.com, the name a DNS label (at most 63 characters, no
 * leading hyphen), any case, nothing before or after it.
 *
 * No `u` flag: with it, `i` would also let non-ASCII letters such as U+017F (long s) or
 * U+212A (Kelvin sign) match [a-z]. The middleware's frame-ancestors uses this pattern.
 */
export const SHOP_DOMAIN_PATTERN = /^[a-z0-9][a-z0-9-]{0,62}\.myshopify\.com$/i;

// The store name as it appears in an admin.shopify.com path (/store/<name>/...).
const STORE_NAME = '[a-z0-9][a-z0-9-]{0,62}';
const AUTHORIZE_PATH = new RegExp(`^/store/${STORE_NAME}/oauth/authorize$`, 'i');
const ADMIN_STORE_PATH = new RegExp(`^/store/${STORE_NAME}(?:/|$)`, 'i');
const SHOP_ADMIN_PATH = /^\/admin(?:\/|$)/;

/** The backend's GET install route, which checks Shopify's signature over the whole query. */
export const SHOPIFY_INSTALL_PATH = '/api/v1/integrations/shopify/install';

/** The page a framed visitor of "/" opens. */
export const EMBEDDED_ENTRY_PAGE = '/dashboard';

// ---------------------------------------------------------------------------
// The shop
// ---------------------------------------------------------------------------

/** `value` in lower case if it is a shop host (SHOP_DOMAIN_PATTERN), otherwise null. */
export function shopDomainOrNull(value: unknown): string | null {
  return typeof value === 'string' && SHOP_DOMAIN_PATTERN.test(value) ? value.toLowerCase() : null;
}

// ---------------------------------------------------------------------------
// The mode of a document (design 4.2): embedded means framed, or in Shopify's mobile web view
// ---------------------------------------------------------------------------

/**
 * - `embedded`: the document runs in a frame (the Shopify admin, or a page of a shop), or as the
 *   top-level document of the web view in which Shopify's mobile app shows an app without a frame;
 * - `standalone`: any other top-level document, whatever its URL says (`?embedded=1` included);
 * - `unknown`: there is no window (the server render). The first render of a hydration has it too,
 *   so that both render the same (useDocumentMode, lib/hooks/use-document-mode.ts).
 */
export type DocumentMode = 'embedded' | 'standalone' | 'unknown';

/**
 * What documentMode reads of a window: `window` itself, or a stand-in in tests. Also whether it
 * has a property `MobileWebView`, which Shopify's mobile app puts there (its value is not read).
 */
export interface FrameWindow {
  readonly self: unknown;
  readonly top: unknown;
  readonly navigator?: { readonly userAgent: string };
}

/**
 * True when the window is not the top window. A browser that throws when the top window
 * of another origin is read is taken as framed: only a frame can have such a top.
 *
 * This is about frames only. Whether the app runs inside Shopify is documentMode, which can be
 * `embedded` without a frame; what guards against being framed must not use that.
 */
export function isFramed(win: FrameWindow): boolean {
  try {
    return win.self !== win.top;
  } catch {
    return true;
  }
}

/**
 * True in the web view in which Shopify's mobile app shows an app as a top-level document: the
 * user agent contains "Unframed" (any case) and the window has `MobileWebView`, through which App
 * Bridge then talks to the app around it. Exactly App Bridge's own test, both parts of it (read in
 * https://cdn.shopify.com/shopifycloud/app-bridge.js on 2026-12-23; Shopify does not document it).
 */
function isUnframedMobileWebView(win: FrameWindow): boolean {
  const userAgent = win.navigator?.userAgent ?? '';
  return userAgent.toLowerCase().includes('unframed') && 'MobileWebView' in win;
}

/**
 * The mode of the document in `win` (pass `window`; nothing on the server). `embedded` exactly
 * where App Bridge treats the document as embedded: framed, or in the mobile web view above. There
 * App Bridge gives ID tokens and carries open(url, '_top') out, as it does in the admin's frame,
 * and there is no standalone sign-in to fall back on. One exception, for App Bridge to deal with:
 * a top-level page whose user agent has "Shopify Mobile" and not "Extensibility" it sends to the
 * admin at once, before it could give a token.
 */
export function documentMode(win: FrameWindow | null | undefined): DocumentMode {
  if (!win) return 'unknown';
  return isFramed(win) || isUnframedMobileWebView(win) ? 'embedded' : 'standalone';
}

// ---------------------------------------------------------------------------
// The middleware (design 4.3)
// ---------------------------------------------------------------------------

/** What isEmbeddedRequest reads of a request. */
export interface EmbeddedRequestFacts {
  /** The request URL's query. */
  readonly searchParams: URLSearchParams;
  /** The `Sec-Fetch-Dest` request header, or null when the browser sent none. */
  readonly secFetchDest: string | null;
}

/**
 * True when the middleware lets the request through without the `ssp_auth` cookie,
 * because it may be the app inside the Shopify admin, which has no cookie:
 *
 * 1. `embedded=1` and a `shop` that is a shop host (`host` is not needed);
 * 2. `Sec-Fetch-Dest: iframe`: the browser loads the document into a frame (a frame
 *    that reloads on a URL without the parameters);
 * 3. `Sec-Fetch-Dest: empty`: a fetch, such as Next's page-data requests for client
 *    navigation and prefetch, which carry neither the parameters nor the frame header.
 *
 * Anything else (a top-level document, or no such header) is false: the cookie rule
 * applies. This decides nothing about the mode (documentMode) and grants nothing: the
 * pages are shells that get their data from the API in the browser, and the cookie the
 * middleware checks is only a hint any visitor can set.
 */
export function isEmbeddedRequest({ searchParams, secFetchDest }: EmbeddedRequestFacts): boolean {
  if (searchParams.get('embedded') === '1' && shopDomainOrNull(searchParams.get('shop')) !== null) {
    return true;
  }
  return secFetchDest === 'iframe' || secFetchDest === 'empty';
}

// ---------------------------------------------------------------------------
// The top-level install request at "/" (design 4.3, last paragraphs)
// ---------------------------------------------------------------------------

/**
 * True for Shopify's top-level install request: a shop host in `shop`, a non-empty `hmac`
 * and `timestamp`, and no `embedded=1` (the admin's frame is never sent away). The
 * signature itself is checked by the backend's install route, not here.
 */
export function isShopifyInstallRequest(searchParams: URLSearchParams): boolean {
  return (
    shopDomainOrNull(searchParams.get('shop')) !== null &&
    Boolean(searchParams.get('hmac')) &&
    Boolean(searchParams.get('timestamp')) &&
    searchParams.get('embedded') !== '1'
  );
}

/**
 * The backend's install route with `query` (without the "?") as its query string, or null
 * when `apiBase` (NEXT_PUBLIC_API_URL: the API's origin, optionally with a path) is not an
 * absolute http(s) URL without credentials, query or fragment. The host and the path are
 * fixed by configuration; only the query is the visitor's, and the backend verifies it.
 */
export function shopifyInstallUrl(apiBase: string | null | undefined, query: string): string | null {
  if (!apiBase) return null;
  let base: URL;
  try {
    base = new URL(apiBase);
  } catch {
    return null;
  }
  if (base.protocol !== 'https:' && base.protocol !== 'http:') return null;
  if (base.username || base.password || base.search || base.hash) return null;
  const prefix = `${base.origin}${base.pathname.replace(/\/+$/, '')}`;
  return query ? `${prefix}${SHOPIFY_INSTALL_PATH}?${query}` : `${prefix}${SHOPIFY_INSTALL_PATH}`;
}

/** The query values a Next.js page receives as `searchParams`. */
export type PageSearchParams = Record<string, string | string[] | undefined>;

/**
 * A page's `searchParams` as a URLSearchParams: every value of every name, repeated names
 * kept (in the order Next gives them). `toString()` then encodes each value once.
 */
export function searchParamsFromPage(params: PageSearchParams): URLSearchParams {
  const result = new URLSearchParams();
  for (const [name, value] of Object.entries(params)) {
    if (value === undefined) continue;
    for (const item of Array.isArray(value) ? value : [value]) {
      result.append(name, item);
    }
  }
  return result;
}

/**
 * Where "/" sends a request with `embedded=1` and a shop host: the dashboard, with
 * `embedded=1`, the shop and Shopify's `host` (if any) only. `id_token`, `hmac` and the
 * rest are dropped. Null without `embedded=1` or without a valid shop.
 */
export function embeddedEntryPath(searchParams: URLSearchParams): string | null {
  const shop = shopDomainOrNull(searchParams.get('shop'));
  if (searchParams.get('embedded') !== '1' || shop === null) return null;
  const query = new URLSearchParams({ embedded: '1', shop });
  const host = searchParams.get('host');
  if (host) query.set('host', host);
  return `${EMBEDDED_ENTRY_PAGE}?${query.toString()}`;
}

// ---------------------------------------------------------------------------
// Addresses the app opens at the top (open(url, '_top'))
// ---------------------------------------------------------------------------

// URL parsers drop tab, CR and LF and trim spaces and control characters, so a string
// that holds any of them is not taken at all.
function hasControlOrSpace(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code <= 0x20 || code === 0x7f) return true;
  }
  return false;
}

function parsedHttps(value: unknown): URL | null {
  if (typeof value !== 'string' || value === '' || hasControlOrSpace(value)) return null;
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  if (url.protocol !== 'https:' || url.username || url.password || url.port) return null;
  // The scheme, host and path must be written as the parser reads them: no upper case in
  // the host, no dot segments, no backslashes, nothing the check would see differently.
  if (!value.startsWith(`${url.origin}${url.pathname}`)) return null;
  return url;
}

/**
 * `value`, as the browser would read it, if it is the OAuth authorize page of a shop in the
 * Shopify admin, https://admin.shopify.com/store/<name>/oauth/authorize?...; otherwise null.
 * No credentials, no port, nothing else. Open the returned string, not `value`.
 */
export function checkedShopifyAuthorizeUrl(value: unknown): string | null {
  const url = parsedHttps(value);
  if (!url || url.hostname !== 'admin.shopify.com') return null;
  return AUTHORIZE_PATH.test(url.pathname) ? url.href : null;
}

/** True when checkedShopifyAuthorizeUrl accepts `value`. */
export function isShopifyAuthorizeUrl(value: unknown): boolean {
  return checkedShopifyAuthorizeUrl(value) !== null;
}

/**
 * `value`, as the browser would read it, if it is a page of a shop's Shopify admin;
 * otherwise null. Either form Shopify uses:
 *   - https://admin.shopify.com/store/<name>/...
 *   - https://<name>.myshopify.com/admin/...  (the form of appSubscriptionCreate's
 *     confirmationUrl in Shopify's own examples: .../admin/charges/<app>/<id>/...)
 * https only, no credentials, no port. Open the returned string, not `value`.
 */
export function checkedShopifyAdminUrl(value: unknown): string | null {
  const url = parsedHttps(value);
  if (!url) return null;
  if (url.hostname === 'admin.shopify.com') {
    return ADMIN_STORE_PATH.test(url.pathname) ? url.href : null;
  }
  if (shopDomainOrNull(url.hostname) !== null) {
    return SHOP_ADMIN_PATH.test(url.pathname) ? url.href : null;
  }
  return null;
}

/** True when checkedShopifyAdminUrl accepts `value`. */
export function isShopifyAdminUrl(value: unknown): boolean {
  return checkedShopifyAdminUrl(value) !== null;
}

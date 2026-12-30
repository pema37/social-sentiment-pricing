// frontend/lib/sentry.ts
// AP-027: Extracted stripPii from all three Sentry config files.
// Previously defined identically in sentry.client.config.ts (now
// instrumentation-client.ts), sentry.server.config.ts, and
// sentry.edge.config.ts — any regex update had to be made in three places.
//
// FIXED (2026-12-11, BUG-352): a password-reset e-mail links to
// /reset-password?token=<token>, and the token is a credential for the account
// until it is used. Until the page takes it out of the address bar, the URL is in
// what the SDK records: the page-load transaction (its request, trace context and
// spans) and the navigation breadcrumb of that very change. Only error events
// were cleaned, so transactions went out as they were (tracesSampleRate 0.1), and
// only a token shaped like a JWT was redacted. Now the value of every `...token=`
// URL parameter is redacted, whatever it looks like, in error events (stripPii),
// in transactions (stripPiiFromTransaction, for beforeSendTransaction) and in
// breadcrumbs as they are recorded (stripPiiFromBreadcrumb, for beforeBreadcrumb).
//
// FIXED (2026-12-23, BUG-591): no build started Sentry, so these hooks had never run.
// Once it is started, the SDK puts more on an event than they looked at:
//   * the body of the request, with a password as it was typed: dropped now;
//   * the visitor's IP address and town, in the request's headers and in the data of
//     the server's spans: dropped;
//   * the path Next.js names a failed request with, query string included, and any
//     object the app logged or threw: cleaned, at any depth;
//   * the page's address, as the file of an error that has no stack: cleaned;
//   * the label of the element whose click or key press the page was slowest to answer (INP), in a
//     span the browser sends on its own: cleaned by stripPiiFromSpan (for beforeSendSpan).
// The parameters Shopify signs a launch with are redacted like tokens, as the backend
// does (core/sentry.py), and so is `host`, which names the shop.

import type * as Sentry from "@sentry/nextjs";

/** A transaction event: what `beforeSendTransaction` receives (@sentry/nextjs does not export the type). */
export type TransactionEvent = Parameters<
  NonNullable<Sentry.BrowserOptions["beforeSendTransaction"]>
>[0];

/** A span: what `beforeSendSpan` receives (not exported either). */
export type SpanJSON = Parameters<NonNullable<Sentry.BrowserOptions["beforeSendSpan"]>>[0];

type QueryString = Sentry.RequestEventData["query_string"];

const REDACTED_TOKEN = "[REDACTED_TOKEN]";

// At most 64 characters before the "@" and 63 in a shop's name, the most either may have: with
// no limit, the search takes the square of the length of a long run of letters (an encoded image).
const EMAIL = /[a-zA-Z0-9._%+-]{1,64}@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/g;
const SHOP_DOMAIN = /[a-zA-Z0-9-]{1,63}\.myshopify\.com/g;
const CREDENTIAL =
  /Bearer\s+[A-Za-z0-9._~+/=-]+|shpat_[A-Za-z0-9]+|shpua_[A-Za-z0-9]+|eyJ[A-Za-z0-9._-]+/g;
// The value of a URL parameter whose name ends in "token": token=, reset_token=, access_token=...
const TOKEN_PARAMETER = /(^|[^\w.-])([\w.-]*token=)[^&#\s"'<>]*/gi;
// The value of a parameter Shopify opens the app with (`host` is the shop's address in base64).
// Only after "?" or "&", so that "code=500" in a message stays; percent-encoded too, as in the
// /login?redirect=%2Fdashboard%3Fhost%3D... that middleware.ts sends a signed-out visitor to.
const LAUNCH_PARAMETER =
  /((?:[?&]|%3F|%26)(?:code|state|hmac|session|host)(?:=|%3D))[^&#\s"'<>]*/gi;
// The name of a query-string parameter that is one of the two above.
const SECRET_NAME = /token$|^(?:code|state|hmac|session|host)$/i;
// Entries that are dropped rather than cleaned, by name: what signs someone in, and the IP address
// and town of a request's visitor. "x-real-ip" among the request's headers is
// "http.request.header.x_real_ip" in the data of a server span.
const DROPPED_NAMES = [
  /(?:token|password|secret)$/i, // access_token, newPassword
  /(?:^|[-_.])(?:authorization|cookie|ip)(?:[-_.]|$)/i, // set-cookie, x-real-ip, x-vercel-ip-city
  /(?:^|[-_.])(?:forwarded|proxied)(?:[-_]for)?$/i, // x-forwarded-for, but not x-forwarded-host
];

/** `text` without token and launch parameters, e-mail addresses, shop domains and credentials. */
export function redact(text: string): string {
  return text
    .replace(TOKEN_PARAMETER, `$1$2${REDACTED_TOKEN}`)
    .replace(LAUNCH_PARAMETER, `$1${REDACTED_TOKEN}`)
    .replace(EMAIL, "[REDACTED_EMAIL]")
    .replace(SHOP_DOMAIN, "[REDACTED_SHOP]")
    .replace(CREDENTIAL, REDACTED_TOKEN);
}

function cleanValue(value: unknown): unknown {
  if (typeof value === "string") return redact(value);
  if (Array.isArray(value)) return value.map((item) => (typeof item === "string" ? redact(item) : item));
  return value;
}

/** Redacts, in place, the string values (and arrays of strings) of a record. */
function cleanRecord(record: Record<string, unknown>): void {
  for (const key of Object.keys(record)) {
    record[key] = cleanValue(record[key]);
  }
}

/**
 * A copy of `value` with every string in it redacted, at any depth, and without the entries that
 * DROPPED_NAMES names. Only for the data of an event or a span: by then the SDK has copied what
 * the app handed it into plain values, three levels deep, in which nothing refers to itself.
 */
function cleanCopy<T>(value: T): T {
  if (typeof value === "string") return redact(value) as T;
  if (Array.isArray(value)) return value.map((item) => cleanCopy(item)) as T;
  if (value !== null && typeof value === "object") {
    const kept = Object.entries(value).filter(
      ([name]) => !DROPPED_NAMES.some((pattern) => pattern.test(name))
    );
    return Object.fromEntries(kept.map(([name, item]) => [name, cleanCopy(item)])) as T;
  }
  return value;
}

function cleanQueryValue(name: string, value: string): string {
  return SECRET_NAME.test(name) ? REDACTED_TOKEN : redact(value);
}

function cleanQueryString(query: QueryString): QueryString {
  // As text it comes without the "?" that redact() looks for in front of a launch parameter.
  if (typeof query === "string") return redact(`?${query}`).slice(1);
  if (Array.isArray(query)) {
    return query.map(([name, value]): [string, string] => [name, cleanQueryValue(name, value)]);
  }
  if (query && typeof query === "object") {
    const cleaned: Record<string, string> = {};
    for (const [name, value] of Object.entries(query)) {
      cleaned[name] = cleanQueryValue(name, value);
    }
    return cleaned;
  }
  return query;
}

function cleanRequest(request: Sentry.RequestEventData): void {
  if (request.url) request.url = redact(request.url);
  if (request.query_string !== undefined) {
    request.query_string = cleanQueryString(request.query_string);
  }
  if (request.headers) request.headers = cleanCopy(request.headers);
  delete request.cookies;
  delete request.data;
}

/** Cleans a span's name, which may be a URL or the label of an element, and its data. */
function cleanSpan(span: SpanJSON): void {
  if (span.description) span.description = redact(span.description);
  if (span.data) span.data = cleanCopy(span.data);
}

/** Cleans, in place, everything an error event or a transaction carries that may hold PII. */
function cleanEvent(event: Sentry.Event): void {
  if (event.message) event.message = redact(event.message);
  if (event.transaction) event.transaction = redact(event.transaction);

  for (const exception of event.exception?.values ?? []) {
    if (exception.value) exception.value = redact(exception.value);
    for (const frame of exception.stacktrace?.frames ?? []) {
      if (frame.filename) frame.filename = redact(frame.filename);
    }
  }

  for (const breadcrumb of event.breadcrumbs ?? []) {
    if (breadcrumb.message) breadcrumb.message = redact(breadcrumb.message);
    if (breadcrumb.data) breadcrumb.data = cleanCopy(breadcrumb.data);
  }

  if (event.request) cleanRequest(event.request);
  if (event.contexts) event.contexts = cleanCopy(event.contexts);
  if (event.extra) event.extra = cleanCopy(event.extra);

  for (const span of event.spans ?? []) cleanSpan(span);

  if (event.user) {
    event.user = { id: event.user.id };
  }
}

/** beforeSend: error events. */
export function stripPii(event: Sentry.ErrorEvent): Sentry.ErrorEvent {
  cleanEvent(event);
  return event;
}

/** beforeSendTransaction: transactions and their spans (BUG-352). */
export function stripPiiFromTransaction(event: TransactionEvent): TransactionEvent {
  cleanEvent(event);
  return event;
}

/**
 * beforeSendSpan: the spans that are sent outside a transaction, which the other hooks never see.
 * Only the browser sends one, for a page's slowest interaction, named after the element with its
 * label: on /products that can be "Connected to Shopify (<the shop's address>)".
 *
 * The SDK hands this hook the spans of a transaction too; cleaning those twice changes nothing.
 * With the hook set, it sends a transaction without its `links` (seen in 10.32.1): the trace of the
 * page before it is then named in data["sentry.previous_trace"] only.
 */
export function stripPiiFromSpan(span: SpanJSON): SpanJSON {
  cleanSpan(span);
  return span;
}

/**
 * beforeBreadcrumb: every breadcrumb, as it is recorded (BUG-352). An object in its data, such as
 * one given to console.error, is still the app's own here, so it is left for cleanEvent.
 */
export function stripPiiFromBreadcrumb(breadcrumb: Sentry.Breadcrumb): Sentry.Breadcrumb {
  if (breadcrumb.message) breadcrumb.message = redact(breadcrumb.message);
  if (breadcrumb.data) cleanRecord(breadcrumb.data);
  return breadcrumb;
}

/**
 * The environment Sentry files an event under, named as the backend names its own. Staging and
 * production are two Vercel projects, and what they serve is "production" for Next.js and for Vercel
 * alike: only the branch tells them apart (BUG-1129). Vercel's name is right for main and for the
 * previews of other branches. next.config.ts builds both values in: a browser cannot look them up.
 */
export function sentryEnvironment(): string {
  if (process.env.VERCEL_GIT_COMMIT_REF === "develop") return "staging";
  return process.env.VERCEL_ENV || process.env.NODE_ENV;
}

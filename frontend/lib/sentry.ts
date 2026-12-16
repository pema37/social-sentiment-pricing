// frontend/lib/sentry.ts
// AP-027: Extracted stripPii from all three Sentry config files.
// Previously defined identically in sentry.client.config.ts,
// sentry.server.config.ts, and sentry.edge.config.ts — any regex
// update had to be made in three places.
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

import type * as Sentry from "@sentry/nextjs";

/** A transaction event: what `beforeSendTransaction` receives (@sentry/nextjs does not export the type). */
export type TransactionEvent = Parameters<
  NonNullable<Sentry.BrowserOptions["beforeSendTransaction"]>
>[0];

type QueryString = Sentry.RequestEventData["query_string"];

const REDACTED_TOKEN = "[REDACTED_TOKEN]";

const EMAIL = /[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/g;
const SHOP_DOMAIN = /[a-zA-Z0-9-]+\.myshopify\.com/g;
const CREDENTIAL =
  /Bearer\s+[A-Za-z0-9._~+/=-]+|shpat_[A-Za-z0-9]+|shpua_[A-Za-z0-9]+|eyJ[A-Za-z0-9._-]+/g;
// The value of a URL parameter whose name ends in "token": token=, reset_token=, access_token=...
const TOKEN_PARAMETER = /(^|[^\w.-])([\w.-]*token=)[^&#\s"'<>]*/gi;
// The name of a query-string parameter whose value is a credential.
const TOKEN_NAME = /token$/i;
// Request headers that are dropped rather than cleaned.
const DROPPED_HEADERS = new Set(["authorization", "cookie", "set-cookie"]);

/** `text` without token parameters, e-mail addresses, shop domains and credentials. */
export function redact(text: string): string {
  return text
    .replace(TOKEN_PARAMETER, `$1$2${REDACTED_TOKEN}`)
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

function cleanQueryValue(name: string, value: string): string {
  return TOKEN_NAME.test(name) ? REDACTED_TOKEN : redact(value);
}

function cleanQueryString(query: QueryString): QueryString {
  if (typeof query === "string") return redact(query);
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
  if (request.headers) {
    for (const name of Object.keys(request.headers)) {
      if (DROPPED_HEADERS.has(name.toLowerCase())) {
        delete request.headers[name];
      } else {
        request.headers[name] = redact(request.headers[name]);
      }
    }
  }
  delete request.cookies;
}

/** Cleans, in place, everything an error event or a transaction carries that may hold PII. */
function cleanEvent(event: Sentry.Event): void {
  if (event.message) event.message = redact(event.message);
  if (event.transaction) event.transaction = redact(event.transaction);

  for (const exception of event.exception?.values ?? []) {
    if (exception.value) exception.value = redact(exception.value);
  }

  for (const breadcrumb of event.breadcrumbs ?? []) {
    stripPiiFromBreadcrumb(breadcrumb);
  }

  if (event.request) cleanRequest(event.request);

  const traceData = event.contexts?.trace?.data;
  if (traceData) cleanRecord(traceData);

  for (const span of event.spans ?? []) {
    if (span.description) span.description = redact(span.description);
    if (span.data) cleanRecord(span.data);
  }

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

/** beforeBreadcrumb: every breadcrumb, as it is recorded (BUG-352). */
export function stripPiiFromBreadcrumb(breadcrumb: Sentry.Breadcrumb): Sentry.Breadcrumb {
  if (breadcrumb.message) breadcrumb.message = redact(breadcrumb.message);
  if (breadcrumb.data) cleanRecord(breadcrumb.data);
  return breadcrumb;
}

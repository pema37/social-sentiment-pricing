// frontend/lib/domain/integration-errors.ts
//
// What a merchant reads of an integration's stored error (integration.error_message, also sent
// as the sync status's error_message).
//
// The backend stores three kinds of value there:
// - a code: CredentialsInvalidError.DEFAULT_MESSAGE, "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
//   (services/integration/exceptions.py; written by shopify_service, token_manager,
//   sync_service and workers/tasks/sync_tasks.py), and "Cancelled (soft time limit)"
//   (sync_tasks.SOFT_TIME_LIMIT_MESSAGE) and "Sync timed out after <n> seconds"
//   (sync_service.SyncService.run_sync), which read like one;
// - a sentence written for the merchant, fixed or with only numbers filled in (the lists below);
// - other text: "Task ended with status: <celery state>", "Integration check failed: <status>",
//   and what syncs stored before 2026-12-21: "Failed to fetch products: <the store client's
//   error>" (that error can be an exception's text; only SyncService._sync_products, which no
//   route runs, still composes it) and the sync chord errback's str(exc)
//   (sync_tasks.sync_integration_products_error; a fixed sentence since).
// A code becomes a sentence that says what to do, a merchant sentence is shown as it is, and
// anything else becomes one generic sentence: an unknown code or an exception's text is not
// shown (R8-F1, 2026-12-16).

/** The code a store whose saved credentials can't be used leaves in error_message. */
export const CREDENTIALS_INVALID_CODE = 'CREDENTIALS_INVALID_RECONNECT_REQUIRED';

/** The sentence for a store whose saved credentials can't be used: the merchant must reconnect. */
export const RECONNECT_REQUIRED_SENTENCE =
  "ActualPrice can't use the saved credentials of your store. Reconnect this store to resume syncing products and prices.";

/** The sentence for a sync stopped by the worker's time limit. */
export const SYNC_TOOK_TOO_LONG_SENTENCE =
  'The last sync took too long and was stopped. Try again; if it keeps happening, contact support.';

/** The sentence for "Failed to fetch products: …", whose tail is the store client's own error. */
export const FETCH_FAILED_SENTENCE =
  "The store's products could not be fetched. Check the store connection and try again.";

/** The sentence for any other value: an unknown code, an exception's text, an internal state. */
export const GENERIC_INTEGRATION_ERROR =
  'Something went wrong with this store connection. Try again; if it keeps happening, contact support.';

/** Codes, each with the sentence a merchant reads instead. */
const CODE_SENTENCES: ReadonlyMap<string, string> = new Map([
  [CREDENTIALS_INVALID_CODE, RECONNECT_REQUIRED_SENTENCE],
  // The code the push and sync results use for the same refusal (lib/api/errors.ts).
  ['INVALID_CREDENTIALS', RECONNECT_REQUIRED_SENTENCE],
  ['Cancelled (soft time limit)', SYNC_TOOK_TOO_LONG_SENTENCE],
]);

/** Fixed sentences the backend writes for the merchant, shown as they are. */
const MERCHANT_SENTENCES: ReadonlySet<string> = new Set([
  // services/integration/sync_service.py and workers/tasks/sync_verification_tasks.py
  'Sync was interrupted. Please try again.',
  'Sync status was inconsistent. Please try again.',
  'The sync stopped because of an unexpected error. Try again; if it keeps failing, contact support.',
  "The store's saved credentials could not be read. Reconnect the store.",
  'Service temporarily unavailable',
  'The sync could not be started. Try again in a few minutes.',
  // workers/tasks/sync_tasks.py
  "The store's product list could not be read in full, so nothing was synced and nothing was unlinked. Try again later.",
  'The store has more products than a sync can list, so nothing was synced and nothing was unlinked. Contact support.',
  'Integration not found or not active',
  "The store's access could not be renewed just now. Try again in a few minutes.",
  // services/integration/handlers/product_sync_handler.py (FETCH_FAILED_MESSAGE, NOTHING_SAVED_MESSAGE)
  'Could not fetch products from your store. Try again in a few minutes.',
  "None of your store's products could be saved. Try again; contact support if it keeps happening.",
  // Health checks: services/integration/connection_health.py
  'Stored credentials are invalid. Please reconnect.',
  'Shopify access token was revoked. Reconnect your store.',
  'Could not reach the store. Check the store URL.',
  "Your store's host is limiting requests from ActualPrice. We will try again soon; if this keeps happening, ask your host to allow them.",
  'Shopify API rate limit hit. Will retry automatically.', // no longer written; older rows can hold it
  // api/v1/routes/integrations/shopify_billing_webhooks.py (app/uninstalled)
  'App was uninstalled by the merchant.',
  // api/v1/routes/integrations/oauth.py (_OAUTH_FAILURES, _OAUTH_FAILURE_DEFAULT)
  'Could not finish connecting the store. Please try again.',
  'Shopify did not accept the authorization. Please connect your store again.',
  'Could not reach Shopify to finish connecting the store. Please try again.',
  'Shopify returned an unexpected answer while connecting the store. Please try again.',
  'This connection was started with a store URL that is not a Shopify shop domain. Please connect again with your-store.myshopify.com.',
]);

/**
 * A full sync's refusal to unlink most of a store's items at once, with their number first. Older
 * rows hold the sentence that called them products (BUG-1151).
 */
const MOST_ITEMS_MISSING =
  /^(\d+) of the \d+ linked (?:products|store items \(each variant of a product is one\)) were not in what the store returned\. Nothing was unlinked: that many at once is more likely an incomplete fetch than products deleted from the store\. Check the store connection and try again\.$/;

/** Merchant sentences with numbers filled in (the sync's SyncError texts), shown as they are. */
const MERCHANT_SENTENCE_PATTERNS: readonly RegExp[] = [
  /^The store returned no products, but \d+ (?:products|store items \(each variant of a product is one\)) are linked\. Nothing was unlinked\. Check the store connection and try again\.$/,
  /^The store returned the same products again after \d+ pages; paging stopped\. Nothing was unlinked\.$/,
  /^Stopped after \d+ pages \(\d+ products\) and the store still reports more\. Nothing was unlinked\.$/,
  MOST_ITEMS_MISSING,
];

const FETCH_FAILED_PREFIX = 'Failed to fetch products:';

/** SyncService.run_sync's own time limit (its SYNC_TIMEOUT_SECONDS filled in). */
const SYNC_TIMED_OUT_PATTERN = /^Sync timed out after \d+ seconds$/;

/**
 * The text to show for an integration's stored error, or null when there is none (null,
 * undefined, an empty or blank string, or a value that is not a string).
 */
export function integrationErrorText(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const text = value.trim();
  if (!text) return null;

  const sentence = CODE_SENTENCES.get(text);
  if (sentence) return sentence;
  if (SYNC_TIMED_OUT_PATTERN.test(text)) return SYNC_TOOK_TOO_LONG_SENTENCE;
  if (MERCHANT_SENTENCES.has(text)) return text;
  if (MERCHANT_SENTENCE_PATTERNS.some((pattern) => pattern.test(text))) return text;
  if (text.startsWith(FETCH_FAILED_PREFIX)) return FETCH_FAILED_SENTENCE;
  return GENERIC_INTEGRATION_ERROR;
}

/**
 * How many linked store items (each variant is one) the last sync missed in the store and refused to unlink at once, or null
 * when the stored error is another one. The merchant confirms a sync that unlinks them with this
 * number (BUG-574).
 */
export function missingProductCount(value: unknown): number | null {
  const refusal = typeof value === 'string' ? MOST_ITEMS_MISSING.exec(value.trim()) : null;
  return refusal ? Number(refusal[1]) : null;
}

// frontend/lib/domain/__tests__/integration-errors.test.ts
//
// R8-F1: IntegrationCard showed integration.error_message as it was, so a store that refused
// its credentials read "CREDENTIALS_INVALID_RECONNECT_REQUIRED", and a sync chord that failed
// showed the exception's text. integrationErrorText turns a code into a sentence, shows the
// backend's merchant sentences as they are, and gives one generic sentence for anything else.

import { describe, it, expect } from 'vitest';
import {
  integrationErrorText,
  missingProductCount,
  CREDENTIALS_INVALID_CODE,
  RECONNECT_REQUIRED_SENTENCE,
  SYNC_TOOK_TOO_LONG_SENTENCE,
  FETCH_FAILED_SENTENCE,
  GENERIC_INTEGRATION_ERROR,
} from '../integration-errors';

describe('integrationErrorText', () => {
  describe('codes become a sentence that says what to do', () => {
    it.each([
      [CREDENTIALS_INVALID_CODE, RECONNECT_REQUIRED_SENTENCE],
      ['CREDENTIALS_INVALID_RECONNECT_REQUIRED', RECONNECT_REQUIRED_SENTENCE],
      ['INVALID_CREDENTIALS', RECONNECT_REQUIRED_SENTENCE],
      ['  CREDENTIALS_INVALID_RECONNECT_REQUIRED\n', RECONNECT_REQUIRED_SENTENCE],
      ['Cancelled (soft time limit)', SYNC_TOOK_TOO_LONG_SENTENCE],
    ])('%j', (value, expected) => {
      expect(integrationErrorText(value)).toBe(expected);
    });

    it('tells the merchant to reconnect for refused credentials', () => {
      expect(RECONNECT_REQUIRED_SENTENCE).toMatch(/Reconnect this store/);
      expect(RECONNECT_REQUIRED_SENTENCE).not.toMatch(/CREDENTIALS_INVALID/);
    });
  });

  describe("the backend's merchant sentences are shown as they are", () => {
    it.each([
      'Sync was interrupted. Please try again.',
      'Sync status was inconsistent. Please try again.',
      'The sync stopped because of an unexpected error. Try again; if it keeps failing, contact support.',
      "The store's saved credentials could not be read. Reconnect the store.",
      'Service temporarily unavailable',
      'The sync could not be started. Try again in a few minutes.',
      "The store's product list could not be read in full, so nothing was synced and nothing was unlinked. Try again later.",
      'The store has more products than a sync can list, so nothing was synced and nothing was unlinked. Contact support.',
      'Integration not found or not active',
      "The store's access could not be renewed just now. Try again in a few minutes.",
      'Could not fetch products from your store. Try again in a few minutes.',
      "None of your store's products could be saved. Try again; contact support if it keeps happening.",
      'Stored credentials are invalid. Please reconnect.',
      'Shopify access token was revoked. Reconnect your store.',
      'Shopify API rate limit hit. Will retry automatically.',
      'Could not reach the store. Check the store URL.',
      "Your store's host is limiting requests from ActualPrice. We will try again soon; if this keeps happening, ask your host to allow them.",
      'App was uninstalled by the merchant.',
      'Could not finish connecting the store. Please try again.',
      'Shopify did not accept the authorization. Please connect your store again.',
      'Could not reach Shopify to finish connecting the store. Please try again.',
      'Shopify returned an unexpected answer while connecting the store. Please try again.',
      'This connection was started with a store URL that is not a Shopify shop domain. Please connect again with your-store.myshopify.com.',
      'The store returned no products, but 12 store items (each variant of a product is one) are linked. Nothing was unlinked. Check the store connection and try again.',
      'The store returned no products, but 12 products are linked. Nothing was unlinked. Check the store connection and try again.', // until BUG-1151; older rows can hold it
      'The store returned the same products again after 3 pages; paging stopped. Nothing was unlinked.',
      'Stopped after 2000 pages (200000 products) and the store still reports more. Nothing was unlinked.',
      '40 of the 50 linked store items (each variant of a product is one) were not in what the store returned. Nothing was unlinked: that many at once is more likely an incomplete fetch than products deleted from the store. Check the store connection and try again.',
      '40 of the 50 linked products were not in what the store returned. Nothing was unlinked: that many at once is more likely an incomplete fetch than products deleted from the store. Check the store connection and try again.', // until BUG-1151; older rows can hold it
    ])('%s', (sentence) => {
      expect(integrationErrorText(sentence)).toBe(sentence);
    });
  });

  it.each(['Sync timed out after 1800 seconds', 'Sync timed out after 60 seconds'])(
    "the sync's own time limit reads as a sync that took too long: %s",
    (value) => {
      expect(integrationErrorText(value)).toBe(SYNC_TOOK_TOO_LONG_SENTENCE);
    }
  );

  it('a timeout text with anything after the number is not that text', () => {
    expect(integrationErrorText('Sync timed out after 30 minutes (recovered by cleanup task)')).toBe(
      GENERIC_INTEGRATION_ERROR
    );
  });

  describe('a failed product fetch hides the store client error after its prefix', () => {
    it.each([
      'Failed to fetch products: Invalid credentials: 401 Client Error: Unauthorized for url: https://shop.example.com/wp-json/wc/v3/products',
      'Failed to fetch products: [Errno -2] Name or service not known',
      'Failed to fetch products: ',
    ])('%s', (value) => {
      expect(integrationErrorText(value)).toBe(FETCH_FAILED_SENTENCE);
    });
  });

  describe('anything else becomes the generic sentence', () => {
    it.each([
      ['an unknown code', 'SOME_NEW_BACKEND_CODE'],
      ['a celery state', 'Task ended with status: FAILURE'],
      ['an unreachable health status', 'Integration check failed: healthy'],
      ['an exception text stored before 2026-12-21 (the chord errback)', "(psycopg.errors.UniqueViolation) duplicate key value violates unique constraint \"uq_product_links\""],
      ['a traceback line', 'Traceback (most recent call last):\n  File "workers/tasks/sync_tasks.py", line 1047'],
      ['a known sentence with a different number shape', 'The store returned no products, but many products are linked. Nothing was unlinked. Check the store connection and try again.'],
      ['a known sentence with text after it', 'Stored credentials are invalid. Please reconnect. KeyError: token'],
    ])('%s', (_case, value) => {
      expect(integrationErrorText(value)).toBe(GENERIC_INTEGRATION_ERROR);
    });
  });

  describe('nothing to show', () => {
    it.each([
      ['null', null],
      ['undefined', undefined],
      ['an empty string', ''],
      ['blank text', '   \n'],
      ['a number', 401],
      ['an object', { message: 'x' }],
    ])('%s', (_case, value) => {
      expect(integrationErrorText(value)).toBeNull();
    });
  });
});

describe('missingProductCount', () => {
  const refusal =
    '450 of the 490 linked store items (each variant of a product is one) were not in what the store returned. Nothing was unlinked: that many at once is more likely an incomplete fetch than products deleted from the store. Check the store connection and try again.';

  it("reads the number from a sync's refusal", () => {
    expect(missingProductCount(refusal)).toBe(450);
    expect(missingProductCount(`  ${refusal}\n`)).toBe(450);
  });

  it('reads it from the older sentence too, which called the items products', () => {
    const older = refusal.replace('store items (each variant of a product is one)', 'products');
    expect(older).not.toBe(refusal);
    expect(missingProductCount(older)).toBe(450);
  });

  it.each([
    // The fetch found nothing at all: no number to confirm (the store may be unreachable).
    'The store returned no products, but 12 store items (each variant of a product is one) are linked. Nothing was unlinked. Check the store connection and try again.',
    `x${refusal}`,
    `${refusal} More text.`,
    CREDENTIALS_INVALID_CODE,
    '',
    null,
    undefined,
    450,
  ])('is null for anything else: %j', (value) => {
    expect(missingProductCount(value)).toBeNull();
  });
});

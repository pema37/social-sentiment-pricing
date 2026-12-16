// frontend/lib/__tests__/sentry-redaction.test.ts

/**
 * What the browser's Sentry SDK may send about a page whose URL holds a credential (BUG-352).
 *
 * A password-reset link opens /reset-password?token=<token>. Until the page takes the token out
 * of the address bar, the URL is in what the SDK records: the page-load transaction (its request
 * URL and query string, its spans), and the navigation breadcrumb of that very change ("from"
 * the URL with the token). Only error events were cleaned (stripPii, AP-027): transactions went
 * out as they were, and tracesSampleRate is 0.1. Now transactions are cleaned too, and every
 * breadcrumb as it is recorded; any `...token=` parameter is redacted, whatever its value looks
 * like, and so is anything shaped like a JWT, as before.
 */

import { describe, it, expect, vi, afterEach } from 'vitest';
import {
  redact,
  stripPii,
  stripPiiFromBreadcrumb,
  stripPiiFromTransaction,
  type TransactionEvent,
} from '@/lib/sentry';

const TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLW5vdC1yZWFs';
const PAGE = `https://app.actualprice.test/reset-password?token=${TOKEN}&utm_source=email`;

function transaction(overrides: Partial<TransactionEvent> = {}): TransactionEvent {
  return {
    type: 'transaction',
    transaction: '/reset-password',
    request: { url: PAGE, query_string: `token=${TOKEN}&utm_source=email`, headers: { Referer: PAGE } },
    contexts: {
      trace: {
        trace_id: 't'.repeat(32),
        span_id: 's'.repeat(16),
        data: { url: PAGE, 'sentry.op': 'pageload' },
      },
    },
    spans: [
      {
        span_id: 'a'.repeat(16),
        trace_id: 't'.repeat(32),
        start_timestamp: 1,
        description: `GET ${PAGE}`,
        data: { 'url.full': PAGE, 'http.query': `?token=${TOKEN}`, 'http.response.status_code': 200 },
      },
    ],
    breadcrumbs: [
      { category: 'navigation', data: { from: `/reset-password?token=${TOKEN}`, to: '/reset-password' } },
    ],
    ...overrides,
  };
}

describe('redact', () => {
  it.each([
    [`/reset-password?token=${TOKEN}`, '/reset-password?token=[REDACTED_TOKEN]'],
    ['/reset-password?token=not-a-jwt-at-all&x=1', '/reset-password?token=[REDACTED_TOKEN]&x=1'],
    ['token=abc123&x=1', 'token=[REDACTED_TOKEN]&x=1'],
    ['/oauth#access_token=abc123', '/oauth#access_token=[REDACTED_TOKEN]'],
    ['/x?reset_token=abc&TOKEN=def', '/x?reset_token=[REDACTED_TOKEN]&TOKEN=[REDACTED_TOKEN]'],
  ])('redacts the token parameter of %s', (text, expected) => {
    expect(redact(text)).toBe(expected);
  });

  it('keeps what is not a token', () => {
    expect(redact('/products?page=2&tokens_used=5')).toBe('/products?page=2&tokens_used=5');
  });
});

describe('stripPiiFromTransaction', () => {
  it('takes the token out of everything a page-load transaction carries', () => {
    const cleaned = stripPiiFromTransaction(transaction());

    expect(JSON.stringify(cleaned)).not.toContain(TOKEN);
    expect(JSON.stringify(cleaned)).not.toContain('c2lnbmF0dXJlLW5vdC1yZWFs');
    expect(cleaned.request?.url).toBe(
      'https://app.actualprice.test/reset-password?token=[REDACTED_TOKEN]&utm_source=email'
    );
    expect(cleaned.request?.query_string).toBe('token=[REDACTED_TOKEN]&utm_source=email');
    expect(cleaned.transaction).toBe('/reset-password');
    expect(cleaned.spans?.[0].data['http.response.status_code']).toBe(200);
  });

  it('redacts a query string sent as pairs or as an object', () => {
    const asPairs = stripPiiFromTransaction(
      transaction({ request: { query_string: [['token', TOKEN], ['page', '2']] } })
    );
    const asObject = stripPiiFromTransaction(
      transaction({ request: { query_string: { token: 'abc123', page: '2' } } })
    );

    expect(asPairs.request?.query_string).toEqual([['token', '[REDACTED_TOKEN]'], ['page', '2']]);
    expect(asObject.request?.query_string).toEqual({ token: '[REDACTED_TOKEN]', page: '2' });
  });

  it('keeps no more of the user than the id', () => {
    const cleaned = stripPiiFromTransaction(
      transaction({ user: { id: 'u-1', email: 'owner@example.com', ip_address: '203.0.113.9' } })
    );

    expect(cleaned.user).toEqual({ id: 'u-1' });
  });
});

describe('stripPiiFromBreadcrumb', () => {
  it('takes the token out of the navigation that removed it from the address bar', () => {
    const crumb = stripPiiFromBreadcrumb({
      category: 'navigation',
      data: { from: `/reset-password?token=${TOKEN}`, to: '/reset-password' },
    });

    expect(crumb).toEqual({
      category: 'navigation',
      data: { from: '/reset-password?token=[REDACTED_TOKEN]', to: '/reset-password' },
    });
  });

  it('cleans the message and the URL of a request breadcrumb, and keeps the breadcrumb', () => {
    const crumb = stripPiiFromBreadcrumb({
      category: 'fetch',
      message: `GET /api?token=abc for owner@example.com`,
      data: { url: '/api?token=abc', status_code: 200 },
    });

    expect(crumb).toEqual({
      category: 'fetch',
      message: 'GET /api?token=[REDACTED_TOKEN] for [REDACTED_EMAIL]',
      data: { url: '/api?token=[REDACTED_TOKEN]', status_code: 200 },
    });
  });
});

describe('stripPii (error events)', () => {
  it('redacts a token parameter too, not only a JWT', () => {
    const event = stripPii({
      type: undefined,
      request: { url: '/reset-password?token=not-a-jwt', query_string: 'token=not-a-jwt' },
      breadcrumbs: [{ category: 'navigation', data: { from: '/reset-password?token=not-a-jwt' } }],
      exception: { values: [{ value: `failed for owner@example.com with ${TOKEN}` }] },
    });

    expect(JSON.stringify(event)).not.toContain('not-a-jwt');
    expect(event.exception?.values?.[0].value).toBe('failed for [REDACTED_EMAIL] with [REDACTED_TOKEN]');
  });
});

describe('sentry.client.config', () => {
  afterEach(() => {
    vi.doUnmock('@sentry/nextjs');
    vi.resetModules();
  });

  it('cleans error events, transactions and breadcrumbs', async () => {
    const init = vi.fn();
    vi.doMock('@sentry/nextjs', () => ({ init }));
    vi.resetModules();

    await import('@/sentry.client.config');
    const sentry = await import('@/lib/sentry');

    expect(init).toHaveBeenCalledTimes(1);
    const options = init.mock.calls[0][0];
    expect(typeof sentry.stripPiiFromTransaction).toBe('function');
    expect(typeof sentry.stripPiiFromBreadcrumb).toBe('function');
    expect(options.beforeSend).toBe(sentry.stripPii);
    expect(options.beforeSendTransaction).toBe(sentry.stripPiiFromTransaction);
    expect(options.beforeBreadcrumb).toBe(sentry.stripPiiFromBreadcrumb);
  });
});

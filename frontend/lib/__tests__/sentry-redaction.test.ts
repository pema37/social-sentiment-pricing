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
 *
 * BUG-591 (2026-12-23): no build started Sentry, so the hooks had never run. The events under
 * "what the SDK adds" have the shape the installed SDK (10.32.1) gives them, recorded from its
 * server and browser builds. Who starts Sentry is tested in __tests__/instrumentation.test.ts.
 */

import { describe, it, expect } from 'vitest';
import {
  redact,
  stripPii,
  stripPiiFromBreadcrumb,
  stripPiiFromSpan,
  stripPiiFromTransaction,
  type SpanJSON,
  type TransactionEvent,
} from '@/lib/sentry';

const TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLW5vdC1yZWFs';
const PAGE = `https://app.actualprice.test/reset-password?token=${TOKEN}&utm_source=email`;
// Shopify's `host` parameter: "admin.shopify.com/store/probe-shop" in base64.
const HOST = 'YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvcHJvYmUtc2hvcA';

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
    // The link that confirms an email address (BUG-914)
    [`/confirm-email?token=${TOKEN}`, '/confirm-email?token=[REDACTED_TOKEN]'],
    ['/confirm-email?token=not-a-jwt-at-all', '/confirm-email?token=[REDACTED_TOKEN]'],
    ['token=abc123&x=1', 'token=[REDACTED_TOKEN]&x=1'],
    ['/oauth#access_token=abc123', '/oauth#access_token=[REDACTED_TOKEN]'],
    ['/x?reset_token=abc&TOKEN=def', '/x?reset_token=[REDACTED_TOKEN]&TOKEN=[REDACTED_TOKEN]'],
  ])('redacts the token parameter of %s', (text, expected) => {
    expect(redact(text)).toBe(expected);
  });

  it.each([
    [
      `/dashboard?embedded=1&shop=probe-shop.myshopify.com&host=${HOST}`,
      '/dashboard?embedded=1&shop=[REDACTED_SHOP]&host=[REDACTED_TOKEN]',
    ],
    ['/?hmac=0a1b&session=2c3d&timestamp=17', '/?hmac=[REDACTED_TOKEN]&session=[REDACTED_TOKEN]&timestamp=17'],
    ['/callback?code=4e5f&state=6a7b', '/callback?code=[REDACTED_TOKEN]&state=[REDACTED_TOKEN]'],
    // middleware.ts sends a signed-out visitor to /login with the page in ?redirect=, encoded.
    [
      `/login?redirect=%2Fdashboard%3Fembedded%3D1%26host%3D${HOST}`,
      '/login?redirect=%2Fdashboard%3Fembedded%3D1%26host%3D[REDACTED_TOKEN]',
    ],
  ])('redacts the parameters Shopify opens the app with: %s', (text, expected) => {
    expect(redact(text)).toBe(expected);
  });

  it.each([
    '/products?page=2&tokens_used=5',
    'Request failed: code=500, state=closed, host=api',
    '/products?barcode=123&estate=7',
  ])('keeps what is not a credential: %s', (text) => {
    expect(redact(text)).toBe(text);
  });

  // The hooks run on the page's own thread. An encoded image or header is one long run of these
  // characters, and the time an e-mail address was looked for in it grew with its square.
  it('is quick with a long run of letters and digits', () => {
    const run = 'a1b2'.repeat(12_500);
    const start = performance.now();

    expect(redact(run)).toBe(run);
    expect(performance.now() - start).toBeLessThan(3_000);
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

  // console.error('...', object): when the breadcrumb is recorded, its data still holds the
  // app's own object, which may refer to itself. It is cleaned later, in the event's own copy.
  it('leaves an object the app logged as it is', () => {
    const logged: Record<string, unknown> = { email: 'owner@example.com' };
    logged.self = logged;

    const crumb = stripPiiFromBreadcrumb({
      category: 'console',
      data: { arguments: ['failed for owner@example.com', logged] },
    });

    expect(crumb.data?.arguments[0]).toBe('failed for [REDACTED_EMAIL]');
    expect(crumb.data?.arguments[1]).toBe(logged);
    expect(logged.email).toBe('owner@example.com');
  });
});

describe('stripPiiFromSpan', () => {
  // The slowest interaction of a page view (INP) leaves the browser as a span of its own, not in a
  // transaction. The SDK names it after the element, with its label: here the store badge of a
  // product on /products (components/features/products/ProductRow.tsx).
  const slowestInteraction = (): SpanJSON => ({
    trace_id: 't'.repeat(32),
    span_id: 'b'.repeat(16),
    parent_span_id: 'a'.repeat(16),
    segment_id: 'a'.repeat(16),
    start_timestamp: 1,
    timestamp: 1.24,
    op: 'ui.interaction.click',
    origin: 'auto.http.browser.inp',
    exclusive_time: 240,
    measurements: { inp: { value: 240, unit: 'millisecond' } },
    description: 'span.rounded[title="Connected to Shopify (https://probe-shop.myshopify.com)"]',
    data: {
      'sentry.op': 'ui.interaction.click',
      'sentry.exclusive_time': 240,
      transaction: '/products',
      user: 'owner@example.com',
    },
  });

  it('cleans the label and the data of the slowest interaction, and keeps what was measured', () => {
    expect(stripPiiFromSpan(slowestInteraction())).toEqual({
      ...slowestInteraction(),
      description: 'span.rounded[title="Connected to Shopify (https://[REDACTED_SHOP])"]',
      data: { ...slowestInteraction().data, user: '[REDACTED_EMAIL]' },
    });
  });

  // The SDK hands this hook the spans of a transaction too, before stripPiiFromTransaction.
  it('makes no difference to a transaction, whose spans are cleaned again', () => {
    const event = transaction();
    event.spans = event.spans?.map(stripPiiFromSpan);

    expect(stripPiiFromTransaction(event)).toEqual(stripPiiFromTransaction(transaction()));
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

describe('what the SDK adds to an event (BUG-591)', () => {
  const PATH = `/reset-password?token=not-a-jwt&hmac=0a1b&host=${HOST}&shop=probe-shop.myshopify.com`;
  const CLEAN_PATH =
    '/reset-password?token=[REDACTED_TOKEN]&hmac=[REDACTED_TOKEN]&host=[REDACTED_TOKEN]&shop=[REDACTED_SHOP]';

  it('sends no request body', () => {
    const request = () => ({ url: '/login', data: '{"email":"owner@example.com","password":"hunter2"}' });

    expect(stripPii({ type: undefined, request: request() }).request).toEqual({ url: '/login' });
    expect(stripPiiFromTransaction(transaction({ request: request() })).request).toEqual({ url: '/login' });
  });

  it('drops the headers that sign the request in or say where its visitor is', () => {
    const event = stripPii({
      type: undefined,
      request: {
        headers: {
          authorization: 'Basic b3duZXI6aHVudGVyMg==',
          'proxy-authorization': 'Basic b3duZXI6aHVudGVyMg==',
          cookie: 'ssp_auth=1',
          forwarded: 'for=203.0.113.77;proto=https',
          'x-forwarded-for': '203.0.113.77',
          'x-real-ip': '203.0.113.77',
          'x-vercel-forwarded-for': '203.0.113.77',
          'x-vercel-proxied-for': '203.0.113.77',
          'x-vercel-ip-city': 'Lisbon',
          'cf-connecting-ip': '203.0.113.77',
          'x-forwarded-host': 'app.actualprice.test',
          'x-forwarded-proto': 'https',
          'user-agent': 'probe-agent',
          referer: `https://app.actualprice.test${PATH}`,
        },
      },
    });

    expect(event.request?.headers).toEqual({
      'x-forwarded-host': 'app.actualprice.test',
      'x-forwarded-proto': 'https',
      'user-agent': 'probe-agent',
      referer: `https://app.actualprice.test${CLEAN_PATH}`,
    });
  });

  it('drops the same headers from the data of a server span', () => {
    const data = {
      'http.target': PATH,
      'http.client_ip': '203.0.113.77',
      'http.request.header.x_real_ip': '203.0.113.77',
      'http.request.header.x_vercel_forwarded_for': '203.0.113.77',
      'http.request.header.x_vercel_ip_city': 'Lisbon',
      'http.request.header.forwarded': 'for=203.0.113.77;proto=https',
      'http.request.header.user_agent': 'probe-agent',
      'http.response.status_code': 500,
    };
    const cleaned = stripPiiFromTransaction(
      transaction({
        contexts: { trace: { trace_id: 't'.repeat(32), span_id: 's'.repeat(16), data: { ...data } } },
        spans: [
          {
            trace_id: 't'.repeat(32),
            span_id: 'a'.repeat(16),
            start_timestamp: 1,
            description: `GET ${PATH}`,
            data: { ...data },
          },
        ],
      })
    );

    const expected = {
      'http.target': CLEAN_PATH,
      'http.request.header.user_agent': 'probe-agent',
      'http.response.status_code': 500,
    };
    expect(cleaned.contexts?.trace?.data).toEqual(expected);
    expect(cleaned.spans?.[0].data).toEqual(expected);
    expect(cleaned.spans?.[0].description).toBe(`GET ${CLEAN_PATH}`);
  });

  it('cleans the path Next.js names the failed request with', () => {
    const event = stripPii({
      type: undefined,
      contexts: { nextjs: { request_path: PATH, router_kind: 'App Router', router_path: '/reset-password' } },
    });

    expect(event.contexts?.nextjs).toEqual({
      request_path: CLEAN_PATH,
      router_kind: 'App Router',
      router_path: '/reset-password',
    });
  });

  it.each([
    ['as text', `hmac=0a1b&page=2&host=${HOST}`, 'hmac=[REDACTED_TOKEN]&page=2&host=[REDACTED_TOKEN]'],
    [
      'as pairs',
      [['hmac', '0a1b'], ['page', '2'], ['host', HOST]] as [string, string][],
      [['hmac', '[REDACTED_TOKEN]'], ['page', '2'], ['host', '[REDACTED_TOKEN]']],
    ],
    [
      'as an object',
      { hmac: '0a1b', page: '2', host: HOST },
      { hmac: '[REDACTED_TOKEN]', page: '2', host: '[REDACTED_TOKEN]' },
    ],
  ])('cleans the launch parameters of a query string sent %s', (_shape, query_string, expected) => {
    expect(stripPii({ type: undefined, request: { query_string } }).request?.query_string).toEqual(expected);
  });

  // An unhandled rejection of a plain object arrives in extra.__serialized__, and what the app
  // logged with console.error in the breadcrumb's arguments.
  it('cleans extra data and logged objects at any depth', () => {
    const event = stripPii({
      type: undefined,
      extra: { __serialized__: { email: 'owner@example.com', retry: { link: PATH, attempts: [1, PATH] } } },
      breadcrumbs: [
        {
          category: 'console',
          message: 'failed: [object Object]',
          data: { logger: 'console', arguments: ['failed:', { email: 'owner@example.com', status: 500 }] },
        },
      ],
    });

    expect(event.extra).toEqual({
      __serialized__: { email: '[REDACTED_EMAIL]', retry: { link: CLEAN_PATH, attempts: [1, CLEAN_PATH] } },
    });
    expect(event.breadcrumbs?.[0].data).toEqual({
      logger: 'console',
      arguments: ['failed:', { email: '[REDACTED_EMAIL]', status: 500 }],
    });
  });

  it('drops an entry that is named as a credential, whatever its value looks like', () => {
    const event = stripPii({
      type: undefined,
      request: { headers: { 'x-vercel-oidc-token': 'opaque', host: 'app.actualprice.test' } },
      extra: {
        accessToken: 'opaque',
        form: { new_password: 'hunter2', consumer_secret: 'cs_0a1b', code: 'too_short', tokens_used: 5 },
      },
    });

    expect(event.request?.headers).toEqual({ host: 'app.actualprice.test' });
    expect(event.extra).toEqual({ form: { code: 'too_short', tokens_used: 5 } });
  });

  // The browser SDK gives an error without a stack one frame, with the page's address as its file.
  it('cleans the page address given as the file of a stack frame', () => {
    const bundle = 'https://app.actualprice.test/_next/static/chunks/0a1b.js?dpl=dpl_4e5f';
    const frame = (filename: string) => ({ filename, function: '?', lineno: 1, colno: 2, in_app: true });

    const event = stripPii({
      type: undefined,
      exception: { values: [{ value: 'boom', stacktrace: { frames: [frame(PATH), frame(bundle)] } }] },
    });

    expect(event.exception?.values?.[0].stacktrace?.frames).toEqual([frame(CLEAN_PATH), frame(bundle)]);
  });
});

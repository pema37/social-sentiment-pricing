// frontend/lib/domain/__tests__/embedded.test.ts

import { describe, it, expect, vi } from 'vitest';
import {
  SHOP_DOMAIN_PATTERN,
  checkedShopifyAdminUrl,
  checkedShopifyAuthorizeUrl,
  documentMode,
  embeddedEntryPath,
  isEmbeddedRequest,
  isFramed,
  isShopifyAdminUrl,
  isShopifyAuthorizeUrl,
  isShopifyInstallRequest,
  searchParamsFromPage,
  shopDomainOrNull,
  shopifyInstallUrl,
} from '../embedded';

const SHOP = 'cool-shop.myshopify.com';
const HOST = 'YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvY29vbC1zaG9w';
const AUTHORIZE = 'https://admin.shopify.com/store/cool-shop/oauth/authorize?client_id=abc&scope=read_products&state=s.x';
// The form of appSubscriptionCreate's confirmationUrl in Shopify's examples (admin-graphql, latest).
const CONFIRMATION =
  'https://cool-shop.myshopify.com/admin/charges/166357/1029266982/RecurringApplicationCharge/confirm_recurring_application_charge?signature=BAh7--d4c3';

const BAD_SHOPS: [string, string][] = [
  ['an empty value', ''],
  ['another domain', 'evil.com'],
  ['a myshopify name inside another domain', 'a.myshopify.com.evil.com'],
  ['another domain ending in myshopify.com', 'evilmyshopify.com'],
  ['a scheme', 'https://a.myshopify.com'],
  ['a port', 'a.myshopify.com:443'],
  ['a path', 'a.myshopify.com/admin'],
  ['a deeper subdomain', 'a.b.myshopify.com'],
  ['a leading hyphen', '-a.myshopify.com'],
  ['a trailing dot', 'a.myshopify.com.'],
  ['a trailing newline', 'a.myshopify.com\n'],
  ['a leading space', ' a.myshopify.com'],
  ['an underscore', 'a_b.myshopify.com'],
  ['a name longer than a DNS label', `${'a'.repeat(64)}.myshopify.com`],
  ['a long s', '\u017Fhop.myshopify.com'],
  ['a Kelvin sign', '\u212Aiosk.myshopify.com'],
  ['the admin itself', 'admin.shopify.com'],
];

describe('shopDomainOrNull: the shop pattern', () => {
  it.each([
    ['a plain shop', SHOP, SHOP],
    ['digits', '123-shop.myshopify.com', '123-shop.myshopify.com'],
    ['a one-character name', 'a.myshopify.com', 'a.myshopify.com'],
    ['a 63-character name', `${'a'.repeat(63)}.myshopify.com`, `${'a'.repeat(63)}.myshopify.com`],
    ['upper case, given back in lower case', 'Cool-Shop.MyShopify.COM', SHOP],
  ])('accepts %s', (_label, value, expected) => {
    expect(shopDomainOrNull(value)).toBe(expected);
    expect(SHOP_DOMAIN_PATTERN.test(value)).toBe(true);
  });

  it.each(BAD_SHOPS)('refuses %s', (_label, value) => {
    expect(shopDomainOrNull(value)).toBeNull();
  });

  it.each([null, undefined, 42, ['a.myshopify.com'], { shop: SHOP }])('refuses a value that is not a string: %s', (value) => {
    expect(shopDomainOrNull(value)).toBeNull();
  });
});

describe("documentMode: embedded means framed, or in Shopify's mobile web view", () => {
  const topLevel = (): { self: object; top: object } => {
    const win = {} as { self: object; top: object };
    win.self = win;
    win.top = win;
    return win;
  };

  it('a framed document is embedded', () => {
    const win = { self: {}, top: {} };

    expect(isFramed(win)).toBe(true);
    expect(documentMode(win)).toBe('embedded');
  });

  it('a top-level document is standalone', () => {
    expect(isFramed(topLevel())).toBe(false);
    expect(documentMode(topLevel())).toBe('standalone');
  });

  it('a top level whose URL carries embedded=1, shop and host is still standalone (the URL decides nothing)', () => {
    // documentMode does not look at the URL at all: nothing to pass it but the window.
    expect(documentMode(topLevel())).toBe('standalone');
  });

  it('a top window of another origin that throws when read is taken as framed', () => {
    const win = {
      self: {},
      get top(): unknown {
        throw new DOMException('Blocked a frame with origin', 'SecurityError');
      },
    };

    expect(isFramed(win)).toBe(true);
    expect(documentMode(win)).toBe('embedded');
  });

  // App Bridge's own test: top !== self, or the user agent contains "Unframed" in any case and
  // "MobileWebView" is in the window. Both parts, and nothing else.
  describe("the web view of Shopify's mobile app (a top-level document)", () => {
    const UNFRAMED = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Shopify Mobile/iOS/10.0 (Unframed)';
    const SAFARI = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile/15E148 Safari/604.1';
    const webView = (userAgent: string, extra: object = {}) => Object.assign(topLevel(), extra, { navigator: { userAgent } });

    it.each([UNFRAMED, UNFRAMED.toLowerCase(), UNFRAMED.toUpperCase()])('is embedded, and not framed: %s', (userAgent) => {
      const win = webView(userAgent, { MobileWebView: { postMessage: () => {} } });

      expect(documentMode(win)).toBe('embedded');
      expect(isFramed(win)).toBe(false);
    });

    it('only asks whether MobileWebView is there, not what it is', () => {
      expect(documentMode(webView(UNFRAMED, { MobileWebView: undefined }))).toBe('embedded');
    });

    it.each<[string, string, object]>([
      ['the user agent alone', UNFRAMED, {}],
      ['MobileWebView alone', SAFARI, { MobileWebView: {} }],
      ["Shopify's mobile app without Unframed", 'Shopify Mobile/iOS/10.0', { MobileWebView: {} }],
      ['neither', SAFARI, {}],
    ])('%s is standalone', (_name, userAgent, extra) => {
      expect(documentMode(webView(userAgent, extra))).toBe('standalone');
    });

    it('a framed document is embedded there as anywhere', () => {
      expect(documentMode({ self: {}, top: {}, navigator: { userAgent: SAFARI } })).toBe('embedded');
    });

    it('reads the real window the same way', () => {
      if (typeof window === 'undefined') return;
      vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue(UNFRAMED);
      expect(documentMode(window)).toBe('standalone');
      try {
        Object.defineProperty(window, 'MobileWebView', { configurable: true, value: { postMessage: () => {} } });
        expect(documentMode(window)).toBe('embedded');
      } finally {
        Reflect.deleteProperty(window, 'MobileWebView');
        vi.restoreAllMocks();
      }
    });
  });

  it('without a window (the server render) the mode is unknown', () => {
    expect(documentMode(undefined)).toBe('unknown');
    expect(documentMode(null)).toBe('unknown');
  });

  it('works on the real window of the test environment (top level here)', () => {
    if (typeof window === 'undefined') return;
    expect(documentMode(window)).toBe('standalone');
  });
});

describe('isEmbeddedRequest: the middleware lets the app inside the admin through without the cookie', () => {
  const request = (query: string, secFetchDest: string | null = null) => ({
    searchParams: new URLSearchParams(query),
    secFetchDest,
  });

  it('rule 1: embedded=1 with a shop host', () => {
    expect(isEmbeddedRequest(request(`embedded=1&shop=${SHOP}&host=${HOST}`))).toBe(true);
  });

  it('rule 1 does not need host', () => {
    expect(isEmbeddedRequest(request(`embedded=1&shop=${SHOP}`))).toBe(true);
  });

  it('rule 1 holds for a top-level document too (the client still treats it as standalone)', () => {
    expect(isEmbeddedRequest(request(`embedded=1&shop=${SHOP}`, 'document'))).toBe(true);
  });

  it.each(BAD_SHOPS)('rule 1 refuses %s as the shop', (_label, shop) => {
    const query = new URLSearchParams({ embedded: '1', shop }).toString();
    expect(isEmbeddedRequest(request(query))).toBe(false);
  });

  it.each([
    ['embedded=0', `embedded=0&shop=${SHOP}`],
    ['embedded=true', `embedded=true&shop=${SHOP}`],
    ['no embedded', `shop=${SHOP}&host=${HOST}`],
    ['embedded=1 without a shop', 'embedded=1'],
    ['a first shop that is not one', `embedded=1&shop=evil.com&shop=${SHOP}`],
    ['a first embedded that is not 1', `embedded=0&embedded=1&shop=${SHOP}`],
  ])('rule 1 does not hold with %s', (_label, query) => {
    expect(isEmbeddedRequest(request(query))).toBe(false);
  });

  it('rule 2: Sec-Fetch-Dest iframe, without any parameter', () => {
    expect(isEmbeddedRequest(request('', 'iframe'))).toBe(true);
  });

  it('rule 3: Sec-Fetch-Dest empty (a fetch: client navigation, prefetch)', () => {
    expect(isEmbeddedRequest(request('', 'empty'))).toBe(true);
  });

  it.each(['document', 'frame', 'script', 'image', 'object', 'embed', 'IFRAME', ' iframe', ''])(
    'rule 4: Sec-Fetch-Dest %j without the parameters is not let through',
    (dest) => {
      expect(isEmbeddedRequest(request('', dest))).toBe(false);
    }
  );

  it('rule 4: no Sec-Fetch-Dest and no parameters is not let through', () => {
    expect(isEmbeddedRequest(request('', null))).toBe(false);
    expect(isEmbeddedRequest(request(`shop=${SHOP}`, null))).toBe(false);
  });
});

describe('isShopifyInstallRequest: the top-level install request at "/"', () => {
  const signed = `hmac=abc123&host=${HOST}&shop=${SHOP}&timestamp=1700000000`;

  it('a shop host, hmac and timestamp', () => {
    expect(isShopifyInstallRequest(new URLSearchParams(signed))).toBe(true);
  });

  it.each([
    ['embedded=1', `${signed}&embedded=1`],
    ['no hmac', `host=${HOST}&shop=${SHOP}&timestamp=1700000000`],
    ['an empty hmac', `hmac=&shop=${SHOP}&timestamp=1700000000`],
    ['no timestamp', `hmac=abc123&shop=${SHOP}`],
    ['no shop', 'hmac=abc123&timestamp=1700000000'],
    ['a shop that is not one', 'hmac=abc123&shop=evil.com&timestamp=1700000000'],
  ])('not with %s', (_label, query) => {
    expect(isShopifyInstallRequest(new URLSearchParams(query))).toBe(false);
  });
});

describe('shopifyInstallUrl: the backend install route with the query unchanged', () => {
  const query = `hmac=abc123&host=${HOST}&shop=${SHOP}&timestamp=1700000000`;

  it.each([
    ['https://api.example', `https://api.example/api/v1/integrations/shopify/install?${query}`],
    ['https://api.example/', `https://api.example/api/v1/integrations/shopify/install?${query}`],
    ['http://localhost:8000', `http://localhost:8000/api/v1/integrations/shopify/install?${query}`],
    ['https://api.example/prefix/', `https://api.example/prefix/api/v1/integrations/shopify/install?${query}`],
  ])('from %s', (base, expected) => {
    expect(shopifyInstallUrl(base, query)).toBe(expected);
  });

  it('keeps the query byte for byte', () => {
    const raw = 'shop=a.myshopify.com&hmac=00ff&timestamp=1&host=YQ%3D%3D&x=a+b&x=c';
    expect(shopifyInstallUrl('https://api.example', raw)).toBe(
      `https://api.example/api/v1/integrations/shopify/install?${raw}`
    );
  });

  it.each([
    ['nothing', undefined],
    ['an empty value', ''],
    ['a relative value', '/api'],
    ['another scheme', 'javascript:alert(1)'],
    ['credentials', 'https://user:pass@api.example'],
    ['a query', 'https://api.example?x=1'],
    ['a fragment', 'https://api.example#x'],
  ])('is null for %s as the API base', (_label, base) => {
    expect(shopifyInstallUrl(base, query)).toBeNull();
  });
});

describe('searchParamsFromPage: a page’s searchParams as a query', () => {
  it('keeps every value of every name, repeated names included, and encodes each value once', () => {
    const params = searchParamsFromPage({
      shop: SHOP,
      host: 'YQ==',
      hmac: 'abc',
      timestamp: '1700000000',
      locale: 'en GB',
      x: ['1', '2&y=3'],
      skipped: undefined,
    });

    expect(params.getAll('x')).toEqual(['1', '2&y=3']);
    expect(params.has('skipped')).toBe(false);
    expect(params.toString()).toBe(
      `shop=${SHOP}&host=YQ%3D%3D&hmac=abc&timestamp=1700000000&locale=en+GB&x=1&x=2%26y%3D3`
    );
    // Read back, every value is what was received
    const back = new URLSearchParams(params.toString());
    expect([back.get('host'), back.get('locale'), back.getAll('x')]).toEqual(['YQ==', 'en GB', ['1', '2&y=3']]);
  });
});

describe('embeddedEntryPath: "/" with embedded=1 inside the frame', () => {
  it('goes to the dashboard with embedded=1, the shop and host only', () => {
    const params = new URLSearchParams(`embedded=1&shop=${SHOP}&host=${HOST}&id_token=eyJ.secret.x&hmac=abc&timestamp=1&session=s`);

    expect(embeddedEntryPath(params)).toBe(`/dashboard?embedded=1&shop=${SHOP}&host=${HOST}`);
  });

  it('without host', () => {
    expect(embeddedEntryPath(new URLSearchParams(`embedded=1&shop=${SHOP}`))).toBe(`/dashboard?embedded=1&shop=${SHOP}`);
  });

  it('sends the shop in lower case and encodes host', () => {
    expect(embeddedEntryPath(new URLSearchParams('embedded=1&shop=Cool-Shop.myshopify.com&host=a%26b%3D'))).toBe(
      `/dashboard?embedded=1&shop=${SHOP}&host=a%26b%3D`
    );
  });

  it.each([
    ['no embedded=1', `shop=${SHOP}`],
    ['a shop that is not one', 'embedded=1&shop=evil.com'],
    ['no shop', 'embedded=1'],
  ])('is null with %s', (_label, query) => {
    expect(embeddedEntryPath(new URLSearchParams(query))).toBeNull();
  });
});

describe('checkedShopifyAuthorizeUrl: only Shopify admin’s OAuth authorize page', () => {
  it('accepts the authorize page of a shop in the admin', () => {
    expect(checkedShopifyAuthorizeUrl(AUTHORIZE)).toBe(AUTHORIZE);
    expect(isShopifyAuthorizeUrl(AUTHORIZE)).toBe(true);
  });

  it.each([
    ['http', AUTHORIZE.replace('https:', 'http:')],
    ['another host', 'https://evil.example/store/cool-shop/oauth/authorize?x=1'],
    ['a host ending in the admin', 'https://admin.shopify.com.evil.example/store/cool-shop/oauth/authorize'],
    ['the shop’s own admin host (legacy form)', 'https://cool-shop.myshopify.com/admin/oauth/authorize?x=1'],
    ['credentials', 'https://user@admin.shopify.com/store/cool-shop/oauth/authorize'],
    ['a port', 'https://admin.shopify.com:8443/store/cool-shop/oauth/authorize'],
    ['another admin page', 'https://admin.shopify.com/store/cool-shop/apps/abc'],
    ['a path under authorize', 'https://admin.shopify.com/store/cool-shop/oauth/authorize/x'],
    ['a dot segment', 'https://admin.shopify.com/store/cool-shop/../evil/oauth/authorize'],
    ['no store name', 'https://admin.shopify.com/store//oauth/authorize'],
    ['a leading space', ` ${AUTHORIZE}`],
    ['a tab inside', 'https://admin.shopify.com/store/cool-shop/oauth/\tauthorize'],
    ['javascript', 'javascript:alert(1)'],
    ['a relative path', '/store/cool-shop/oauth/authorize'],
    ['protocol-relative', '//admin.shopify.com/store/cool-shop/oauth/authorize'],
    ['empty', ''],
  ])('refuses %s', (_label, value) => {
    expect(checkedShopifyAuthorizeUrl(value)).toBeNull();
    expect(isShopifyAuthorizeUrl(value)).toBe(false);
  });

  it.each([null, undefined, 1, {}])('refuses a value that is not a string: %s', (value) => {
    expect(checkedShopifyAuthorizeUrl(value)).toBeNull();
  });
});

describe('checkedShopifyAdminUrl: a page of a shop’s Shopify admin', () => {
  it.each([
    ['a billing confirmation URL on the shop’s own admin host', CONFIRMATION],
    ['a page under admin.shopify.com/store/<name>', 'https://admin.shopify.com/store/cool-shop/charges/1/confirm?signature=x'],
    ['the authorize page', AUTHORIZE],
    ['the store’s admin home', 'https://admin.shopify.com/store/cool-shop'],
  ])('accepts %s', (_label, value) => {
    expect(checkedShopifyAdminUrl(value)).toBe(value);
    expect(isShopifyAdminUrl(value)).toBe(true);
  });

  it('gives back the address as the browser reads it', () => {
    expect(checkedShopifyAdminUrl("https://cool-shop.myshopify.com/admin/charges/1?a='b")).toBe(
      'https://cool-shop.myshopify.com/admin/charges/1?a=%27b'
    );
  });

  it.each([
    ['http', CONFIRMATION.replace('https:', 'http:')],
    ['another host', 'https://evil.example/admin/charges/1'],
    ['a shop host inside another domain', 'https://cool-shop.myshopify.com.evil.example/admin/charges/1'],
    ['the shop’s storefront, not its admin', 'https://cool-shop.myshopify.com/products/x'],
    ['a path that only starts like admin', 'https://cool-shop.myshopify.com/administrator'],
    ['admin.shopify.com outside a store', 'https://admin.shopify.com/login'],
    ['a store path prefix only', 'https://admin.shopify.com/storefront/x'],
    ['credentials', 'https://a:b@cool-shop.myshopify.com/admin/charges/1'],
    ['a port', 'https://cool-shop.myshopify.com:444/admin/charges/1'],
    ['shopify.com itself', 'https://shopify.com/admin'],
    ['a trailing newline', `${CONFIRMATION}\n`],
    ['a host not written in lower case', 'https://Cool-Shop.MyShopify.com/admin/charges/1'],
    ['a dot segment out of admin', 'https://cool-shop.myshopify.com/admin/../products/x'],
    ['a backslash', 'https://cool-shop.myshopify.com\\admin\\charges'],
    ['a host the parser maps to another (long s)', 'https://\u017Fhop.myshopify.com/admin/charges/1'],
    ['javascript', 'javascript:window.location="https://cool-shop.myshopify.com/admin"'],
    ['data', 'data:text/html,<script>alert(1)</script>'],
    ['a relative path', '/admin/charges/1'],
  ])('refuses %s', (_label, value) => {
    expect(checkedShopifyAdminUrl(value)).toBeNull();
    expect(isShopifyAdminUrl(value)).toBe(false);
  });
});

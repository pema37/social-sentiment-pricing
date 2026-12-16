// @vitest-environment node
// frontend/__tests__/frame-ancestors.test.ts
//
// BUG-373: who may show the app in a frame. Shopify wants every HTML response to allow
// only the shop that is loading the app and the Shopify admin, chosen per request:
//   frame-ancestors https://<shop>.myshopify.com https://admin.shopify.com;
// and treats a wildcard such as https://*.myshopify.com as a failed review check.
// middleware.ts picks the shop from ?shop=; next.config.ts covers every path with the
// admin only; vercel.json must not add a header that contradicts either.

import { describe, it, expect, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { middleware } from '@/middleware';
import nextConfig from '@/next.config';
import vercelConfig from '@/vercel.json';

// next.config.ts wraps itself in Sentry's build plugin when a DSN is set; the headers
// under test do not depend on it.
vi.mock('@sentry/nextjs', () => ({ withSentryConfig: <T>(config: T): T => config }));

const ORIGIN = 'https://app.example';
const ADMIN_ONLY = 'frame-ancestors https://admin.shopify.com';

function open(path: string, { signedIn = true }: { signedIn?: boolean } = {}) {
  const headers = signedIn ? { cookie: 'ssp_auth=1' } : undefined;
  return middleware(new NextRequest(new URL(path, ORIGIN), { headers }));
}

function withShop(path: string, shop: string): string {
  return `${path}${path.includes('?') ? '&' : '?'}shop=${encodeURIComponent(shop)}`;
}

function directives(csp: string | null): string[] {
  return (csp ?? '')
    .split(';')
    .map((directive) => directive.trim())
    .filter(Boolean);
}

function isFrameAncestors(directive: string): boolean {
  return directive.split(/\s+/)[0].toLowerCase() === 'frame-ancestors';
}

/** Every frame-ancestors directive in a policy (a valid policy has at most one). */
function frameAncestors(csp: string | null): string[] {
  return directives(csp).filter(isFrameAncestors);
}

function cspOf(response: Response): string | null {
  return response.headers.get('content-security-policy');
}

async function configCsp(): Promise<{ source: string; value: string }[]> {
  const rules = (await nextConfig.headers?.()) ?? [];
  return rules.flatMap((rule) =>
    rule.headers
      .filter((header) => header.key.toLowerCase() === 'content-security-policy')
      .map((header) => ({ source: rule.source, value: header.value }))
  );
}

describe('middleware: frame-ancestors for the shop in ?shop=', () => {
  it('allows that shop and the Shopify admin', () => {
    const response = open(withShop('/dashboard', 'cool-shop.myshopify.com'));

    expect(frameAncestors(cspOf(response))).toEqual([
      'frame-ancestors https://cool-shop.myshopify.com https://admin.shopify.com',
    ]);
  });

  it('accepts an upper-case shop and sends it in lower case', () => {
    const response = open(withShop('/integrations', 'Cool-Shop.MyShopify.COM'));

    expect(frameAncestors(cspOf(response))).toEqual([
      'frame-ancestors https://cool-shop.myshopify.com https://admin.shopify.com',
    ]);
  });

  it.each([
    ['digits', '123-shop.myshopify.com'],
    ['a one-character name', 'a.myshopify.com'],
    ['a 63-character name, the longest a DNS label can be', `${'a'.repeat(63)}.myshopify.com`],
  ])('accepts a shop name with %s', (_label, shop) => {
    const response = open(withShop('/dashboard', shop));

    expect(frameAncestors(cspOf(response))).toEqual([
      `frame-ancestors https://${shop} https://admin.shopify.com`,
    ]);
  });

  it('allows only the Shopify admin when there is no shop', () => {
    expect(frameAncestors(cspOf(open('/dashboard')))).toEqual([ADMIN_ONLY]);
  });

  it.each([
    ['an empty shop', ''],
    ['another domain', 'evil.com'],
    ['a myshopify name inside another domain', 'a.myshopify.com.evil.com'],
    ['another domain ending in myshopify.com', 'evilmyshopify.com'],
    ['a path after another domain', 'evil.com/a.myshopify.com'],
    ['a second source after a space', 'a.myshopify.com https://evil.com'],
    ['a space in the name', 'my shop.myshopify.com'],
    ['double quotes', '"a.myshopify.com"'],
    ['a single quote', "a.myshopify.com'"],
    ['a new directive after ";"', 'a.myshopify.com; script-src *'],
    ['a header break', 'a.myshopify.com\r\nSet-Cookie: session=1'],
    ['a trailing newline', 'a.myshopify.com\n'],
    ['a wildcard', '*.myshopify.com'],
    ['a scheme', 'https://a.myshopify.com'],
    ['a port', 'a.myshopify.com:443'],
    ['a deeper subdomain', 'a.b.myshopify.com'],
    ['a leading hyphen', '-a.myshopify.com'],
    ['an empty name', '.myshopify.com'],
    ['a trailing dot', 'a.myshopify.com.'],
    ['an underscore', 'a_b.myshopify.com'],
    ['a name longer than a DNS label', `${'a'.repeat(64)}.myshopify.com`],
    ['a long s, which only Unicode case folding reads as "s"', 'ſhop.myshopify.com'],
    ['a Kelvin sign, which only Unicode case folding reads as "k"', 'Kiosk.myshopify.com'],
    ['the admin itself', 'admin.shopify.com'],
  ])('allows only the Shopify admin for %s', (_label, shop) => {
    const response = open(withShop('/dashboard', shop));

    expect(frameAncestors(cspOf(response))).toEqual([ADMIN_ONLY]);
  });

  it('uses the first ?shop= when there are several', () => {
    const response = open('/dashboard?shop=evil.com&shop=cool-shop.myshopify.com');

    expect(frameAncestors(cspOf(response))).toEqual([ADMIN_ONLY]);
  });
});

describe('middleware: the policy is on every response it gives, and nothing else changes', () => {
  it('a signed-out visitor is still sent to login, and the redirect carries the policy', () => {
    const response = open(withShop('/pricing?tab=rules', 'cool-shop.myshopify.com'), { signedIn: false });
    const location = new URL(response.headers.get('location') ?? '', ORIGIN);

    expect(location.pathname).toBe('/login');
    expect(location.searchParams.get('redirect')).toBe('/pricing?tab=rules&shop=cool-shop.myshopify.com');
    expect(frameAncestors(cspOf(response))).toEqual([
      'frame-ancestors https://cool-shop.myshopify.com https://admin.shopify.com',
    ]);
  });

  it('a signed-in user who opens /login still goes to the dashboard, with the policy', () => {
    const response = open('/login');

    expect(response.headers.get('location')).toBe(`${ORIGIN}/dashboard`);
    expect(frameAncestors(cspOf(response))).toEqual([ADMIN_ONLY]);
  });

  it('a public page opens for a signed-out visitor, with the policy', () => {
    const response = open(
      withShop('/integrations/claim?integration_id=7f3c&platform=shopify', 'cool-shop.myshopify.com'),
      { signedIn: false }
    );

    expect(response.headers.get('location')).toBeNull();
    expect(response.headers.get('x-middleware-next')).toBe('1');
    expect(frameAncestors(cspOf(response))).toEqual([
      'frame-ancestors https://cool-shop.myshopify.com https://admin.shopify.com',
    ]);
  });

  it('sends exactly the next.config.ts policy when there is no shop', async () => {
    const [config] = await configCsp();

    expect(cspOf(open('/dashboard'))).toBe(config.value);
  });

  it('changes nothing but frame-ancestors when there is a shop', async () => {
    const [config] = await configCsp();
    const csp = cspOf(open(withShop('/dashboard', 'cool-shop.myshopify.com')));

    expect(directives(csp).filter((d) => !isFrameAncestors(d))).toEqual(
      directives(config.value).filter((d) => !isFrameAncestors(d))
    );
  });
});

describe('next.config.ts headers()', () => {
  it('has one Content-Security-Policy, on every path, so the paths the middleware skips are covered', async () => {
    const policies = await configCsp();

    expect(policies.map((policy) => policy.source)).toEqual(['/:path*']);
  });

  it('lets only the Shopify admin frame the app: no wildcard, no shop', async () => {
    const [config] = await configCsp();

    expect(frameAncestors(config.value)).toEqual([ADMIN_ONLY]);
  });

  it('has no header value with a wildcard frame-ancestors source', async () => {
    const rules = (await nextConfig.headers?.()) ?? [];
    const sources = rules
      .flatMap((rule) => rule.headers)
      .flatMap((header) => frameAncestors(header.value))
      .flatMap((directive) => directive.split(/\s+/).slice(1));

    expect(sources.length).toBeGreaterThan(0);
    expect(sources.filter((source) => source.includes('*'))).toEqual([]);
  });
});

describe('vercel.json headers', () => {
  const vercelHeaders = vercelConfig.headers.flatMap((rule) => rule.headers);

  it('sends no X-Frame-Options, which would contradict frame-ancestors for the Shopify admin', () => {
    expect(vercelHeaders.filter((header) => header.key.toLowerCase() === 'x-frame-options')).toEqual([]);
  });

  it('sends no Content-Security-Policy of its own', () => {
    expect(
      vercelHeaders.filter((header) => header.key.toLowerCase().startsWith('content-security-policy'))
    ).toEqual([]);
  });
});

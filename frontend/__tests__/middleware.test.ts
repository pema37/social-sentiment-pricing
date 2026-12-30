// @vitest-environment node
// frontend/__tests__/middleware.test.ts
//
// The auth guard, driven with real NextRequest objects. It runs in Node's environment
// because next/server builds on the platform's own Request and Headers classes.

import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { middleware } from '@/middleware';

const ORIGIN = 'https://app.example';
const CLAIM = '/integrations/claim?integration_id=7f3c&platform=shopify';

function visit(path: string, { signedIn }: { signedIn: boolean }) {
  const headers = signedIn ? { cookie: 'ssp_auth=1' } : undefined;
  return middleware(new NextRequest(new URL(path, ORIGIN), { headers }));
}

function location(response: Response): URL | null {
  const value = response.headers.get('location');
  return value ? new URL(value) : null;
}

describe('middleware: a signed-in user who opens /login', () => {
  it('goes where ?redirect= asks, query string included', () => {
    const target = location(visit(`/login?redirect=${encodeURIComponent(CLAIM)}`, { signedIn: true }));

    expect(target?.origin).toBe(ORIGIN);
    expect(target ? target.pathname + target.search : null).toBe(CLAIM);
  });

  it.each([
    ['no redirect', '/login'],
    ['a redirect to another site', `/login?redirect=${encodeURIComponent('https://evil.example')}`],
    ['a protocol-relative redirect', `/login?redirect=${encodeURIComponent('//evil.example')}`],
    ['a redirect back to login', `/login?redirect=${encodeURIComponent('/login')}`],
  ])('goes to the dashboard with %s', (_label, path) => {
    const target = location(visit(path, { signedIn: true }));

    expect(target?.href).toBe(`${ORIGIN}/dashboard`);
  });
});

describe('middleware: a signed-out user', () => {
  it('is sent to login with the page to come back to, query string included', () => {
    const target = location(visit('/pricing?tab=rules', { signedIn: false }));

    expect(target?.pathname).toBe('/login');
    expect(target?.searchParams.get('redirect')).toBe('/pricing?tab=rules');
  });

  it('can open the claim page, which handles its own sign-in', () => {
    const response = visit(CLAIM, { signedIn: false });

    expect(location(response)).toBeNull();
  });

  it('can open the link that confirms an email address (BUG-914)', () => {
    expect(location(visit('/confirm-email?token=header.payload.signature', { signedIn: false }))).toBeNull();
  });

  it('can open the login page', () => {
    expect(location(visit(`/login?redirect=${encodeURIComponent(CLAIM)}`, { signedIn: false }))).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// The app inside the Shopify admin (design R9 4.3; lib/domain/embedded.ts)
// ---------------------------------------------------------------------------

const SHOP = 'cool-shop.myshopify.com';
const HOST = 'YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvY29vbC1zaG9w';
const API = 'https://api.example';

function request(path: string, headers: Record<string, string> = {}) {
  return middleware(new NextRequest(new URL(path, ORIGIN), { headers }));
}

function frameAncestorsOf(response: Response): string | undefined {
  return (response.headers.get('content-security-policy') ?? '')
    .split(';')
    .map((directive) => directive.trim())
    .find((directive) => directive.startsWith('frame-ancestors'));
}

function passedThrough(response: Response): boolean {
  return location(response) === null && response.headers.get('x-middleware-next') === '1';
}

describe('middleware: the app inside the Shopify admin has no cookie', () => {
  it('embedded=1 with a shop passes, and the frame-ancestors is that shop’s', () => {
    const response = request(`/dashboard?embedded=1&shop=${SHOP}&host=${HOST}`);

    expect(passedThrough(response)).toBe(true);
    expect(frameAncestorsOf(response)).toBe(`frame-ancestors https://${SHOP} https://admin.shopify.com`);
  });

  it('embedded=1 with a shop passes without host as well', () => {
    expect(passedThrough(request(`/pricing?embedded=1&shop=${SHOP}`))).toBe(true);
  });

  it('a frame’s document (Sec-Fetch-Dest: iframe) passes without the parameters', () => {
    const response = request('/pricing', { 'sec-fetch-dest': 'iframe' });

    expect(passedThrough(response)).toBe(true);
    expect(frameAncestorsOf(response)).toBe('frame-ancestors https://admin.shopify.com');
  });

  it('a fetch (Sec-Fetch-Dest: empty: client navigation, prefetch) passes', () => {
    expect(passedThrough(request('/products?tab=all', { 'sec-fetch-dest': 'empty' }))).toBe(true);
  });

  it('a top-level document without the cookie is still sent to login', () => {
    const target = location(request('/pricing?tab=rules', { 'sec-fetch-dest': 'document' }));

    expect(target?.pathname).toBe('/login');
    expect(target?.searchParams.get('redirect')).toBe('/pricing?tab=rules');
  });

  it.each([
    ['a shop that is not one', '/dashboard?embedded=1&shop=evil.example'],
    ['embedded=1 without a shop', '/dashboard?embedded=1'],
    ['a shop without embedded=1', `/dashboard?shop=${SHOP}&host=${HOST}`],
    ['embedded=0', `/dashboard?embedded=0&shop=${SHOP}`],
  ])('%s, without the cookie, is still sent to login', (_label, path) => {
    expect(location(request(path))?.pathname).toBe('/login');
    expect(location(request(path, { 'sec-fetch-dest': 'document' }))?.pathname).toBe('/login');
  });

  it.each(['script', 'image', 'frame', 'IFRAME'])('Sec-Fetch-Dest %s without the cookie is still sent to login', (dest) => {
    expect(location(request('/pricing', { 'sec-fetch-dest': dest }))?.pathname).toBe('/login');
  });

  it('a signed-in user is let through as before', () => {
    expect(passedThrough(request('/pricing', { cookie: 'ssp_auth=1', 'sec-fetch-dest': 'document' }))).toBe(true);
  });
});

describe('middleware: Shopify’s top-level install request at "/" goes to the backend', () => {
  const SIGNED = `hmac=00ff9a&host=${HOST}&shop=${SHOP}&timestamp=1700000000`;

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it.each([
    ['signed out', {}],
    ['signed in', { cookie: 'ssp_auth=1' }],
  ])('%s: to the install route with the query unchanged', (_label, headers) => {
    const response = request(`/?${SIGNED}`, headers);

    expect(response.status).toBe(302);
    expect(response.headers.get('location')).toBe(`${API}/api/v1/integrations/shopify/install?${SIGNED}`);
    expect(frameAncestorsOf(response)).toBe(`frame-ancestors https://${SHOP} https://admin.shopify.com`);
  });

  it('keeps every parameter as it came, in its order, repeated names and encodings included', () => {
    const query = `shop=${SHOP}&timestamp=1700000000&locale=en%20GB&host=YQ%3D%3D&x=1&x=2&hmac=ab`;

    const target = request(`/?${query}`).headers.get('location');

    expect(target).toBe(`${API}/api/v1/integrations/shopify/install?${query}`);
    const forwarded = new URL(target ?? '').searchParams;
    expect([forwarded.get('hmac'), forwarded.get('timestamp'), forwarded.get('host'), forwarded.get('shop')]).toEqual([
      'ab',
      '1700000000',
      'YQ==',
      SHOP,
    ]);
    expect(forwarded.getAll('x')).toEqual(['1', '2']);
  });

  it('with embedded=1 it is not forwarded: the frame stays on the frontend', () => {
    const response = request(`/?${SIGNED}&embedded=1`);

    expect(passedThrough(response)).toBe(true);
  });

  it.each([
    ['no hmac', `/?host=${HOST}&shop=${SHOP}&timestamp=1700000000`],
    ['no timestamp', `/?hmac=00ff&shop=${SHOP}`],
    ['a shop that is not one', '/?hmac=00ff&shop=evil.example&timestamp=1700000000'],
  ])('with %s it is not forwarded', (_label, path) => {
    expect(location(request(path))?.origin).toBe(ORIGIN);
  });

  it('only at "/": another page with the same query is not forwarded', () => {
    expect(location(request(`/dashboard?${SIGNED}`))?.pathname).toBe('/login');
  });

  it('without NEXT_PUBLIC_API_URL it is not forwarded (a signed-out visitor goes to login)', () => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', '');

    expect(location(request(`/?${SIGNED}`))?.pathname).toBe('/login');
  });
});

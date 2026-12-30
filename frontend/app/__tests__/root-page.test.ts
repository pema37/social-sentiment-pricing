// @vitest-environment node
// frontend/app/__tests__/root-page.test.ts
//
// The root page (app/page.tsx): Shopify's top-level install request is forwarded to the
// backend's install route with every parameter; inside the admin's frame (embedded=1) it
// goes to the dashboard; everyone else to login. next/navigation's redirect() throws to
// end the render; the mock throws a marker that carries the target.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

class Redirected extends Error {
  constructor(readonly target: string) {
    super(`redirect to ${target}`);
  }
}

vi.mock('next/navigation', () => ({
  redirect: (target: string): never => {
    throw new Redirected(target);
  },
}));

import Home from '../page';

const API = 'https://api.example';
const SHOP = 'cool-shop.myshopify.com';
const HOST = 'YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvY29vbC1zaG9w==';
const INSTALL = `${API}/api/v1/integrations/shopify/install`;

type Params = Record<string, string | string[] | undefined>;

async function targetOf(params: Params): Promise<string> {
  try {
    await Home({ searchParams: Promise.resolve(params) });
  } catch (error) {
    if (error instanceof Redirected) return error.target;
    throw error;
  }
  throw new Error('the page rendered instead of redirecting');
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('root page: Shopify’s top-level install request', () => {
  // As a Next page receives them: decoded values.
  const SIGNED: Params = { hmac: '00ff9a', host: HOST, shop: SHOP, timestamp: '1700000000' };

  it('goes to the backend’s install route with hmac, timestamp, host and shop', async () => {
    const target = new URL(await targetOf(SIGNED));

    expect(`${target.origin}${target.pathname}`).toBe(INSTALL);
    expect(Object.fromEntries(target.searchParams)).toEqual(SIGNED);
  });

  it('carries every parameter, values encoded once, repeated names kept', async () => {
    const params: Params = { ...SIGNED, locale: 'en GB', session: 'a&b=c', x: ['1', '2'] };

    const target = await targetOf(params);

    expect(target).toBe(
      `${INSTALL}?hmac=00ff9a&host=${HOST.replace(/=/g, '%3D')}&shop=${SHOP}&timestamp=1700000000&locale=en+GB&session=a%26b%3Dc&x=1&x=2`
    );
    const forwarded = new URL(target).searchParams;
    expect([forwarded.get('host'), forwarded.get('locale'), forwarded.get('session'), forwarded.getAll('x')]).toEqual([
      HOST,
      'en GB',
      'a&b=c',
      ['1', '2'],
    ]);
  });

  it.each(['', 'api.example'])('fails loudly when NEXT_PUBLIC_API_URL is not an address: "%s"', async (value) => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', value);

    await expect(targetOf(SIGNED)).rejects.toThrow(
      'NEXT_PUBLIC_API_URL environment variable is not set, or not an http(s) address'
    );
  });
});

describe('root page: inside the admin’s frame (embedded=1)', () => {
  it('is not forwarded: the dashboard, with embedded=1, the shop and host only', async () => {
    const target = await targetOf({
      embedded: '1',
      hmac: '00ff9a',
      host: HOST,
      id_token: 'eyJhbGciOiJIUzI1NiJ9.secret.sig',
      shop: SHOP,
      timestamp: '1700000000',
    });

    expect(target).toBe(`/dashboard?embedded=1&shop=${SHOP}&host=${encodeURIComponent(HOST)}`);
  });
});

describe('root page: everyone else goes to login', () => {
  it.each<[string, Params]>([
    ['no parameters', {}],
    ['a shop alone (not a signed request: the backend would refuse it)', { shop: SHOP }],
    ['no hmac', { shop: SHOP, timestamp: '1700000000' }],
    ['a shop that is not one', { shop: 'evil.example', hmac: 'ab', timestamp: '1' }],
    ['a shop that is not one, with embedded=1', { shop: 'evil.example', embedded: '1' }],
  ])('%s', async (_label, params) => {
    expect(await targetOf(params)).toBe('/login');
  });
});

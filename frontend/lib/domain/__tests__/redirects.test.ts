// frontend/lib/domain/__tests__/redirects.test.ts

import { describe, it, expect } from 'vitest';
import {
  DEFAULT_AFTER_LOGIN,
  afterLoginPath,
  loginPathFor,
  safeRedirectPath,
} from '@/lib/domain/redirects';

const CLAIM = '/integrations/claim?integration_id=7f3c&platform=shopify';

function redirectOf(loginPath: string): string | null {
  const url = new URL(loginPath, 'https://app.example');
  expect(url.pathname).toBe('/login');
  return url.searchParams.get('redirect');
}

describe('loginPathFor', () => {
  it('asks login to come back to the page, query string included', () => {
    expect(redirectOf(loginPathFor(CLAIM))).toBe(CLAIM);
  });

  it('keeps extra parameters for the login page', () => {
    const path = loginPathFor(CLAIM, { expired: 'true' });
    const url = new URL(path, 'https://app.example');
    expect(url.searchParams.get('expired')).toBe('true');
    expect(url.searchParams.get('redirect')).toBe(CLAIM);
  });

  it.each([
    ['nothing', null],
    ['an empty value', ''],
    ['another site', 'https://evil.example/integrations/claim?integration_id=1'],
    ['a protocol-relative URL', '//evil.example'],
    ['the login page itself', '/login?redirect=/dashboard'],
    ['the register page', '/register'],
    ['a page under login', '/login/anything'],
  ])('leaves out %s', (_label, target) => {
    expect(loginPathFor(target)).toBe('/login');
    expect(loginPathFor(target, { registered: 'true' })).toBe('/login?registered=true');
  });

  it('keeps a path that only starts like an auth page', () => {
    expect(redirectOf(loginPathFor('/registered-stores'))).toBe('/registered-stores');
  });
});

describe('afterLoginPath', () => {
  it('goes where the redirect asks when it is a path on this site', () => {
    expect(afterLoginPath(CLAIM)).toBe(CLAIM);
  });

  it.each([
    ['nothing', null],
    ['another site', 'https://evil.example'],
    ['the login page (a loop)', '/login'],
    ['the login page with its own redirect', '/login?redirect=/pricing'],
    ['the register page', '/register?redirect=/pricing'],
  ])('goes to the dashboard for %s', (_label, redirect) => {
    expect(afterLoginPath(redirect)).toBe(DEFAULT_AFTER_LOGIN);
  });
});

describe('safeRedirectPath', () => {
  describe('paths on this site are kept', () => {
    it.each([
      '/dashboard',
      '/products',
      '/integrations/claim?integration_id=7f3c&platform=shopify',
      '/pricing?tab=rules&page=2',
      '/products#top',
      '/settings/billing?shop=my-store.myshopify.com',
      // An encoded backslash is an ordinary path character, not a host separator.
      '/%5Cevil.example',
      // A URL inside the query string does not make the target external.
      '/integrations?next=https://evil.example',
    ])('%s', (path) => {
      expect(safeRedirectPath(path)).toBe(path);
    });

    it('normalises dot segments that stay on the site', () => {
      expect(safeRedirectPath('/products/../pricing?tab=rules')).toBe('/pricing?tab=rules');
    });
  });

  describe('anything else gives the fallback', () => {
    it.each([
      ['nothing', null],
      ['undefined', undefined],
      ['an empty value', ''],
      ['an absolute https URL', 'https://evil.example/login'],
      ['an absolute http URL', 'http://evil.example'],
      ['a protocol-relative URL', '//evil.example/path'],
      ['a backslash host', '/\\evil.example'],
      ['a double backslash host', '\\\\evil.example'],
      ['a slash-backslash-slash host', '/\\/evil.example'],
      ['a javascript URL', 'javascript:alert(1)'],
      ['a data URL', 'data:text/html,<script>alert(1)</script>'],
      ['a bare host', 'evil.example'],
      ['a relative path', 'pricing/rules'],
      ['a tab that parsers drop', '/\t/evil.example'],
      ['a line feed that parsers drop', '/\n/evil.example'],
      ['a carriage return', '/dashboard\r\nSet-Cookie: x=1'],
      ['dot segments that normalise to another host', '/..//evil.example'],
      ['deeper dot segments that normalise to another host', '/a/b/../..//evil.example'],
      ['backslash dot segments', '/a/..\\/evil.example'],
      ['a backslash further on in the path', '/pricing\\rules'],
      ['a backslash in the query string', '/products?search=a\\b'],
    ])('%s', (_label, value) => {
      expect(safeRedirectPath(value)).toBe(DEFAULT_AFTER_LOGIN);
    });

    it('uses the fallback it is given', () => {
      expect(safeRedirectPath('https://evil.example', '')).toBe('');
      expect(safeRedirectPath(null, '/integrations')).toBe('/integrations');
    });
  });

  it('never returns a value that a browser resolves to another origin', () => {
    const here = 'https://app.example';
    const candidates = [
      '/dashboard',
      '//evil.example',
      '/\\evil.example',
      '/..//evil.example',
      '/a/..//evil.example',
      '/a/..\\/evil.example',
      '/\t/evil.example',
      'https://evil.example',
      '/%2F%2Fevil.example',
      '/.//evil.example',
      '/;//evil.example',
      '/?//evil.example',
      '/#//evil.example',
    ];
    for (const candidate of candidates) {
      const target = safeRedirectPath(candidate);
      expect(new URL(target, here).origin, candidate).toBe(here);
    }
  });
});

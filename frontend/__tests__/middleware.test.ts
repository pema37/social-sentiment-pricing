// @vitest-environment node
// frontend/__tests__/middleware.test.ts
//
// The auth guard, driven with real NextRequest objects. It runs in Node's environment
// because next/server builds on the platform's own Request and Headers classes.

import { describe, it, expect } from 'vitest';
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

  it('can open the login page', () => {
    expect(location(visit(`/login?redirect=${encodeURIComponent(CLAIM)}`, { signedIn: false }))).toBeNull();
  });
});

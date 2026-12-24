// frontend/lib/domain/__tests__/navigation.test.ts

import { describe, it, expect } from 'vitest';
import { activeMenuHref } from '@/lib/domain/navigation';

const MENU = ['/dashboard', '/analytics', '/analytics/audit', '/products', '/competitors', '/competitors/launches', '/alerts', '/alerts/crisis', '/pricing', '/pricing/rules', '/settings'];

describe('activeMenuHref', () => {
  it.each([
    // the page of an entry
    ['/products', '/products'],
    ['/alerts', '/alerts'],
    // a page under it
    ['/products/42/edit', '/products'],
    ['/alerts/settings', '/alerts'],
    ['/pricing/recommendations/7', '/pricing'],
    ['/analytics/market', '/analytics'],
    // two entries fit: the longer one
    ['/alerts/crisis', '/alerts/crisis'],
    ['/competitors/launches', '/competitors/launches'],
    ['/analytics/audit', '/analytics/audit'],
    ['/pricing/rules/new', '/pricing/rules'],
  ])('%s belongs to %s', (pathname, href) => {
    expect(activeMenuHref(pathname, MENU)).toBe(href);
    expect(activeMenuHref(pathname, [...MENU].reverse())).toBe(href);
  });

  it.each(['/', '/productsearch', '/support', '', null, undefined])('%s belongs to no entry', (pathname) => {
    expect(activeMenuHref(pathname, MENU)).toBeNull();
  });

  it('takes the shorter entry when the longer one is not in the menu', () => {
    // "Billing" is in the embedded menu only
    expect(activeMenuHref('/settings/billing', ['/settings', '/settings/billing'])).toBe('/settings/billing');
    expect(activeMenuHref('/settings/billing', ['/settings'])).toBe('/settings');
  });
});

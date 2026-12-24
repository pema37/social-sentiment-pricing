// frontend/components/layout/__tests__/sidebar-menu.test.tsx

/**
 * The entries of the Sidebar, which one is marked, and where a click leads.
 *
 * Until 2026-12-23:
 * - "Competitors" was missing: a commit of 2026-03-23 put "Launch Detector" in its place.
 * - "API Keys" led to a page that only says "coming soon", with a button that does nothing.
 * - A click on the entry of the section a merchant was in did nothing: from /products/42,
 *   "Products" did not lead back to the list.
 * - On /alerts/crisis both "Alerts" and "Crisis Detector" were marked as the current page.
 * Until 2026-12-24 "Products" was announced as the current page (aria-current) on /products/42 too.
 *
 * Real Sidebar and auth store; next/navigation, next/link (a plain link that records whether the
 * Sidebar stopped the click) and the Shopify context are stand-ins.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { ComponentProps } from 'react';

const mocks = vi.hoisted(() => ({
  pathname: '/dashboard',
  isEmbedded: false,
  clicks: [] as { href: string; stopped: boolean }[],
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => mocks.pathname,
}));

vi.mock('next/link', () => ({
  default: ({ href, onClick, ...rest }: ComponentProps<'a'>) => (
    <a
      {...rest}
      href={href}
      onClick={(event) => {
        onClick?.(event);
        mocks.clicks.push({ href: String(href), stopped: event.defaultPrevented });
        event.preventDefault(); // jsdom cannot navigate
      }}
    />
  ),
}));

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: mocks.isEmbedded, shopDomain: null }),
}));

import { Sidebar } from '@/components/layout/Sidebar';

const entry = (name: string) => screen.getByRole('link', { name });
/** Each marked entry, with how a screen reader is told: 'page' for the open page, 'true' for the section it is in. */
const markedEntries = () =>
  screen.getAllByRole('link').filter((link) => link.hasAttribute('aria-current')).map((link) => [link.textContent, link.getAttribute('aria-current')]);

function openAt(pathname: string) {
  mocks.pathname = pathname;
  const onLinkClick = vi.fn();
  render(<Sidebar onLinkClick={onLinkClick} />);
  return onLinkClick;
}

describe('Sidebar: the menu', () => {
  beforeEach(() => {
    mocks.pathname = '/dashboard';
    mocks.isEmbedded = false;
    mocks.clicks.length = 0;
  });

  it('leads to the competitors, next to the launch detector', () => {
    openAt('/dashboard');

    expect(entry('Competitors').getAttribute('href')).toBe('/competitors');
    expect(entry('Launch Detector').getAttribute('href')).toBe('/competitors/launches');
  });

  it('has no entry for a page that is not built yet', () => {
    openAt('/dashboard');

    expect(screen.queryByRole('link', { name: 'API Keys' })).toBeNull();
  });

  it.each([
    ['/products/42', 'Products', '/products'],
    ['/competitors/7', 'Competitors', '/competitors'],
    ['/pricing/rules/new', 'Rules', '/pricing/rules'],
    ['/integrations/9', 'Integrations', '/integrations'],
    ['/settings/profile', 'Settings', '/settings'],
  ])('leads from %s back to %s', (pathname, name, href) => {
    const onLinkClick = openAt(pathname);

    fireEvent.click(entry(name));

    expect(mocks.clicks).toEqual([{ href, stopped: false }]);
    expect(onLinkClick).toHaveBeenCalled();
  });

  it('does not load the open page again, and closes the mobile menu', () => {
    const onLinkClick = openAt('/products');

    fireEvent.click(entry('Products'));

    expect(mocks.clicks).toEqual([{ href: '/products', stopped: true }]);
    expect(onLinkClick).toHaveBeenCalled();
  });

  it.each([
    ['/alerts/crisis', 'Crisis Detector', 'page'],
    ['/alerts/settings', 'Alerts', 'true'],
    ['/competitors', 'Competitors', 'page'],
    ['/competitors/launches', 'Launch Detector', 'page'],
    ['/competitors/7', 'Competitors', 'true'],
    ['/products/42', 'Products', 'true'],
    ['/sentiment/trust', 'Trust Scoring', 'page'],
    ['/pricing/recommendations/3', 'Recommendations', 'true'],
    ['/settings/billing', 'Settings', 'true'],
  ])('marks one entry on %s: %s (%s)', (pathname, name, current) => {
    openAt(pathname);

    expect(markedEntries()).toEqual([[name, current]]);
  });

  it('marks Billing inside the Shopify admin, where it has an entry', () => {
    mocks.isEmbedded = true;
    openAt('/settings/billing');

    expect(markedEntries()).toEqual([['Billing', 'page']]);
  });
});

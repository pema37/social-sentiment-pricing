// frontend/lib/domain/navigation.ts

/**
 * The menu entry the open page belongs to: the entry's own page, or the longest entry the page
 * lies under ("/products" for "/products/42"; "/alerts/crisis", not "/alerts", for
 * "/alerts/crisis"). null when it belongs to none.
 */
export function activeMenuHref(pathname: string | null | undefined, hrefs: readonly string[]): string | null {
  if (!pathname) return null;
  return hrefs
    .filter((href) => pathname === href || pathname.startsWith(`${href}/`))
    .reduce<string | null>((longest, href) => (longest !== null && longest.length >= href.length ? longest : href), null);
}

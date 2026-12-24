// frontend/lib/domain/product-store-link.ts

/**
 * Whether a product's price comes from its store, as the product data tells it. Pure functions.
 *
 * PATCH /api/v1/products/{id} answers 409 to a new price for such a product: one with a link
 * that has sync enabled to a store of the owner that is ACTIVE, ERROR or PAUSED (backend
 * ProductService._price_comes_from_a_store). A store the merchant disconnected keeps its links,
 * sync enabled and all; it does not count, and the price can be changed. GET /api/v1/products and
 * GET /api/v1/products/{id} send the links (Product.platforms_linked), each with sync_enabled
 * and its store's integration_status. priceComesFromStore has to count the links the backend
 * counts: backend/tests/integration_security/test_r3b_small_c_product_links.py checks a copy of
 * this rule against the 409.
 *
 * BUG-527 (2026-12-21, 2026-12-23): for such a product, "Apply" on a price suggestion is not
 * offered, and STORE_PRICE_NOTICE takes its place.
 *
 * linkedStores says where a product is sold, for the products list. A product none of whose stores
 * is connected is what the list's filter calls unlinked: the API applies that rule to the whole
 * list (ProductService._is_of_platform).
 */

import type { IntegrationStatus, Product } from '@/types';

/** A product's store links, as GET /api/v1/products and GET /api/v1/products/{id} send them. */
export type ProductStoreLinks = Product['platforms_linked'];

/** The states of a store that owns the price of the products it is linked to with sync on. */
const PRICE_OWNING_STATUSES: readonly IntegrationStatus[] = ['active', 'error', 'paused'];

/** What takes the place of "Apply" for a product whose price comes from its store. */
export const STORE_PRICE_NOTICE = "This product's price comes from your store. Change it in your store.";

/**
 * True when the product has a link with sync on to a store in one of PRICE_OWNING_STATUSES; a
 * link whose store's state is not told counts too. False without links, or with none sent.
 */
export function priceComesFromStore(links: ProductStoreLinks | null | undefined): boolean {
  if (!Array.isArray(links)) return false;
  return links.some(
    (link) =>
      link !== null &&
      typeof link === 'object' &&
      link.sync_enabled === true &&
      (link.integration_status == null || PRICE_OWNING_STATUSES.includes(link.integration_status))
  );
}

/** A store a product is linked to. A product has one link per variant; its store is here once. */
export interface LinkedStore {
  platform: string;
  store_url?: string | null;
  /** False for a store the merchant disconnected: its links stay. */
  connected: boolean;
  /** Whether sync is on for any of the product's links to it. */
  sync_enabled: boolean;
}

/** The product's stores, each once, in the order of their first links. */
export function linkedStores(links: ProductStoreLinks | null | undefined): LinkedStore[] {
  const stores = new Map<string, LinkedStore>();
  for (const { platform, store_url, sync_enabled, integration_status } of links ?? []) {
    const key = JSON.stringify([platform, store_url]);
    const store = stores.get(key) ?? { platform, store_url, connected: false, sync_enabled: false };
    store.connected ||= integration_status !== 'disconnected';
    store.sync_enabled ||= sync_enabled;
    stores.set(key, store);
  }
  return [...stores.values()];
}

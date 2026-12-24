// frontend/lib/domain/__tests__/product-store-link.test.ts

/**
 * BUG-527 (fe-b, 2026-12-21): PATCH /products/{id} answers 409 to a new price for a product
 * whose price comes from its store (backend ProductService._price_comes_from_a_store: a link
 * with sync enabled to a store that is ACTIVE, ERROR or PAUSED). The product data tells the
 * links, and for each whether sync is on and, since small-c (2026-12-23), the store's state
 * (Product.platforms_linked). The rule here has to count exactly the links the backend counts:
 * backend/tests/integration_security/test_r3b_small_c_product_links.py checks a copy of it against
 * the 409; a change made only here is caught by the cases below.
 */

import { describe, it, expect } from 'vitest';
import {
  STORE_PRICE_NOTICE,
  linkedStores,
  priceComesFromStore,
} from '@/lib/domain/product-store-link';
import type { IntegrationStatus } from '@/types';

/** A link whose store's state is not told. */
const link = (sync_enabled: boolean, platform = 'shopify') => ({
  platform,
  store_url: 'demo.myshopify.com',
  external_price: 24.99,
  sync_enabled,
});

/** A link as the backend sends it now. */
const linkTo = (integration_status: IntegrationStatus | null, sync_enabled = true) => ({
  ...link(sync_enabled),
  integration_status,
});

describe('priceComesFromStore', () => {
  it('is true for a product with a link that has sync on', () => {
    expect(priceComesFromStore([link(true)])).toBe(true);
  });

  it('is true when any one of several links has sync on', () => {
    expect(priceComesFromStore([link(false, 'woocommerce'), link(true)])).toBe(true);
  });

  it('is false for links that all have sync off (the store did not have the product)', () => {
    expect(priceComesFromStore([link(false), link(false, 'woocommerce')])).toBe(false);
  });

  it('is false for a product without links, and when the data has none', () => {
    expect(priceComesFromStore([])).toBe(false);
    expect(priceComesFromStore(undefined)).toBe(false);
    expect(priceComesFromStore(null)).toBe(false);
  });

  it('does not count a link whose sync_enabled is missing or not a boolean', () => {
    const odd = [{ platform: 'shopify', sync_enabled: 'true' }, { platform: 'shopify' }, null] as unknown as Parameters<
      typeof priceComesFromStore
    >[0];
    expect(priceComesFromStore(odd)).toBe(false);
  });

  describe("the store's state (small-c, 2026-12-23)", () => {
    it.each<IntegrationStatus>(['active', 'error', 'paused'])(
      'counts a link with sync on to a store in state "%s": the backend refuses the price',
      (status) => {
        expect(priceComesFromStore([linkTo(status)])).toBe(true);
      }
    );

    it('does not count a link to a store the merchant disconnected, though its sync is still on', () => {
      expect(priceComesFromStore([linkTo('disconnected')])).toBe(false);
    });

    it.each<IntegrationStatus>(['active', 'error', 'paused', 'disconnected'])(
      'does not count a link with sync off, the store being "%s"',
      (status) => {
        expect(priceComesFromStore([linkTo(status, false)])).toBe(false);
      }
    );

    it('counts a link whose state is not told, as before', () => {
      expect(priceComesFromStore([linkTo(null)])).toBe(true);
      expect(priceComesFromStore([link(true)])).toBe(true);
    });

    it('asks for both of one link, not for one of each', () => {
      expect(priceComesFromStore([linkTo('disconnected'), linkTo('active', false)])).toBe(false);
      expect(priceComesFromStore([linkTo('disconnected'), linkTo('active')])).toBe(true);
    });

    it('does not count a state the backend does not name', () => {
      expect(priceComesFromStore([linkTo('archived' as unknown as IntegrationStatus)])).toBe(false);
    });
  });
});

describe('STORE_PRICE_NOTICE', () => {
  // It ended "ActualPrice picks it up at the next sync" until 2026-12-23: a sync does not write
  // current_price, and the store's price is read only when a recommendation is made.
  it('says where to change the price, and promises nothing about a sync', () => {
    expect(STORE_PRICE_NOTICE).toBe("This product's price comes from your store. Change it in your store.");
  });
});

describe('linkedStores', () => {
  const woo = (integration_status: IntegrationStatus, sync_enabled = true) => ({
    platform: 'woocommerce',
    store_url: 'https://demo.example',
    sync_enabled,
    integration_status,
  });

  it('is one store for the links of all variants', () => {
    expect(linkedStores([linkTo('active'), linkTo('active'), linkTo('active')])).toEqual([
      { platform: 'shopify', store_url: 'demo.myshopify.com', connected: true, sync_enabled: true },
    ]);
  });

  it('has each store of the product, in the order of their first links', () => {
    const second = { ...linkTo('active'), store_url: 'second.myshopify.com' };

    expect(linkedStores([linkTo('active'), woo('active'), second, linkTo('active')])).toEqual([
      { platform: 'shopify', store_url: 'demo.myshopify.com', connected: true, sync_enabled: true },
      { platform: 'woocommerce', store_url: 'https://demo.example', connected: true, sync_enabled: true },
      { platform: 'shopify', store_url: 'second.myshopify.com', connected: true, sync_enabled: true },
    ]);
  });

  it.each<[IntegrationStatus | null, boolean]>([
    ['active', true],
    ['error', true],
    ['paused', true],
    ['disconnected', false],
    [null, true],
  ])('calls a store whose state is %j connected: %s', (status, connected) => {
    expect(linkedStores([linkTo(status)])[0].connected).toBe(connected);
  });

  it('has sync on when one variant has', () => {
    expect(linkedStores([linkTo('active', false), linkTo('active', true)])[0].sync_enabled).toBe(true);
    expect(linkedStores([linkTo('active', true), linkTo('active', false)])[0].sync_enabled).toBe(true);
    expect(linkedStores([linkTo('active', false), linkTo('active', false)])[0].sync_enabled).toBe(false);
  });

  it('is connected when the store was connected again beside its old, disconnected connection', () => {
    expect(linkedStores([linkTo('disconnected'), linkTo('active')])).toEqual([
      { platform: 'shopify', store_url: 'demo.myshopify.com', connected: true, sync_enabled: true },
    ]);
  });

  it.each([null, undefined, []])('has none for %j', (links) => {
    expect(linkedStores(links)).toEqual([]);
  });
});

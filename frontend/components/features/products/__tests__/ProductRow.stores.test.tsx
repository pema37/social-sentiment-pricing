// frontend/components/features/products/__tests__/ProductRow.stores.test.tsx

/**
 * The stores of a product in the products list (2026-12-23).
 *
 * A product has one link per variant, and the row drew one badge per link: two variants gave two
 * equal badges and React's duplicate-key warning. Every badge said "Connected to ...", also for a
 * store the merchant had disconnected (its links stay).
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ProductRow } from '@/components/features/products/ProductRow';
import { fakeProduct } from '@/lib/testing';
import type { Product } from '@/types';

type Link = NonNullable<Product['platforms_linked']>[number];

const shopify = (fields: Partial<Link> = {}): Link => ({
  platform: 'shopify',
  store_url: 'demo.myshopify.com',
  external_price: 24.99,
  sync_enabled: true,
  integration_status: 'active',
  ...fields,
});
const woo = (fields: Partial<Link> = {}): Link =>
  shopify({ platform: 'woocommerce', store_url: 'https://demo.example', ...fields });

let consoleError: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(() => {
  consoleError.mockRestore();
});

function badges(platforms_linked: Link[] | undefined): Array<[string, string]> {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <table>
        <tbody>
          <ProductRow
            product={fakeProduct({ name: 'Serum', platforms_linked }) as unknown as Product}
            onPriceSuggestion={vi.fn()}
            onDelete={vi.fn()}
          />
        </tbody>
      </table>
    </QueryClientProvider>
  );
  return screen
    .queryAllByTitle(/(Connected to|Disconnected from) /)
    .map((badge) => [badge.textContent ?? '', badge.getAttribute('title') ?? '']);
}

describe('the store badges of a product', () => {
  it('has one badge for a store, however many variants are linked to it', () => {
    expect(badges([shopify(), shopify(), shopify()])).toEqual([['Shopify', 'Connected to Shopify (demo.myshopify.com)']]);
    expect(consoleError).not.toHaveBeenCalled();
  });

  it('has one badge for each store, also two of one platform', () => {
    expect(badges([shopify(), shopify({ store_url: 'second.myshopify.com' }), woo()])).toEqual([
      ['Shopify', 'Connected to Shopify (demo.myshopify.com)'],
      ['Shopify', 'Connected to Shopify (second.myshopify.com)'],
      ['Woo', 'Connected to Woo (https://demo.example)'],
    ]);
    expect(consoleError).not.toHaveBeenCalled();
  });

  it('says that a store is disconnected, in the badge itself', () => {
    expect(badges([shopify({ integration_status: 'disconnected' }), woo()])).toEqual([
      ['Shopify (disconnected)', 'Disconnected from Shopify (demo.myshopify.com)'],
      ['Woo', 'Connected to Woo (https://demo.example)'],
    ]);
  });

  it('says that sync is off only when it is off for every variant', () => {
    expect(badges([shopify({ sync_enabled: false }), shopify({ sync_enabled: false })])).toEqual([
      ['Shopify', 'Connected to Shopify (demo.myshopify.com) — sync disabled'],
    ]);
  });

  it('says nothing of sync for one variant that has it on', () => {
    expect(badges([shopify({ sync_enabled: false }), shopify()])).toEqual([
      ['Shopify', 'Connected to Shopify (demo.myshopify.com)'],
    ]);
  });

  it.each([[[]], [undefined]])('has none without links (%j)', (links) => {
    expect(badges(links)).toEqual([]);
  });
});

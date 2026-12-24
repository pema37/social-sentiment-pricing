// frontend/lib/domain/__tests__/integrations-to-connect.test.ts
//
// Which platforms the integrations page offers to connect. Inside the Shopify admin it does not
// offer Shopify (2026-12-23): that card asks for a myshopify.com address, which Shopify's app
// requirements forbid for an app opened from the admin, and the store of the admin is connected
// already (or reconnected from its own card and from the banner).

import { describe, expect, it } from 'vitest';
import type { Integration, IntegrationStatus } from '@/types/integration';
import { platformsToConnect } from '../integrations';

function store(platform: Integration['platform'], status: IntegrationStatus): Pick<Integration, 'platform' | 'status'> {
  return { platform, status };
}

describe('platformsToConnect', () => {
  it('offers every platform without an active store', () => {
    expect(platformsToConnect([], { embedded: false })).toEqual(['shopify', 'woocommerce']);
    expect(platformsToConnect(undefined, { embedded: false })).toEqual(['shopify', 'woocommerce']);
    expect(platformsToConnect([store('shopify', 'active')], { embedded: false })).toEqual(['woocommerce']);
    expect(platformsToConnect([store('shopify', 'error')], { embedded: false })).toEqual(['shopify', 'woocommerce']);
    expect(
      platformsToConnect([store('shopify', 'active'), store('woocommerce', 'active')], { embedded: false })
    ).toEqual([]);
  });

  it('never offers Shopify inside the Shopify admin', () => {
    expect(platformsToConnect([], { embedded: true })).toEqual(['woocommerce']);
    expect(platformsToConnect([store('shopify', 'error')], { embedded: true })).toEqual(['woocommerce']);
    expect(platformsToConnect([store('woocommerce', 'active')], { embedded: true })).toEqual([]);
  });
});

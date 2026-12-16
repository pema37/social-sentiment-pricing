// frontend/components/features/integrations/__tests__/IntegrationCard.test.tsx

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { Integration, ProductLink } from '@/types/integration';

const mocks = vi.hoisted(() => ({
  productLinks: { data: undefined as unknown },
}));

vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span data-testid="platform-logo">{alt}</span>;
  },
}));

vi.mock('@/lib/hooks/use-integrations', () => ({
  useDisconnectIntegration: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTriggerSync: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncStatus: () => ({ data: undefined }),
  useInitOAuth: () => ({ mutate: vi.fn(), isPending: false }),
  useProductLinks: () => mocks.productLinks,
}));

import { IntegrationCard } from '@/components/features/integrations/IntegrationCard';

const integration: Integration = {
  id: 'int-1',
  user_id: 'user-1',
  platform: 'shopify',
  store_url: 'demo.myshopify.com',
  store_name: 'Demo Store',
  status: 'active',
  error_message: null,
  scopes: [],
  last_sync_at: null,
  sync_status: 'idle',
  products_synced: 3,
  settings: {},
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

function link(id: string, external_price: number | null): ProductLink {
  return {
    id,
    product_id: `product-${id}`,
    integration_id: integration.id,
    external_product_id: `ext-${id}`,
    external_variant_id: null,
    external_price,
    external_compare_at_price: null,
    last_price_push_at: null,
    last_price_pull_at: null,
    sync_enabled: true,
    created_at: '2026-01-01T00:00:00Z',
  };
}

function setLinks(data: unknown) {
  mocks.productLinks = { data };
}

function priceRangeText() {
  return screen.getByText('Price Range').nextElementSibling?.textContent ?? '';
}

describe('IntegrationCard price range', () => {
  beforeEach(() => setLinks(undefined));

  it('shows a dash while product links are not loaded', () => {
    render(<IntegrationCard integration={integration} />);
    expect(priceRangeText()).toBe('—');
  });

  it('shows a dash for null data, a missing links field, null links, and empty links', () => {
    for (const data of [null, {}, { links: null, total: 0 }, { links: [], total: 0 }]) {
      setLinks(data);
      const view = render(<IntegrationCard integration={integration} />);
      expect(priceRangeText()).toBe('—');
      view.unmount();
    }
  });

  it('shows a dash when no link has a positive price', () => {
    setLinks({ links: [link('a', null), link('b', 0), link('c', -4)], total: 3 });
    render(<IntegrationCard integration={integration} />);
    expect(priceRangeText()).toBe('—');
  });

  it('shows min and max over the positive prices only', () => {
    setLinks({
      links: [link('a', 19.99), link('b', null), link('c', 5), link('d', 0), link('e', 42.5), link('f', -1)],
      total: 6,
    });
    render(<IntegrationCard integration={integration} />);
    expect(priceRangeText()).toBe('$5.00 – $42.50');
  });

  it('shows a single price when min equals max', () => {
    setLinks({ links: [link('a', 7), link('b', 7), link('c', null)], total: 3 });
    render(<IntegrationCard integration={integration} />);
    expect(priceRangeText()).toBe('$7.00');
  });

  it('recomputes when the links change and is stable across unrelated re-renders', () => {
    setLinks({ links: [link('a', 10), link('b', 20)], total: 2 });
    const view = render(<IntegrationCard integration={integration} />);
    expect(priceRangeText()).toBe('$10.00 – $20.00');

    view.rerender(<IntegrationCard integration={{ ...integration, products_synced: 4 }} />);
    expect(priceRangeText()).toBe('$10.00 – $20.00');

    setLinks({ links: [link('a', 10), link('b', 20), link('c', 2.25)], total: 3 });
    view.rerender(<IntegrationCard integration={integration} />);
    expect(priceRangeText()).toBe('$2.25 – $20.00');

    setLinks({ links: [], total: 0 });
    view.rerender(<IntegrationCard integration={integration} />);
    expect(priceRangeText()).toBe('—');
  });
});

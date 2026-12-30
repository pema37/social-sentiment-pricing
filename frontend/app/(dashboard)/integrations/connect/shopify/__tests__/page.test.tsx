// frontend/app/(dashboard)/integrations/connect/shopify/__tests__/page.test.tsx
//
// BUG-1131: opened inside the Shopify admin, the page asked for a shop's address, which App Store
// requirement 2.3.1 forbids. There it sends the merchant to the integrations page.

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

const mocks = vi.hoisted(() => ({ isEmbedded: false, router: { replace: vi.fn() } }));

vi.mock('next/navigation', () => ({ useRouter: () => mocks.router }));
vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span role="img" aria-label={alt} />;
  },
}));
vi.mock('@/lib/context/shopify-embedded', () => ({ useShopifyEmbedded: () => ({ isEmbedded: mocks.isEmbedded }) }));
vi.mock('@/lib/hooks/use-integrations', () => ({
  useInitOAuth: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

import ShopifyConnectPage from '../page';

beforeEach(() => {
  mocks.router.replace.mockReset();
});

describe('the page that connects a Shopify store by its address', () => {
  it('asks for no address inside the Shopify admin, and goes to the integrations page', () => {
    mocks.isEmbedded = true;
    const { container } = render(<ShopifyConnectPage />);

    expect(container.textContent).toBe('');
    expect(mocks.router.replace.mock.calls).toEqual([['/integrations']]);
  });

  it('asks for it outside the admin', () => {
    mocks.isEmbedded = false;
    render(<ShopifyConnectPage />);

    expect(screen.getByLabelText('Store URL')).toBeTruthy();
    expect(mocks.router.replace).not.toHaveBeenCalled();
  });
});

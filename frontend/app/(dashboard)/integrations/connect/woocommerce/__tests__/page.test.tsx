// frontend/app/(dashboard)/integrations/connect/woocommerce/__tests__/page.test.tsx

/**
 * What the page says after the store's keys were saved (2026-12-23): it said "Successfully
 * connected" for a store the merchant had paused too, which new keys leave paused.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import WooCommerceConnectPage from '../page';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  connect: { mutateAsync: vi.fn(), isPending: false },
  toast: { success: vi.fn() },
}));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: mocks.push }) }));
vi.mock('@/lib/hooks/use-integrations', () => ({ useConnectWooCommerce: () => mocks.connect }));
vi.mock('sonner', () => ({ toast: mocks.toast }));

function connectAStore() {
  const { container } = render(<WooCommerceConnectPage />);
  const type = (name: string, value: string) =>
    fireEvent.change(container.querySelector(`#${name}`) as HTMLInputElement, { target: { value } });
  type('store_url', 'shop.example.com');
  type('consumer_key', 'ck_0123456789abcdef0123');
  type('consumer_secret', 'cs_0123456789abcdef0123');
  fireEvent.submit(container.querySelector('form') as HTMLFormElement);
}

describe('WooCommerceConnectPage, how to get the keys', () => {
  it('asks for keys that may write: the API refuses others (BUG-1120)', () => {
    render(<WooCommerceConnectPage />);

    const steps = screen.getAllByRole('listitem').map((step) => step.textContent);
    expect(steps).toContain('Set permissions to Read/Write');
  });
});

describe('WooCommerceConnectPage, after the keys were saved', () => {
  beforeEach(() => vi.clearAllMocks());

  it('goes to the list, which says that the store is connected', async () => {
    mocks.connect.mutateAsync.mockResolvedValue({ status: 'active' });
    connectAStore();

    await waitFor(() => expect(mocks.push).toHaveBeenCalledWith('/integrations?connected=true&platform=woocommerce'));
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  it('says that a paused store stays paused', async () => {
    mocks.connect.mutateAsync.mockResolvedValue({ status: 'paused' });
    connectAStore();

    await waitFor(() => expect(mocks.push).toHaveBeenCalledWith('/integrations'));
    expect(mocks.push).toHaveBeenCalledTimes(1);
    expect(mocks.toast.success).toHaveBeenCalledWith('The new keys are saved. This store is still paused.');
  });

  it('stays on the page, with the reason, when the store refused the keys', async () => {
    mocks.connect.mutateAsync.mockRejectedValue(new Error('The store refused these keys.'));
    vi.spyOn(console, 'error').mockImplementation(() => {});
    connectAStore();

    expect(await screen.findByText('The store refused these keys.')).toBeTruthy();
    expect(mocks.push).not.toHaveBeenCalled();
  });
});

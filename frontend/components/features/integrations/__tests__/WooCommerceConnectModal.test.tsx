// frontend/components/features/integrations/__tests__/WooCommerceConnectModal.test.tsx
//
// BUG-503 (R8-F1, 2026-12-16): the modal can now reconnect a store that is connected already
// (IntegrationCard's "Reconnect this store" for WooCommerce): its URL is filled in and
// read-only, its name filled in, and the submit sends the same URL, so POST
// /woocommerce/connect stores the new keys on that integration. Without the new props it is
// the empty "Connect WooCommerce" form, as before.
//
// BUG-503 follow-up (2026-12-21): the stored address goes back exactly as stored. The backend
// found the integration by its exact store_url then, and the connect page stored it without a
// protocol ("shop.example.com"); the form's normalized "https://shop.example.com" did not
// match, so the backend added a second integration and the broken one stayed. (It matches by
// host, port and path since BUG-621; the stored spelling is still what goes back.) The button says
// "Reconnect Store", and a refused key is announced (role="alert").

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  connectWoo: { mutate: vi.fn(), isPending: false, isError: false, error: null as Error | null },
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock('sonner', () => ({ toast: mocks.toast }));
vi.mock('@/lib/hooks/use-integrations', () => ({
  useConnectWooCommerce: () => mocks.connectWoo,
}));

import { WooCommerceConnectModal } from '../WooCommerceConnectModal';

beforeEach(() => {
  mocks.connectWoo.mutate.mockReset();
  mocks.toast.success.mockReset();
  mocks.toast.error.mockReset();
});

function fillKeys() {
  fireEvent.change(screen.getByLabelText('Consumer Key'), { target: { value: 'ck_0123456789abcdef' } });
  fireEvent.change(screen.getByLabelText('Consumer Secret'), { target: { value: 'cs_0123456789abcdef' } });
}

describe('WooCommerceConnectModal', () => {
  it('is the empty connect form without an initial store, as before', () => {
    render(<WooCommerceConnectModal onClose={vi.fn()} />);

    expect(screen.getByRole('dialog', { name: 'Connect WooCommerce' })).toBeTruthy();
    const url = screen.getByLabelText('Store URL') as HTMLInputElement;
    expect(url.value).toBe('');
    expect(url.readOnly).toBe(false);
    expect((screen.getByLabelText(/Store Name/) as HTMLInputElement).value).toBe('');
  });

  it('fills in the store to reconnect, with its URL read-only', () => {
    render(
      <WooCommerceConnectModal onClose={vi.fn()} initialStoreUrl="https://shop.example.com" initialStoreName="Example Shop" />
    );

    expect(screen.getByRole('dialog', { name: 'Reconnect WooCommerce' })).toBeTruthy();
    expect(screen.getByText('Enter new REST API credentials for this store.')).toBeTruthy();
    const url = screen.getByLabelText('Store URL') as HTMLInputElement;
    expect(url.value).toBe('https://shop.example.com');
    expect(url.readOnly).toBe(true);
    expect((screen.getByLabelText(/Store Name/) as HTMLInputElement).value).toBe('Example Shop');
  });

  it('sends the same store URL and name with the new keys, and says it reconnected', () => {
    const onClose = vi.fn();
    render(
      <WooCommerceConnectModal onClose={onClose} initialStoreUrl="https://shop.example.com" initialStoreName="Example Shop" />
    );
    fillKeys();
    expect(screen.queryByRole('button', { name: 'Connect Store' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect Store' }));

    expect(mocks.connectWoo.mutate).toHaveBeenCalledTimes(1);
    const [payload, callbacks] = mocks.connectWoo.mutate.mock.calls[0];
    expect(payload).toEqual({
      store_url: 'https://shop.example.com',
      store_name: 'Example Shop',
      consumer_key: 'ck_0123456789abcdef',
      consumer_secret: 'cs_0123456789abcdef',
    });

    callbacks.onSuccess({ status: 'active' });
    expect(mocks.toast.success).toHaveBeenCalledWith('WooCommerce store reconnected!');
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['reconnected', { initialStoreUrl: 'https://shop.example.com' }],
    ['typed again in the connect form', {}],
  ])('says that a paused store stays paused: %s', (_name, props) => {
    const onClose = vi.fn();
    render(<WooCommerceConnectModal onClose={onClose} {...props} />);
    fireEvent.change(screen.getByLabelText('Store URL'), { target: { value: 'https://shop.example.com' } });
    fillKeys();
    fireEvent.click(screen.getByRole('button', { name: /^(Reconnect|Connect) Store$/ }));

    mocks.connectWoo.mutate.mock.calls[0][1].onSuccess({ status: 'paused' });

    expect(mocks.toast.success).toHaveBeenCalledTimes(1);
    expect(mocks.toast.success).toHaveBeenCalledWith('The new keys are saved. This store is still paused.');
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it.each(['shop.example.com', 'http://shop.example.com', 'https://shop.example.com'])(
    'sends a stored address back exactly as stored: %s',
    (stored) => {
      render(<WooCommerceConnectModal onClose={vi.fn()} initialStoreUrl={stored} />);
      expect((screen.getByLabelText('Store URL') as HTMLInputElement).value).toBe(stored);
      fillKeys();
      fireEvent.click(screen.getByRole('button', { name: 'Reconnect Store' }));

      expect(mocks.connectWoo.mutate.mock.calls[0][0].store_url).toBe(stored);
    }
  );

  it('announces a refused reconnect', () => {
    mocks.connectWoo.isError = true;
    mocks.connectWoo.error = new Error('Invalid API credentials.');
    try {
      render(<WooCommerceConnectModal onClose={vi.fn()} initialStoreUrl="shop.example.com" />);
      expect(screen.getByRole('alert').textContent).toBe('Invalid API credentials.');
    } finally {
      mocks.connectWoo.isError = false;
      mocks.connectWoo.error = null;
    }
  });

  it('still says "connected" for a new store, with its address normalized', () => {
    render(<WooCommerceConnectModal onClose={vi.fn()} />);
    fireEvent.change(screen.getByLabelText('Store URL'), { target: { value: 'shop.example.com' } });
    fillKeys();
    fireEvent.click(screen.getByRole('button', { name: 'Connect Store' }));

    expect(mocks.connectWoo.mutate.mock.calls[0][0].store_url).toBe('https://shop.example.com');
    mocks.connectWoo.mutate.mock.calls[0][1].onSuccess({ status: 'active' });
    expect(mocks.toast.success).toHaveBeenCalledWith('WooCommerce connected!');
  });
});

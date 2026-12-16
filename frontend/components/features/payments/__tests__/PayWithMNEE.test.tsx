// frontend/components/features/payments/__tests__/PayWithMNEE.test.tsx

import { StrictMode, type ComponentProps } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render } from '@testing-library/react';
import type { UseMNEEReturn } from '@/lib/web3';

type MneeState = Pick<
  UseMNEEReturn,
  'balance' | 'transfer' | 'isTransferring' | 'transferHash' | 'isTransferConfirmed' | 'transferError'
>;

const mocks = vi.hoisted(() => {
  const mnee: MneeState = {
    balance: '100',
    transfer: () => {},
    isTransferring: false,
    transferHash: undefined,
    isTransferConfirmed: false,
    transferError: null,
  };
  return { mnee };
});

vi.mock('wagmi', () => ({ useAccount: () => ({ isConnected: true }) }));
vi.mock('@/lib/web3', () => ({ useMNEE: () => mocks.mnee }));

import { PayWithMNEE } from '@/components/features/payments/PayWithMNEE';

type Callbacks = Pick<ComponentProps<typeof PayWithMNEE>, 'onSuccess' | 'onError'>;

const HASH = '0xabc' as const;
const RECIPIENT = '0x0000000000000000000000000000000000000001';

function setMnee(patch: Partial<MneeState>) {
  Object.assign(mocks.mnee, patch);
}

function pay({ onSuccess, onError }: Callbacks) {
  return <PayWithMNEE amount="10" recipients={RECIPIENT} onSuccess={onSuccess} onError={onError} />;
}

describe('PayWithMNEE payment callbacks', () => {
  beforeEach(() => {
    setMnee({ isTransferring: false, transferHash: undefined, isTransferConfirmed: false, transferError: null });
  });

  it('does not fire before the transfer is confirmed', () => {
    const onSuccess = vi.fn();
    const onError = vi.fn();
    const view = render(pay({ onSuccess, onError }));

    setMnee({ isTransferring: true });
    view.rerender(pay({ onSuccess, onError }));
    // The wallet returned a hash but the receipt is not confirmed yet.
    setMnee({ isTransferring: false, transferHash: HASH });
    view.rerender(pay({ onSuccess, onError }));

    expect(onSuccess).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
  });

  it('fires onSuccess exactly once when the transfer confirms', () => {
    const onSuccess = vi.fn();
    const onError = vi.fn();
    const view = render(pay({ onSuccess, onError }));

    setMnee({ transferHash: HASH, isTransferConfirmed: true });
    view.rerender(pay({ onSuccess, onError }));
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onSuccess).toHaveBeenCalledWith(HASH);

    // Parent re-renders hand down new inline callbacks; nothing may fire again.
    const nextOnSuccess = vi.fn();
    view.rerender(pay({ onSuccess: nextOnSuccess, onError }));
    view.rerender(pay({ onSuccess: nextOnSuccess, onError: vi.fn() }));

    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(nextOnSuccess).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
  });

  it('fires onError exactly once when the transfer fails', () => {
    const onSuccess = vi.fn();
    const onError = vi.fn();
    const view = render(pay({ onSuccess, onError }));

    const failure = new Error('User rejected the request');
    setMnee({ transferError: failure });
    view.rerender(pay({ onSuccess, onError }));
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledWith(failure);

    const nextOnError = vi.fn();
    view.rerender(pay({ onSuccess, onError: nextOnError }));

    expect(onError).toHaveBeenCalledTimes(1);
    expect(nextOnError).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it('never fires a second callback from the same mounted instance', () => {
    const onSuccess = vi.fn();
    const onError = vi.fn();
    const view = render(pay({ onSuccess, onError }));

    setMnee({ transferError: new Error('rejected') });
    view.rerender(pay({ onSuccess, onError }));
    // Wallet state moving on in place (processing, then confirmed) stays latched.
    setMnee({ transferError: null, isTransferring: true });
    view.rerender(pay({ onSuccess, onError }));
    setMnee({ isTransferring: false, transferHash: HASH, isTransferConfirmed: true });
    view.rerender(pay({ onSuccess, onError }));

    expect(onError).toHaveBeenCalledTimes(1);
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it('fires again for a later attempt once the component is remounted', () => {
    const first = vi.fn();
    const firstView = render(pay({ onSuccess: first }));
    setMnee({ transferHash: HASH, isTransferConfirmed: true });
    firstView.rerender(pay({ onSuccess: first }));
    firstView.unmount();

    setMnee({ transferHash: undefined, isTransferConfirmed: false });
    const second = vi.fn();
    const secondView = render(pay({ onSuccess: second }));
    setMnee({ transferHash: '0xdef', isTransferConfirmed: true });
    secondView.rerender(pay({ onSuccess: second }));

    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledWith('0xdef');
  });

  it('fires once under StrictMode, including when effects are double-invoked', () => {
    const onSuccess = vi.fn();
    const view = render(<StrictMode>{pay({ onSuccess })}</StrictMode>);
    setMnee({ transferHash: HASH, isTransferConfirmed: true });
    view.rerender(<StrictMode>{pay({ onSuccess })}</StrictMode>);
    expect(onSuccess).toHaveBeenCalledTimes(1);
    view.unmount();

    // Mounting straight into a terminal state makes StrictMode run the effect twice.
    const onMount = vi.fn();
    render(<StrictMode>{pay({ onSuccess: onMount })}</StrictMode>);
    expect(onMount).toHaveBeenCalledTimes(1);
  });
});

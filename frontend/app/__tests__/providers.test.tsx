// frontend/app/__tests__/providers.test.tsx
//
// R8-F1 (2026-12-16), app/providers.tsx:
// - BUG-498: sonner's <Toaster /> was never mounted, so every sonner toast (the app-wide mutation
//   toast among them) was invisible, and app/layout.tsx mounted the store Toaster a second time.
//   Providers now mounts each toast system once.
// - The app-wide mutation handler toasted every failed mutation, also those whose hook shows the
//   error in its own onError (React Query runs both) and those whose screen shows it inline (the
//   password forms, the payments cards, KeywordsManager, the diagnostic panel). It now toasts
//   only a mutation that asks for it, meta { toastErrors: true }, and has no onError of its own.
// - Any 410, or the code RECOMMENDATION_EXPIRED, sent the merchant to the login page. The
//   backend answers 410 only for an expired price recommendation; only a 401 (isAuthError) is a
//   failed sign-in now. (Latent: lib/api/pricing.ts rethrows those answers without their status.)
//
// R10-D1 (2026-12-21, BUG-902's frontend half): inside the Shopify admin (embedded mode) a 401
// never navigates. The page lives in the admin's frame, so /login would load the app's sign-in
// page inside the admin, which design R9 4.6 forbids: the API client has already ended the
// embedded session (lib/auth/embedded-session.ts), and the embedded gate shows its state.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { useMutation, useQuery } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';

const mocks = vi.hoisted(() => ({
  toastError: vi.fn(),
  embedded: false,
}));

// The session mode: set once per document by the Shopify provider (R10-D1); here a switch.
vi.mock('@/lib/auth/embedded-session', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/auth/embedded-session')>();
  return { ...actual, isEmbeddedSession: () => mocks.embedded };
});

vi.mock('sonner', () => ({
  toast: { error: mocks.toastError },
  Toaster: (props: { position?: string; containerAriaLabel?: string }) => (
    <div data-testid="sonner-toaster" data-position={props.position} data-label={props.containerAriaLabel} />
  ),
}));
vi.mock('@/components/ui/Toaster', () => ({
  Toaster: () => <div data-testid="store-toaster" />,
}));
vi.mock('wagmi', () => ({
  WagmiProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
vi.mock('@rainbow-me/rainbowkit', () => ({
  RainbowKitProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  darkTheme: () => ({}),
}));
vi.mock('@rainbow-me/rainbowkit/styles.css', () => ({}));
vi.mock('@tanstack/react-query-devtools', () => ({ ReactQueryDevtools: () => null }));
vi.mock('@/lib/web3/config', () => ({ wagmiConfig: {} }));
vi.mock('@/lib/hooks/use-auth', () => ({ useClearQueryCacheOnUserChange: () => undefined }));

import { Providers, shouldToastMutationError, TOAST_ERRORS_META } from '../providers';

const EXPIRED_MESSAGE = 'This price recommendation has expired. Please generate a new one.';

/** The 410 POST /pricing/recommendations/{id}/approve answers for an expired recommendation. */
function expiredRecommendation(): ApiError {
  return new ApiError(410, EXPIRED_MESSAGE, ErrorCodes.UNKNOWN_ERROR, {
    detail: { message: EXPIRED_MESSAGE, error_code: 'RECOMMENDATION_EXPIRED' },
  });
}

/** A 410 without a structured body: still not a sign-in problem. */
function bare410(): ApiError {
  return new ApiError(410, 'Gone', ErrorCodes.UNKNOWN_ERROR, { detail: 'Gone' });
}

function unauthenticated(): ApiError {
  return new ApiError(401, 'Your session has expired', ErrorCodes.AUTHENTICATION_ERROR, {
    detail: 'Could not validate credentials',
  });
}

// ── window.location, so that a redirect to /login can be seen ──────────────────────────────
const realLocation = window.location;
let fakeLocation: { pathname: string; search: string; href: string };

beforeEach(() => {
  mocks.toastError.mockReset();
  mocks.embedded = false;
  fakeLocation = { pathname: '/pricing', search: '?tab=pending', href: 'http://localhost/pricing?tab=pending' };
  Object.defineProperty(window, 'location', { configurable: true, value: fakeLocation });
});

afterEach(() => {
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
});

function wentToLogin(): boolean {
  return fakeLocation.href.startsWith('/login');
}

// ── a screen with one mutation ───────────────────────────────────────────────────────────────
interface MutationProbeProps {
  error: unknown;
  onError?: (error: Error) => void;
  meta?: Record<string, unknown>;
}

function MutationProbe({ error, onError, meta }: MutationProbeProps) {
  const mutation = useMutation({
    mutationFn: async () => {
      throw error;
    },
    ...(onError ? { onError } : {}),
    ...(meta ? { meta } : {}),
  });
  return (
    <div>
      <button onClick={() => mutation.mutate()}>Run</button>
      {mutation.isError && <p role="alert">failed</p>}
    </div>
  );
}

async function runMutation(props: MutationProbeProps) {
  render(
    <Providers>
      <MutationProbe {...props} />
    </Providers>
  );
  fireEvent.click(screen.getByRole('button', { name: 'Run' }));
  await screen.findByRole('alert');
  // The cache's onError runs before the mutation settles; let any redirect or toast land.
  await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy());
}

describe('Providers mounts each toast system once (BUG-498)', () => {
  it('mounts the store Toaster once and sonner once, apart from each other', () => {
    render(
      <Providers>
        <p>page</p>
      </Providers>
    );

    expect(screen.getAllByTestId('store-toaster')).toHaveLength(1);
    const sonner = screen.getAllByTestId('sonner-toaster');
    expect(sonner).toHaveLength(1);
    // The store Toaster sits bottom right; sonner's must not cover it.
    expect(sonner[0].getAttribute('data-position')).toBe('top-right');
    expect(sonner[0].getAttribute('data-label')).toBe('Alerts');
  });
});

describe('shouldToastMutationError', () => {
  it('toasts a mutation whose meta asks for the app-wide toast', () => {
    expect(TOAST_ERRORS_META).toBe('toastErrors');
    expect(shouldToastMutationError({ options: {}, meta: { toastErrors: true } })).toBe(true);
    expect(shouldToastMutationError({ options: { onError: undefined }, meta: { toastErrors: true } })).toBe(true);
  });

  it('stays quiet by default: an unflagged screen shows its error itself, or shows nothing as before', () => {
    expect(shouldToastMutationError({ options: {} })).toBe(false);
    expect(shouldToastMutationError({ options: {}, meta: {} })).toBe(false);
    expect(shouldToastMutationError({ options: {}, meta: { other: true } })).toBe(false);
  });

  it("stays quiet for a mutation whose hook has its own onError, flagged or not", () => {
    expect(shouldToastMutationError({ options: { onError: () => undefined } })).toBe(false);
    expect(shouldToastMutationError({ options: { onError: () => undefined }, meta: { toastErrors: true } })).toBe(false);
  });

  it('reads only the boolean true as the flag', () => {
    expect(shouldToastMutationError({ options: {}, meta: { toastErrors: 'true' } })).toBe(false);
    expect(shouldToastMutationError({ options: {}, meta: { toastErrors: 1 } })).toBe(false);
    expect(shouldToastMutationError({ options: {}, meta: { toastErrors: false } })).toBe(false);
    expect(shouldToastMutationError({ options: { onError: 'not a function' }, meta: { toastErrors: true } })).toBe(true);
  });
});

const TOAST = { toastErrors: true };

describe('the app-wide mutation handler', () => {
  it('toasts the message of a failed mutation that asks for it', async () => {
    await runMutation({
      error: new ApiError(400, 'This store is already connected', ErrorCodes.VALIDATION_ERROR, { detail: 'This store is already connected' }),
      meta: TOAST,
    });

    await waitFor(() => expect(mocks.toastError).toHaveBeenCalledWith('This store is already connected'));
    expect(mocks.toastError).toHaveBeenCalledTimes(1);
    expect(wentToLogin()).toBe(false);
  });

  it("stays quiet when the hook's own onError shows the error, which still runs", async () => {
    const onError = vi.fn();
    await runMutation({ error: new ApiError(500, 'Server error. Please try again later.'), onError, meta: TOAST });

    await waitFor(() => expect(onError).toHaveBeenCalledTimes(1));
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  // The reset-password form, the payments cards, KeywordsManager and the diagnostic panel show a
  // failed mutation themselves (role="alert" text, or a toast from a catch) and carry no flag.
  it('stays quiet for a mutation without the flag, whose screen shows the error', async () => {
    await runMutation({ error: new ApiError(400, 'This reset link has expired', ErrorCodes.VALIDATION_ERROR, { detail: 'This reset link has expired' }) });

    expect(mocks.toastError).not.toHaveBeenCalled();
    expect(wentToLogin()).toBe(false);
  });
});

describe('only a failed sign-in (401) sends the merchant to the login page', () => {
  it('keeps the merchant signed in for an expired recommendation, and shows why', async () => {
    await runMutation({ error: expiredRecommendation(), meta: TOAST });

    await waitFor(() => expect(mocks.toastError).toHaveBeenCalledWith(EXPIRED_MESSAGE));
    expect(wentToLogin()).toBe(false);
    expect(fakeLocation.href).toBe('http://localhost/pricing?tab=pending');
  });

  it("keeps the merchant signed in for an expired recommendation whose hook shows the error", async () => {
    const onError = vi.fn();
    await runMutation({ error: expiredRecommendation(), onError });

    await waitFor(() => expect(onError).toHaveBeenCalledTimes(1));
    expect((onError.mock.calls[0][0] as Error).message).toBe(EXPIRED_MESSAGE);
    expect(wentToLogin()).toBe(false);
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it('keeps the merchant signed in for any other 410', async () => {
    await runMutation({ error: bare410(), meta: TOAST });

    await waitFor(() => expect(mocks.toastError).toHaveBeenCalledTimes(1));
    expect(wentToLogin()).toBe(false);
  });

  it('sends a 401 to the login page, coming back here afterwards, without a toast', async () => {
    await runMutation({ error: unauthenticated(), meta: TOAST });

    await waitFor(() => expect(wentToLogin()).toBe(true));
    expect(fakeLocation.href).toContain(encodeURIComponent('/pricing?tab=pending'));
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it('sends a 401 to the login page also for a mutation without the flag', async () => {
    await runMutation({ error: unauthenticated() });

    await waitFor(() => expect(wentToLogin()).toBe(true));
  });
});

describe('the app-wide query handler', () => {
  function QueryProbe({ error }: { error: unknown }) {
    const query = useQuery({
      queryKey: ['probe', String(error)],
      queryFn: async () => {
        throw error;
      },
      retry: false,
    });
    return query.isError ? <p role="alert">failed</p> : <p>loading</p>;
  }

  it('leaves a 410 query to its screen: no sign-out, no toast', async () => {
    render(
      <Providers>
        <QueryProbe error={expiredRecommendation()} />
      </Providers>
    );
    await screen.findByRole('alert');

    expect(wentToLogin()).toBe(false);
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it('sends a 401 query to the login page', async () => {
    render(
      <Providers>
        <QueryProbe error={unauthenticated()} />
      </Providers>
    );

    await waitFor(() => expect(wentToLogin()).toBe(true));
  });
});

describe('inside the Shopify admin (embedded mode), a 401 never navigates (R10-D1)', () => {
  function QueryProbe({ error }: { error: unknown }) {
    const query = useQuery({
      queryKey: ['embedded-probe', String(error)],
      queryFn: async () => {
        throw error;
      },
      retry: false,
    });
    return query.isError ? <p role="alert">failed</p> : <p>loading</p>;
  }

  beforeEach(() => {
    mocks.embedded = true;
  });

  it('leaves the page where it is for a 401 query: the gate shows the session state', async () => {
    render(
      <Providers>
        <QueryProbe error={unauthenticated()} />
      </Providers>
    );
    await screen.findByRole('alert'); // the cache's onError has run by now

    expect(wentToLogin()).toBe(false);
    expect(fakeLocation.href).toBe('http://localhost/pricing?tab=pending');
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it('leaves the page where it is for a 401 mutation that asks for the toast, without a toast', async () => {
    await runMutation({ error: unauthenticated(), meta: TOAST });

    expect(wentToLogin()).toBe(false);
    expect(fakeLocation.href).toBe('http://localhost/pricing?tab=pending');
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it('leaves the page where it is for a 401 mutation without the flag', async () => {
    await runMutation({ error: unauthenticated() });

    expect(wentToLogin()).toBe(false);
    expect(fakeLocation.href).toBe('http://localhost/pricing?tab=pending');
  });

  it('still toasts a flagged mutation that failed for another reason', async () => {
    await runMutation({
      error: new ApiError(400, 'This store is already connected', ErrorCodes.VALIDATION_ERROR, { detail: 'This store is already connected' }),
      meta: TOAST,
    });

    await waitFor(() => expect(mocks.toastError).toHaveBeenCalledWith('This store is already connected'));
    expect(wentToLogin()).toBe(false);
  });

  it('a standalone page still goes to the login page for the same 401', async () => {
    mocks.embedded = false;
    await runMutation({ error: unauthenticated() });

    await waitFor(() => expect(wentToLogin()).toBe(true));
  });
});

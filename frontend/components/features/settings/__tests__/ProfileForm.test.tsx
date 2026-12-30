// frontend/components/features/settings/__tests__/ProfileForm.test.tsx
//
// A new email address needs the account's current password (2026-12-23): PATCH /users/me answers
// 400 without it, or with a wrong one. The form asks for it once the address differs from the
// account's, sends it with the address only, and drops it after a success. The real hook, API
// client and stores run here; MSW answers for the API.

import type { ReactNode } from 'react';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { removeAllTokens, setTokens } from '@/lib/auth/token';
import { useAuthStore } from '@/lib/stores/auth-store';
import { useToastStore } from '@/lib/stores/toast-store';
import type { User } from '@/types';
import { ProfileForm } from '@/components/features/settings/ProfileForm';

const API = 'http://localhost:8000/api/v1';
const PASSWORD = 'the-merchants-own-passphrase';

const merchant: User = {
  id: 'a1b2c3d4-0000-4000-8000-000000000000',
  email: 'merchant@example.com',
  full_name: 'Mia Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-01-05T12:00:00Z',
  updated_at: null,
};

let queryClient: QueryClient;
let sent: unknown[];

/** PATCH /users/me answers as told, and GET /auth/me gives the account after it. */
function api({ refusal, account = merchant }: { refusal?: string; account?: User } = {}) {
  server.use(
    http.patch(`${API}/users/me`, async ({ request }) => {
      sent.push(await request.json());
      return refusal
        ? HttpResponse.json({ detail: refusal, error: refusal, status_code: 400 }, { status: 400 })
        : HttpResponse.json(account);
    }),
    http.get(`${API}/auth/me`, () => HttpResponse.json(account))
  );
}

function renderForm() {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return render(<ProfileForm />, { wrapper });
}

const nameField = () => screen.getByLabelText<HTMLInputElement>('Full Name');
const emailField = () => screen.getByLabelText<HTMLInputElement>('Email Address');
const passwordField = () => screen.queryByLabelText<HTMLInputElement>('Current Password');
const type = (field: HTMLInputElement | null, value: string) => {
  if (!field) throw new Error('the field is not shown');
  fireEvent.change(field, { target: { value } });
};
const save = () => fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
const toasts = () => useToastStore.getState().toasts.map(({ type: kind, title, message }) => ({ kind, title, message }));

describe('ProfileForm', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    queryClient = new QueryClient();
    sent = [];
    useToastStore.getState().clearToasts();
    setTokens('header.payload.signature', 'refresh');
    useAuthStore.setState({ user: merchant, isAuthenticated: true, isLoading: false });
  });

  afterEach(() => {
    removeAllTokens();
    vi.unstubAllEnvs();
  });

  it('shows the account, asks for no password and has nothing to save', () => {
    renderForm();

    expect([nameField().value, emailField().value]).toEqual(['Mia Merchant', 'merchant@example.com']);
    expect(emailField().autocomplete).toBe('email'); // not the user name of the password beside it
    expect(passwordField()).toBeNull();
    expect(screen.getByRole('button', { name: 'Save Changes' })).toHaveProperty('disabled', true);
  });

  it('has nothing to save for an account without a name either, until one is typed', () => {
    useAuthStore.setState({ user: { ...merchant, full_name: null } });
    renderForm();

    expect(nameField().value).toBe('');
    expect(screen.getByRole('button', { name: 'Save Changes' })).toHaveProperty('disabled', true);

    type(nameField(), 'Mia');
    expect(screen.getByRole('button', { name: 'Save Changes' })).toHaveProperty('disabled', false);
  });

  it('saves a name without asking for the password', async () => {
    api({ account: { ...merchant, full_name: 'Mia M.' } });
    renderForm();

    type(nameField(), 'Mia M.');
    expect(passwordField()).toBeNull();
    save();

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(sent).toEqual([{ full_name: 'Mia M.' }]);
  });

  it('asks for the password once the address differs, and says why', () => {
    renderForm();

    type(emailField(), 'new@example.net');

    const field = passwordField();
    expect(field).toMatchObject({ type: 'password', autocomplete: 'current-password', required: true, value: '' });
    const reason = document.getElementById(field?.getAttribute('aria-describedby') ?? '');
    expect(reason?.textContent).toContain('Needed to change your email address');
  });

  it('takes the same address in another case for no change', () => {
    renderForm();

    type(emailField(), 'Merchant@Example.com');

    expect(passwordField()).toBeNull();
    expect(screen.getByRole('button', { name: 'Save Changes' })).toHaveProperty('disabled', true);
  });

  it('forgets a password typed for an address that was typed back', async () => {
    api();
    renderForm();

    type(emailField(), 'new@example.net');
    type(passwordField(), PASSWORD);
    type(emailField(), merchant.email);
    expect(passwordField()).toBeNull();

    type(nameField(), 'Mia M.');
    save();
    await waitFor(() => expect(sent).toEqual([{ full_name: 'Mia M.' }]));

    type(emailField(), 'new@example.net');
    expect(passwordField()?.value).toBe('');
  });

  it('sends the password with the new address, and keeps it nowhere after the success', async () => {
    api({ account: { ...merchant, email: 'new@example.net' } });
    renderForm();

    type(emailField(), 'New@example.net');
    type(passwordField(), PASSWORD);
    save();

    await waitFor(() => expect(passwordField()).toBeNull());
    expect(sent).toEqual([{ email: 'New@example.net', current_password: PASSWORD }]);
    expect(toasts()).toEqual([
      { kind: 'success', title: 'Profile updated', message: 'Your profile has been saved' },
    ]);
    expect(useAuthStore.getState().user?.email).toBe('new@example.net');
    // Not in React Query's memory either: it keeps a finished mutation with what was sent.
    await waitFor(() => expect(queryClient.getMutationCache().getAll()).toEqual([]));
    expect(JSON.stringify([{ ...localStorage }, { ...sessionStorage }, document.cookie])).not.toContain(PASSWORD);

    type(emailField(), 'third@example.net');
    expect(passwordField()?.value).toBe('');
  });

  it('says that a confirmation link is on its way to the new address (BUG-914)', async () => {
    const account = { ...merchant, email: 'new@example.net', email_verified: false };
    api({ account });
    renderForm();

    type(emailField(), 'New@example.net');
    type(passwordField(), PASSWORD);
    save();

    expect((await screen.findByRole('status')).textContent).toBe(
      'We are sending a confirmation link to new@example.net. Alert emails can be sent there once you have confirmed it. ' +
        'No email after a few minutes? Send it again from Settings → Notifications.'
    );
    expect(screen.getByRole('link', { name: 'Settings → Notifications' }).getAttribute('href')).toBe('/settings/notifications');

    // The next change is another matter.
    await screen.findByRole('button', { name: 'Save Changes' });
    api({ account: { ...account, full_name: 'Mia M.' } });
    type(nameField(), 'Mia M.');
    save();
    await waitFor(() => expect(sent).toHaveLength(2));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save Changes' })).toHaveProperty('disabled', true));
    expect(screen.queryByRole('status')).toBeNull();
  });

  it.each<[string, Partial<User>]>([
    ['a new name, though the address is not confirmed', { full_name: 'Mia M.', email_verified: false }],
    ['a new address when an older backend does not say', { email: 'new@example.net' }],
  ])('says nothing of a confirmation link after %s', async (_what, changes) => {
    api({ account: { ...merchant, ...changes } });
    renderForm();

    if (changes.full_name) type(nameField(), changes.full_name);
    if (changes.email) {
      type(emailField(), changes.email);
      type(passwordField(), PASSWORD);
    }
    save();

    await waitFor(() => expect(toasts()).toHaveLength(1));
    await screen.findByRole('button', { name: 'Save Changes' });
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('is saving, with the password still in its field, until the account has been read again', async () => {
    const changed = { ...merchant, email: 'new@example.net' };
    const waiting: ((response: Response) => void)[] = [];
    server.use(
      http.patch(`${API}/users/me`, () => HttpResponse.json(changed)),
      http.get(`${API}/auth/me`, () => new Promise<Response>((resolve) => waiting.push(resolve)))
    );
    renderForm();

    type(emailField(), 'new@example.net');
    type(passwordField(), PASSWORD);
    save();

    // The change is saved, and GET /auth/me has no answer yet.
    await waitFor(() => expect(waiting).toHaveLength(1));
    expect(toasts()).toHaveLength(1);
    expect(screen.getByRole('button', { name: 'Saving...' })).toHaveProperty('disabled', true);
    expect(passwordField()?.value).toBe(PASSWORD);

    waiting[0](HttpResponse.json(changed));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save Changes' })).toHaveProperty('disabled', true));
    expect(passwordField()).toBeNull();
  });

  it('shows why a wrong password was refused, and keeps what was typed', async () => {
    api({ refusal: 'Current password is incorrect' });
    renderForm();

    type(nameField(), 'Mia M.');
    type(emailField(), 'new@example.net');
    type(passwordField(), 'a-typo');
    save();

    await waitFor(() =>
      expect(toasts()).toEqual([
        { kind: 'error', title: 'Failed to update profile', message: 'Current password is incorrect' },
      ])
    );
    expect(sent).toEqual([{ full_name: 'Mia M.', email: 'new@example.net', current_password: 'a-typo' }]);
    expect([nameField().value, emailField().value]).toEqual(['Mia M.', 'new@example.net']);
    expect(passwordField()).not.toBeNull();
    expect(useAuthStore.getState().user?.email).toBe('merchant@example.com');
  });
});

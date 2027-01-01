// frontend/app/(dashboard)/settings/security/__tests__/security-page.test.tsx
//
// Settings > Security: why a new password was refused stays beside the form. The toast of
// useChangePassword goes after seven seconds, too soon for the reason of BUG-731 ("Too many people use
// this password ...").

import { describe, it, expect, afterEach } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import SecurityPage from '@/app/(dashboard)/settings/security/page';

const CHANGE = 'http://localhost:8000/api/v1/users/me/change-password';
const REASON =
  'Too many people use this password, or one very like it, so it is easy to guess. Choose another one, such as three or four unrelated words.';

const field = (label: string) => screen.getByLabelText(label) as HTMLInputElement;

function changeTo(password: string) {
  fireEvent.change(field('Current Password'), { target: { value: 'the-merchants-own' } });
  fireEvent.change(field('New Password'), { target: { value: password } });
  fireEvent.change(field('Confirm New Password'), { target: { value: password } });
  fireEvent.click(screen.getByRole('button', { name: 'Change Password' }));
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  render(<SecurityPage />, {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}

afterEach(cleanup);

describe('Settings > Security', () => {
  it('keeps the reason of a refusal and the input until the next try', async () => {
    server.use(http.post(CHANGE, () => HttpResponse.json({ detail: REASON }, { status: 400 })));
    renderPage();

    changeTo('Winter2026!');

    expect(await screen.findByText(REASON)).toBeTruthy();
    expect(field('New Password').value).toBe('Winter2026!');

    server.use(http.post(CHANGE, () => HttpResponse.json({ message: 'Password changed' })));
    changeTo('kettle-marathon-violet');

    await waitFor(() => expect(field('New Password').value).toBe(''));
    expect(screen.queryByText(REASON)).toBeNull();
  });

  it('advises what the backend accepts', () => {
    renderPage();

    expect(screen.getByText(/three or four unrelated words/i)).toBeTruthy();
  });
});

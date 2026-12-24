// frontend/lib/hooks/__tests__/use-change-password.test.tsx

/**
 * useChangePassword (lib/hooks/use-user.ts) forgets both passwords once the page is left: React
 * Query keeps a finished mutation, with what was sent, for five minutes unless told otherwise.
 */

import type { ReactNode } from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { expect, it, vi } from 'vitest';
import { authApi } from '@/lib/api';
import { useChangePassword } from '@/lib/hooks/use-user';

const PASSWORDS = { current_password: 'the old one', new_password: 'the new one' };

it.each<[string, typeof authApi.changePassword]>([
  ['changed', () => Promise.resolve({ message: 'Password changed' })],
  ['refused', () => Promise.reject(new Error('Current password is incorrect'))],
])('keeps neither password after the page is left (%s)', async (_what, answer) => {
  const changePassword = vi.spyOn(authApi, 'changePassword').mockImplementation(answer);
  const queryClient = new QueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const { result, unmount } = renderHook(() => useChangePassword(), { wrapper });

  await act(async () => {
    await result.current.mutateAsync(PASSWORDS).catch(() => undefined);
  });
  expect(changePassword).toHaveBeenCalledWith(PASSWORDS);
  unmount();

  await waitFor(() => expect(queryClient.getMutationCache().getAll()).toEqual([]));
  changePassword.mockRestore();
});

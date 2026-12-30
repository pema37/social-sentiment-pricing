'use client';

// frontend/lib/hooks/use-auth.ts

/**
 * Auth hooks for login, register, logout, and user queries.
 * 
 * PATCHED (2025-01-28): Fixed Bug #5 - Now stores refresh token on login
 * to enable silent session renewal and prevent "Not authenticated" errors.
 */

import { useCallback, useEffect } from 'react';
import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { authApi } from '@/lib/api';
import { authKeys } from '@/lib/api/query-keys';
import {
  setToken,
  isAuthenticated
} from '@/lib/auth/token';
import { AFTER_RESET_PATH } from '@/lib/domain/password-reset';
import { safeRedirectPath } from '@/lib/domain/redirects';
import { toast } from '@/lib/hooks/use-toast';
import { onSignedInUserChange, useAuthStore } from '@/lib/stores/auth-store';
import { useRouter } from 'next/navigation';

// Get current user
export function useUser({ staleTime = 5 * 60 * 1000 /* 5 minutes */ } = {}) {
  return useQuery({
    queryKey: authKeys.user(),
    queryFn: () => authApi.me(),
    enabled: isAuthenticated(),
    staleTime,
    retry: false,
  });
}

// Login
export function useLogin() {
  const queryClient = useQueryClient();
  const router = useRouter();

  return useMutation({
    mutationFn: ({ email, password }: { email: string; password: string }) =>
      authApi.login(email, password),
    onSuccess: (data) => {
      // Backend sets httpOnly cookies automatically.
      // Set the hint cookie so Next.js middleware knows we're logged in.
      setToken(data.access_token);
      
      queryClient.invalidateQueries({ queryKey: authKeys.user() });

      // Where to go: the ?redirect= query parameter (set by the middleware, the dashboard
      // gate and the Shopify OAuth callback). Anyone can put it into a link, so only a path
      // on this site is followed; anything else goes to the dashboard.
      // FIXED (2026-12-11, BUG-102): a path kept in sessionStorage ('redirectAfterLogin')
      // came first. Any script on the page can write sessionStorage, and nothing in the app
      // wrote that key any more.
      const urlRedirect = typeof window !== 'undefined'
        ? new URLSearchParams(window.location.search).get('redirect')
        : null;
      router.push(safeRedirectPath(urlRedirect));
    },
  });
}

// Register
export function useRegister() {
  const router = useRouter();

  return useMutation({
    mutationFn: ({
      email,
      password,
      fullName,
    }: {
      email: string;
      password: string;
      fullName: string;
    }) => authApi.register(email, password, fullName),
    onSuccess: () => {
      router.push('/login?registered=true');
    },
  });
}

/**
 * Ask for a password-reset link by e-mail (BUG-352). Stays on the page: the answer is the same
 * whether or not the address has an account, and the page says so.
 */
export function useForgotPassword() {
  return useMutation({
    mutationFn: (email: string) => authApi.forgotPassword(email),
  });
}

/**
 * Set a new password with the token of a reset link (BUG-352). Once it is set, the login page
 * replaces the reset page in the history: the reset page's URL held the token.
 */
export function useResetPassword() {
  const router = useRouter();

  return useMutation({
    mutationFn: ({ token, newPassword }: { token: string; newPassword: string }) =>
      authApi.resetPassword(token, newPassword),
    onSuccess: () => {
      router.replace(AFTER_RESET_PATH);
    },
  });
}

/**
 * Confirm an email address with the token of the link sent to it (BUG-914). The visitor may be
 * signed out, or signed in to another account than the link's: the signed-in account is read
 * again, never marked as confirmed here.
 */
export function useConfirmEmail() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (token: string) => authApi.confirmEmail(token),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: authKeys.user() });
    },
  });
}

/** Email the signed-in account the link that confirms its address (BUG-914). */
export function useSendEmailConfirmation() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: () => authApi.sendEmailConfirmation(),
    onSuccess: async ({ status }) => {
      if (status !== 'already_confirmed') return;
      toast.success('Your email address is already confirmed');
      await queryClient.invalidateQueries({ queryKey: authKeys.user() });
    },
  });
}

/**
 * Sign Out, for every Sign Out button (Topbar, the mobile header, the Sidebar).
 *
 * Leaves at once: forgets this account's cached data, signs out here (hint cookie, in-memory
 * token, auth store) and goes to the login page. The server is told in the background:
 * POST /auth/logout clears the httpOnly session cookies, and gives up after a timeout.
 *
 * FIXED (2026-12-10): the buttons waited for that request before clearing the cache and
 * navigating, with no timeout. While it hung, the next account signed in on the tab was
 * served the previous one's cached data, and the late answer then sent it back to /login.
 * (This replaces useLogout, which nothing used: it called the API with a bare fetch and
 * left the auth store signed in.)
 */
export function useSignOut(): () => void {
  const queryClient = useQueryClient();
  const router = useRouter();
  const logout = useAuthStore((state) => state.logout);

  return useCallback(() => {
    queryClient.clear();
    // Until the server has answered, the session cookies still work: forget again whatever
    // a query still mounted fetched with them meanwhile. A sign-in waits for that answer.
    void logout().finally(() => queryClient.clear());
    router.push('/login');
  }, [queryClient, logout, router]);
}

/**
 * Forget the query cache when a different user signs in on this tab. A backstop for Sign
 * Out, which clears it too: whatever ended the previous session, the next account is never
 * served the previous one's cached data.
 */
export function useClearQueryCacheOnUserChange(queryClient: QueryClient): void {
  useEffect(() => onSignedInUserChange(() => queryClient.clear()), [queryClient]);
}

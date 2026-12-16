'use client';

// frontend/components/features/auth/ResetPasswordForm.tsx

/**
 * Set a new password with the token of a reset link: /reset-password?token=<token> (BUG-352).
 *
 * The token is a credential for the account until it is used. The form reads it from the URL
 * once, when it first renders, and then takes it out of the address bar and of the history
 * entry, so that the browser's history and what the page reports afterwards (Sentry
 * transactions and breadcrumbs, which are redacted as well: lib/sentry.ts) do not keep it.
 */

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { Button, Input } from '@/components/ui';
import { useResetPassword } from '@/lib/hooks/use-auth';
import {
  FORGOT_PASSWORD_PATH,
  RESET_MESSAGES,
  isUnusableResetLink,
  readResetToken,
  resetErrorMessage,
  searchWithoutResetToken,
  validateNewPassword,
} from '@/lib/domain/password-reset';

export function ResetPasswordForm() {
  const searchParams = useSearchParams();
  // Read once: the effect below takes the token out of the URL.
  const [token] = useState(() => readResetToken(searchParams.get('token')));
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [problem, setProblem] = useState<string | null>(null);
  const reset = useResetPassword();

  useEffect(() => {
    const { pathname, search, hash } = window.location;
    const withoutToken = searchWithoutResetToken(search);
    if (withoutToken !== null) {
      // Next.js keeps its router in step with a replaceState called with null state.
      window.history.replaceState(null, '', `${pathname}${withoutToken}${hash}`);
    }
  }, []);

  if (!token) {
    return <ResetLinkProblem message={RESET_MESSAGES.incompleteLink} />;
  }
  if (reset.isError && isUnusableResetLink(reset.error)) {
    return <ResetLinkProblem message={RESET_MESSAGES.unusableLink} />;
  }

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    const invalid = validateNewPassword(password, confirm);
    setProblem(invalid);
    if (!invalid) {
      reset.mutate({ token, newPassword: password });
    }
  };

  const message = problem ?? (reset.isError ? resetErrorMessage(reset.error) : null);
  const busy = reset.isPending || reset.isSuccess;

  return (
    <div>
      <h2 className="text-xl font-semibold text-gray-900 mb-2">Choose a new password</h2>
      <p className="text-sm text-gray-500 mb-6">Use at least 8 characters. You will sign in with it next.</p>

      {message && (
        <div role="alert" className="mb-4 rounded-md bg-red-50 p-3 text-sm text-red-700">
          {message}
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-4">
        <Input
          id="new-password"
          type="password"
          label="New password"
          autoComplete="new-password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          required
          disabled={busy}
        />
        <Input
          id="confirm-new-password"
          type="password"
          label="Confirm new password"
          autoComplete="new-password"
          value={confirm}
          onChange={(event) => setConfirm(event.target.value)}
          required
          disabled={busy}
        />

        <Button type="submit" className="w-full" isLoading={busy} disabled={busy}>
          {busy ? 'Resetting...' : 'Reset password'}
        </Button>
      </form>
    </div>
  );
}

function ResetLinkProblem({ message }: { message: string }) {
  return (
    <div className="text-center">
      <h2 className="text-xl font-semibold text-gray-900 mb-2">This link cannot be used</h2>
      <p className="text-sm text-gray-500 mb-6">{message}</p>
      <Link href={FORGOT_PASSWORD_PATH} className="text-blue-600 hover:text-blue-700 font-medium text-sm">
        Request a new link
      </Link>
      <p className="mt-6 text-sm text-gray-500">
        <Link href="/login" className="text-blue-600 hover:text-blue-700 font-medium">
          Back to sign in
        </Link>
      </p>
    </div>
  );
}

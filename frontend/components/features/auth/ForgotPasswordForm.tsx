'use client';

// frontend/components/features/auth/ForgotPasswordForm.tsx

/**
 * Ask for a password-reset link (BUG-352).
 *
 * The backend answers the same for every address, so as not to tell anyone which addresses have
 * an account, and e-mails a link only to an active account. The page says what is true for
 * every address: if an account exists for it, a link is on its way. It used to say "We sent a
 * password reset link" while nothing was ever sent.
 */

import { useState } from 'react';
import Link from 'next/link';
import { Button, Input } from '@/components/ui';
import { useForgotPassword } from '@/lib/hooks/use-auth';
import { RESET_LINK_VALID_MINUTES, forgotErrorMessage } from '@/lib/domain/password-reset';

export function ForgotPasswordForm() {
  const [email, setEmail] = useState('');
  const forgot = useForgotPassword();

  if (forgot.isSuccess) {
    return <ResetLinkRequested email={forgot.variables} />;
  }

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    forgot.mutate(email.trim());
  };

  return (
    <div>
      <h2 className="text-xl font-semibold text-gray-900 mb-2">Forgot your password?</h2>
      <p className="text-sm text-gray-500 mb-6">
        Enter your email and we&apos;ll send you a link to reset it.
      </p>

      {forgot.isError && (
        <div role="alert" className="mb-4 rounded-md bg-red-50 p-3 text-sm text-red-700">
          {forgotErrorMessage(forgot.error)}
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-4">
        <Input
          id="email"
          type="email"
          label="Email Address"
          placeholder="you@example.com"
          autoComplete="email"
          value={email}
          onChange={(event) => setEmail(event.target.value)}
          required
          disabled={forgot.isPending}
        />

        <Button type="submit" className="w-full" isLoading={forgot.isPending} disabled={forgot.isPending}>
          {forgot.isPending ? 'Sending...' : 'Send reset link'}
        </Button>
      </form>

      <p className="mt-6 text-center text-sm text-gray-500">
        Remember your password?{' '}
        <Link href="/login" className="text-blue-600 hover:text-blue-700 font-medium">
          Sign in
        </Link>
      </p>
    </div>
  );
}

function ResetLinkRequested({ email }: { email: string }) {
  return (
    <div className="text-center">
      <div className="w-12 h-12 bg-green-100 rounded-full flex items-center justify-center mx-auto mb-4">
        <svg className="w-6 h-6 text-green-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
        </svg>
      </div>
      <h2 className="text-xl font-semibold text-gray-900 mb-2">Check your email</h2>
      <p className="text-sm text-gray-500 mb-2">
        If an account exists for <strong>{email}</strong>, we have e-mailed a link to reset your
        password. The link works once, within {RESET_LINK_VALID_MINUTES} minutes.
      </p>
      <p className="text-sm text-gray-500 mb-6">
        No e-mail after a few minutes? Check your spam folder, and that this is the address you
        signed up with.
      </p>
      <Link href="/login" className="text-blue-600 hover:text-blue-700 font-medium text-sm">
        Back to sign in
      </Link>
    </div>
  );
}

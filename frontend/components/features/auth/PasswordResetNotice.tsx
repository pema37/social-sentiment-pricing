'use client';

// frontend/components/features/auth/PasswordResetNotice.tsx

/**
 * The login page's note after a password reset (BUG-352): once the new password is saved, the
 * reset page goes on to the login page (AFTER_RESET_PATH), which says so here. Nothing otherwise.
 */

import { useSearchParams } from 'next/navigation';
import { RESET_MESSAGES, isAfterPasswordReset } from '@/lib/domain/password-reset';

export function PasswordResetNotice() {
  const searchParams = useSearchParams();

  if (!isAfterPasswordReset(searchParams)) {
    return null;
  }

  return (
    <div className="mb-4 p-3 bg-green-50 border border-green-200 rounded-lg">
      <p className="text-sm text-green-700">{RESET_MESSAGES.passwordWasReset}</p>
    </div>
  );
}

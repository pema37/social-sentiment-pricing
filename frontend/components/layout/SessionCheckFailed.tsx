'use client';

// frontend/components/layout/SessionCheckFailed.tsx
//
// The dashboard's card when nothing answered whether the visitor is signed in: the server
// restarting, no network (useAuthStore().sessionCheckFailed). The session is kept, so the visitor
// is not sent to /login. "Try again" asks once more; "Sign in again" is the way out when the
// session cannot be checked for long (a Sign Out on this tab, which then goes to /login).

import { useId, useState } from 'react';
import { Button } from '@/components/ui';
import { useSignOut } from '@/lib/hooks/use-auth';

export function SessionCheckFailed({ onRetry }: { onRetry: () => Promise<void> }) {
  const titleId = useId();
  const [isRetrying, setIsRetrying] = useState(false);
  const signOut = useSignOut();

  const retry = async () => {
    setIsRetrying(true);
    try {
      await onRetry();
    } finally {
      setIsRetrying(false);
    }
  };

  return (
    <div className="min-h-screen bg-gray-50 flex items-center justify-center px-4">
      <section
        aria-labelledby={titleId}
        className="w-full max-w-md rounded-lg border border-gray-200 bg-white p-8 text-center shadow-sm"
      >
        <h2 id={titleId} className="text-lg font-semibold text-gray-900">
          ActualPrice is not answering
        </h2>
        <p role="alert" className="mt-3 text-sm text-gray-600">
          We could not check your session just now. You have not been signed out. Check your internet
          connection or wait a moment, then try again.
        </p>
        <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
          <Button type="button" onClick={() => void retry()} isLoading={isRetrying}>
            Try again
          </Button>
          <Button type="button" variant="secondary" onClick={signOut}>
            Sign in again
          </Button>
        </div>
      </section>
    </div>
  );
}

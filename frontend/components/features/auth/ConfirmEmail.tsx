'use client';

// frontend/components/features/auth/ConfirmEmail.tsx

/**
 * Confirm the account's email address with the token of the link sent to it:
 * /confirm-email?token=<token> (BUG-914).
 *
 * Only the button confirms, never the opening of the page: mail scanners open links. The token is
 * read once and then taken out of the address bar and of the history entry, as on the reset page
 * (ResetPasswordForm).
 */

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { Button } from '@/components/ui';
import { useConfirmEmail } from '@/lib/hooks/use-auth';
import {
  CONFIRM_MESSAGES,
  NOTIFICATION_SETTINGS_PATH,
  confirmErrorMessage,
  isUnusableConfirmationLink,
} from '@/lib/domain/email-confirmation';
import { readResetToken, searchWithoutResetToken } from '@/lib/domain/password-reset';

export function ConfirmEmail() {
  const searchParams = useSearchParams();
  // Read once: the effect below takes the token out of the URL.
  const [token] = useState(() => readResetToken(searchParams.get('token')));
  const confirmation = useConfirmEmail();

  useEffect(() => {
    const { pathname, search, hash } = window.location;
    const withoutToken = searchWithoutResetToken(search);
    if (withoutToken !== null) {
      // Next.js keeps its router in step with a replaceState called with null state.
      window.history.replaceState(null, '', `${pathname}${withoutToken}${hash}`);
    }
  }, []);

  if (confirmation.isSuccess) {
    return <AddressConfirmed />;
  }
  if (!token) {
    return <ConfirmationLinkProblem title="Nothing to confirm here" message={CONFIRM_MESSAGES.incompleteLink} />;
  }
  if (confirmation.isError && isUnusableConfirmationLink(confirmation.error)) {
    return <ConfirmationLinkProblem title="This link cannot be used" message={CONFIRM_MESSAGES.unusableLink} />;
  }

  return (
    <div>
      <h2 className="text-xl font-semibold text-gray-900 mb-2">Confirm your email address</h2>
      <p className="text-sm text-gray-500 mb-6">
        Confirm that this address is yours, so that alert emails can be sent to it. If you have no
        ActualPrice account, close this page.
      </p>

      {confirmation.isError && (
        <div role="alert" className="mb-4 rounded-md bg-red-50 p-3 text-sm text-red-700">
          {confirmErrorMessage(confirmation.error)}
        </div>
      )}

      <Button className="w-full" onClick={() => confirmation.mutate(token)} isLoading={confirmation.isPending}>
        {confirmation.isPending ? 'Confirming...' : 'Confirm email address'}
      </Button>
    </div>
  );
}

function AddressConfirmed() {
  return (
    <div className="text-center">
      <div className="w-12 h-12 bg-green-100 rounded-full flex items-center justify-center mx-auto mb-4">
        <svg className="w-6 h-6 text-green-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
        </svg>
      </div>
      <div role="status">
        <h2 className="text-xl font-semibold text-gray-900 mb-2">Your email address is confirmed</h2>
        <p className="text-sm text-gray-500 mb-6">
          Alert emails can be sent to it now. You choose which ones you get in the notification settings.
        </p>
      </div>
      <NotificationSettingsLink />
    </div>
  );
}

function ConfirmationLinkProblem({ title, message }: { title: string; message: string }) {
  return (
    <div className="text-center">
      <h2 className="text-xl font-semibold text-gray-900 mb-2">{title}</h2>
      <p role="alert" className="text-sm text-gray-500 mb-6">
        {message}
      </p>
      <NotificationSettingsLink />
    </div>
  );
}

/** Replaces this page in the history: without the token, going back to it shows an incomplete link. */
function NotificationSettingsLink() {
  return (
    <Link
      href={NOTIFICATION_SETTINGS_PATH}
      replace
      className="text-blue-600 hover:text-blue-700 font-medium text-sm"
    >
      Go to notification settings
    </Link>
  );
}

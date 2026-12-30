'use client';

// frontend/components/features/settings/EmailConfirmationNotice.tsx

import { Button } from '@/components/ui/Button';
import { sendErrorMessage, unconfirmedAddress } from '@/lib/domain/email-confirmation';
import { useSendEmailConfirmation, useUser } from '@/lib/hooks/use-auth';

/**
 * Says that no alert emails are sent to an address that is not confirmed, and sends the email that
 * confirms it (BUG-914). Nothing for a confirmed address, or while it is not known.
 */
export function EmailConfirmationNotice() {
  // Read again on every visit and return to the tab: the link in the email opens another tab.
  const address = unconfirmedAddress(useUser({ staleTime: 0 }).data);
  const send = useSendEmailConfirmation();
  const wasSent = send.data?.status === 'sent';

  if (!address) return null;

  return (
    <div className="mt-4 p-3 bg-amber-50 border border-amber-200 rounded-lg text-sm text-amber-800 space-y-2">
      <p>
        No alert emails are sent to <strong className="break-all">{address}</strong> until you confirm that this
        address is yours.
      </p>
      {wasSent && (
        <div role="status">
          We have sent a link to <strong className="break-all">{address}</strong>. Open it and press the button on
          the page. No email after a few minutes? Check your spam folder.
        </div>
      )}
      {send.isError && (
        <p role="alert" className="text-red-700">
          {sendErrorMessage(send.error)}
        </p>
      )}
      <Button variant="secondary" size="sm" onClick={() => send.mutate()} isLoading={send.isPending}>
        {send.isPending ? 'Sending...' : wasSent ? 'Send again' : 'Send confirmation email'}
      </Button>
    </div>
  );
}

// frontend/lib/domain/email-confirmation.ts

/**
 * The rules of confirming the account's email address (BUG-914): pure functions, no I/O.
 *
 * No alert email goes out to an address before its owner has confirmed it. The backend emails a
 * link to /confirm-email?token=<token>, and that page sends the token back when its button is
 * pressed. The token has the shape of a reset token and is read with the same functions
 * (./password-reset).
 */

import { parseApiError } from '@/lib/api/errors';
import type { User } from '@/types';
import { RESET_MESSAGES } from './password-reset';

/** Where a new link can be sent from, and where the alerts by email are chosen. */
export const NOTIFICATION_SETTINGS_PATH = '/settings/notifications';

/** What the page of the link says when it did not confirm the address. */
export const CONFIRM_MESSAGES = {
  // Also after a reload of the page that has confirmed the address: nothing in the browser says so then.
  incompleteLink:
    'If you have just confirmed your address, you are done. Otherwise the link is incomplete: open it from the email again, or send a new one from Settings → Notifications.',
  unusableLink:
    'This confirmation link is invalid or has expired, or your account has another address now. If your address still needs confirming, you can send a new link from Settings → Notifications.',
} as const;

/** What the notification settings say when no confirmation email was sent. */
export const SEND_MESSAGES = {
  tooMany:
    'Too many confirmation emails were requested. Check your inbox and your spam folder, or try again later.',
  unavailable:
    'We cannot send confirmation emails right now. Please try again later, or contact support if this keeps happening.',
} as const;

/**
 * The account's address when it is not confirmed, else null. An older backend does not say:
 * unknown is not "not confirmed".
 */
export function unconfirmedAddress(account: Pick<User, 'email' | 'email_verified'> | undefined): string | null {
  return account?.email_verified === false ? account.email : null;
}

/** What to say about a failure that has no text of its own. */
function failureMessage(status: number | undefined): string {
  if (status === 0) return RESET_MESSAGES.unreachable;
  if (status !== undefined && status >= 500) return RESET_MESSAGES.serverError;
  return RESET_MESSAGES.generic;
}

/** True when POST /auth/confirm-email refused the token: another try cannot help, a new link can. */
export function isUnusableConfirmationLink(error: unknown): boolean {
  const { status } = parseApiError(error);
  return status === 400 || status === 422;
}

/** What to tell the user when POST /auth/confirm-email failed. */
export function confirmErrorMessage(error: unknown): string {
  if (isUnusableConfirmationLink(error)) return CONFIRM_MESSAGES.unusableLink;
  const { status } = parseApiError(error);
  return status === 429 ? RESET_MESSAGES.tooManyAttempts : failureMessage(status);
}

/** What to tell the user when POST /users/me/email-confirmation failed. */
export function sendErrorMessage(error: unknown): string {
  const { status } = parseApiError(error);
  if (status === 429) return SEND_MESSAGES.tooMany;
  if (status === 503) return SEND_MESSAGES.unavailable;
  return failureMessage(status);
}

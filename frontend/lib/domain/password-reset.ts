// frontend/lib/domain/password-reset.ts

/**
 * The rules of the password-reset pages (BUG-352): pure functions, no I/O.
 *
 * The backend e-mails a link to /reset-password?token=<token> (POST /auth/forgot-password) and
 * sets the new password with that token (POST /auth/reset-password). The token is a credential
 * for the account for 30 minutes, until it is used.
 */

/** How long a reset link works: backend/core/security.py RESET_TOKEN_EXPIRE_MINUTES. */
export const RESET_LINK_VALID_MINUTES = 30;

/** The backend's rule for a new password (backend/schemas/auth.py ResetPasswordRequest). */
export const PASSWORD_MIN_LENGTH = 8;
export const PASSWORD_MAX_LENGTH = 128;

/** Far longer than any token the backend signs; anything longer is not one. */
export const RESET_TOKEN_MAX_LENGTH = 2048;

/** The login page's query parameter that says a reset has just been completed. */
const RESET_DONE_PARAMETER = 'reset';

/** Where a successful reset goes: the login page, which then says the password was reset. */
export const AFTER_RESET_PATH = `/login?${RESET_DONE_PARAMETER}=true`;

/** Where to ask for a new link. */
export const FORGOT_PASSWORD_PATH = '/forgot-password';

/** The query parameter of a reset link that holds the token. */
const TOKEN_PARAMETER = 'token';

// A JWT: three non-empty base64url parts.
const TOKEN_SHAPE = /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/;

export const RESET_MESSAGES = {
  incompleteLink:
    'This reset link is incomplete. Open the link from the e-mail again, or request a new one.',
  unusableLink: 'This reset link is invalid, expired or already used. Request a new one.',
  passwordTooShort: `Password must be at least ${PASSWORD_MIN_LENGTH} characters.`,
  passwordTooLong: `Password must be at most ${PASSWORD_MAX_LENGTH} characters.`,
  passwordsDiffer: 'Passwords do not match.',
  passwordRule: `The new password must be ${PASSWORD_MIN_LENGTH} to ${PASSWORD_MAX_LENGTH} characters long.`,
  passwordTooCommon:
    'Too many people use this password, or one very like it, so it is easy to guess. Choose another one, such as three or four unrelated words.',
  tooManyAttempts: 'Too many attempts. Please wait a minute and try again.',
  unreachable: 'Unable to connect to the server. Please check your connection and try again.',
  serverError: 'Something went wrong on our side. Please try again in a moment.',
  generic: 'Something went wrong. Please try again.',
  passwordWasReset: 'Your password has been reset. Sign in with your new password.',
} as const;

export const FORGOT_MESSAGES = {
  unavailable: 'Password reset by e-mail is not available right now. Please contact support.',
  tooManyRequests: 'Too many requests. Please wait a minute and try again.',
  invalidEmail: 'Enter a valid e-mail address.',
  unreachable: 'Unable to connect to the server. Please check your connection and try again.',
  generic: 'Something went wrong. Please try again.',
} as const;

/** The reset token in a link's `token` parameter, or null when there is none worth sending. */
export function readResetToken(value: string | null | undefined): string | null {
  const token = value?.trim() ?? '';
  if (!token || token.length > RESET_TOKEN_MAX_LENGTH || !TOKEN_SHAPE.test(token)) {
    return null;
  }
  return token;
}

/**
 * `search` (a location's "?..." part) without the token, to put in the address bar in place of
 * the link the page was opened with; null when there is no token to take out. The other
 * parameters stay.
 */
export function searchWithoutResetToken(search: string): string | null {
  const parameters = new URLSearchParams(search);
  if (!parameters.has(TOKEN_PARAMETER)) {
    return null;
  }
  parameters.delete(TOKEN_PARAMETER);
  const rest = parameters.toString();
  return rest ? `?${rest}` : '';
}

/** True when the login page's `search` parameters are those of AFTER_RESET_PATH. */
export function isAfterPasswordReset(search: { get(name: string): string | null }): boolean {
  return search.get(RESET_DONE_PARAMETER) === 'true';
}

/**
 * What is wrong with a new password typed twice, or null when the backend will take it, unless too
 * many people use it: only the backend has that list (isCommonPasswordRefusal).
 * Characters are counted as the backend counts them (code points, not UTF-16 units).
 */
export function validateNewPassword(password: string, confirm: string): string | null {
  const length = Array.from(password).length;
  if (length < PASSWORD_MIN_LENGTH) {
    return RESET_MESSAGES.passwordTooShort;
  }
  if (length > PASSWORD_MAX_LENGTH) {
    return RESET_MESSAGES.passwordTooLong;
  }
  if (password !== confirm) {
    return RESET_MESSAGES.passwordsDiffer;
  }
  return null;
}

/** The HTTP status of an API error (ApiError: 0 when the server could not be reached), or null. */
function statusOf(error: unknown): number | null {
  if (typeof error === 'object' && error !== null && 'status' in error) {
    const { status } = error as { status: unknown };
    return typeof status === 'number' ? status : null;
  }
  return null;
}

/**
 * True when the sign-up or the reset refused the new password, and nothing else, because too many
 * people use it: a 422 with an error of the type `common_password` (NewPassword in
 * backend/schemas/auth.py, BUG-731). Only the backend has the list.
 */
export function isCommonPasswordRefusal(error: unknown): boolean {
  if (statusOf(error) !== 422) {
    return false;
  }
  const { details } = error as { details?: { detail?: unknown } | null };
  const problems: unknown = details?.detail;
  return (
    Array.isArray(problems) &&
    problems.length > 0 &&
    problems.every((problem: { type?: unknown } | null) => problem?.type === 'common_password')
  );
}

/** True when POST /auth/reset-password refused the token: the link is dead, a new one is needed. */
export function isUnusableResetLink(error: unknown): boolean {
  return statusOf(error) === 400;
}

/** What to tell the user when POST /auth/reset-password failed. */
export function resetErrorMessage(error: unknown): string {
  const status = statusOf(error);
  if (status === 400) return RESET_MESSAGES.unusableLink;
  if (isCommonPasswordRefusal(error)) return RESET_MESSAGES.passwordTooCommon;
  if (status === 422) return RESET_MESSAGES.passwordRule;
  if (status === 429) return RESET_MESSAGES.tooManyAttempts;
  if (status === 0) return RESET_MESSAGES.unreachable;
  if (status !== null && status >= 500) return RESET_MESSAGES.serverError;
  return RESET_MESSAGES.generic;
}

/** What to tell the user when POST /auth/forgot-password failed. */
export function forgotErrorMessage(error: unknown): string {
  const status = statusOf(error);
  if (status === 503) return FORGOT_MESSAGES.unavailable;
  if (status === 429) return FORGOT_MESSAGES.tooManyRequests;
  if (status === 422) return FORGOT_MESSAGES.invalidEmail;
  if (status === 0) return FORGOT_MESSAGES.unreachable;
  return FORGOT_MESSAGES.generic;
}

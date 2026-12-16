// frontend/lib/domain/__tests__/password-reset.test.ts

/**
 * The rules of the password-reset pages (BUG-352): which token a reset link may carry, how the
 * token leaves the address bar, which new passwords the backend takes, and what each refusal
 * tells the user. A refused reset link (400) is a dead link to replace, never "Your session has
 * expired": the user is not signed in at all.
 */

import { describe, it, expect } from 'vitest';
import { ApiError } from '@/lib/api/client';
import {
  AFTER_RESET_PATH,
  FORGOT_MESSAGES,
  PASSWORD_MAX_LENGTH,
  PASSWORD_MIN_LENGTH,
  RESET_LINK_VALID_MINUTES,
  RESET_MESSAGES,
  RESET_TOKEN_MAX_LENGTH,
  forgotErrorMessage,
  isAfterPasswordReset,
  isUnusableResetLink,
  readResetToken,
  resetErrorMessage,
  searchWithoutResetToken,
  validateNewPassword,
} from '@/lib/domain/password-reset';

// The shape of a reset token (three base64url parts); not a real one.
const TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLW5vdC1yZWFs';

describe('readResetToken', () => {
  it('takes a token of three base64url parts', () => {
    expect(readResetToken(TOKEN)).toBe(TOKEN);
  });

  it('ignores white space around it (a link broken over two lines by a mail client)', () => {
    expect(readResetToken(`  ${TOKEN}\n`)).toBe(TOKEN);
  });

  it.each([
    ['nothing', null],
    ['undefined', undefined],
    ['an empty value', ''],
    ['blanks', '   '],
    ['two parts', 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0'],
    ['four parts', `${TOKEN}.more`],
    ['an empty part', 'eyJhbGciOiJIUzI1NiJ9..c2ln'],
    ['standard base64', 'eyJhbGc+iOiJ9.eyJzd/WIiOiJ0In0=.c2ln'],
    ['a space inside', 'eyJhbGci OiJ9.eyJzdWIiOiJ0In0.c2ln'],
    ['markup', '<script>.alert(1).x'],
  ])('refuses %s', (_what, value) => {
    expect(readResetToken(value)).toBeNull();
  });

  it(`refuses more than ${RESET_TOKEN_MAX_LENGTH} characters`, () => {
    const part = 'a'.repeat(RESET_TOKEN_MAX_LENGTH);
    expect(readResetToken(`${part}.${part}.${part}`)).toBeNull();

    const longest = `${'a'.repeat(RESET_TOKEN_MAX_LENGTH - 4)}.b.c`;
    expect(longest).toHaveLength(RESET_TOKEN_MAX_LENGTH);
    expect(readResetToken(longest)).toBe(longest);
  });
});

describe('searchWithoutResetToken', () => {
  it('drops the token', () => {
    expect(searchWithoutResetToken(`?token=${TOKEN}`)).toBe('');
  });

  it('keeps the other parameters', () => {
    expect(searchWithoutResetToken(`?utm_source=email&token=${TOKEN}&lang=en`)).toBe('?utm_source=email&lang=en');
  });

  it('drops every token parameter, even an empty one', () => {
    expect(searchWithoutResetToken(`?token=${TOKEN}&token=`)).toBe('');
  });

  it('says there is nothing to drop when there is no token', () => {
    expect(searchWithoutResetToken('')).toBeNull();
    expect(searchWithoutResetToken('?utm_source=email')).toBeNull();
  });
});

describe('validateNewPassword', () => {
  const ok = 'x'.repeat(PASSWORD_MIN_LENGTH);

  it('takes 8 to 128 characters, typed the same twice', () => {
    expect(PASSWORD_MIN_LENGTH).toBe(8);
    expect(PASSWORD_MAX_LENGTH).toBe(128);
    expect(validateNewPassword(ok, ok)).toBeNull();
    const longest = 'x'.repeat(PASSWORD_MAX_LENGTH);
    expect(validateNewPassword(longest, longest)).toBeNull();
  });

  it('refuses a short password', () => {
    expect(validateNewPassword('', '')).toBe(RESET_MESSAGES.passwordTooShort);
    expect(validateNewPassword('x'.repeat(7), 'x'.repeat(7))).toBe(RESET_MESSAGES.passwordTooShort);
  });

  it('refuses a long password', () => {
    const tooLong = 'x'.repeat(PASSWORD_MAX_LENGTH + 1);
    expect(validateNewPassword(tooLong, tooLong)).toBe(RESET_MESSAGES.passwordTooLong);
  });

  it('refuses two passwords that differ', () => {
    expect(validateNewPassword(ok, `${ok}!`)).toBe(RESET_MESSAGES.passwordsDiffer);
  });

  it('counts characters as the backend does, not UTF-16 units', () => {
    // Four emoji: 8 UTF-16 units in JavaScript, 4 characters for the backend (which refuses them).
    const four = '\u{1F600}'.repeat(4);
    expect(validateNewPassword(four, four)).toBe(RESET_MESSAGES.passwordTooShort);
    // 128 emoji: 256 UTF-16 units, 128 characters: taken.
    const many = '\u{1F600}'.repeat(PASSWORD_MAX_LENGTH);
    expect(validateNewPassword(many, many)).toBeNull();
  });
});

describe('resetErrorMessage', () => {
  const refused = new ApiError(400, 'Invalid or expired reset token');

  it('reads a refused token as a dead link to replace, not as an expired session', () => {
    expect(resetErrorMessage(refused)).toBe(RESET_MESSAGES.unusableLink);
    expect(resetErrorMessage(refused)).not.toMatch(/session/i);
    expect(isUnusableResetLink(refused)).toBe(true);
  });

  it.each([
    [422, RESET_MESSAGES.passwordRule],
    [429, RESET_MESSAGES.tooManyAttempts],
    [0, RESET_MESSAGES.unreachable],
    [500, RESET_MESSAGES.serverError],
    [502, RESET_MESSAGES.serverError],
    [503, RESET_MESSAGES.serverError],
  ])('answers %s with its own message', (status, message) => {
    const error = new ApiError(status, 'backend text');
    expect(resetErrorMessage(error)).toBe(message);
    expect(isUnusableResetLink(error)).toBe(false);
  });

  it('has a message for anything else', () => {
    expect(resetErrorMessage(new Error('boom'))).toBe(RESET_MESSAGES.generic);
    expect(resetErrorMessage(null)).toBe(RESET_MESSAGES.generic);
    expect(isUnusableResetLink(new Error('boom'))).toBe(false);
  });
});

describe('forgotErrorMessage', () => {
  it.each([
    [503, FORGOT_MESSAGES.unavailable],
    [429, FORGOT_MESSAGES.tooManyRequests],
    [422, FORGOT_MESSAGES.invalidEmail],
    [0, FORGOT_MESSAGES.unreachable],
    [500, FORGOT_MESSAGES.generic],
  ])('answers %s with its own message', (status, message) => {
    expect(forgotErrorMessage(new ApiError(status, 'backend text'))).toBe(message);
  });

  it('says that e-mail reset is not available, and whom to ask', () => {
    expect(FORGOT_MESSAGES.unavailable).toMatch(/not available/i);
    expect(FORGOT_MESSAGES.unavailable).toMatch(/support/i);
  });

  it('has a message for anything else', () => {
    expect(forgotErrorMessage(new Error('boom'))).toBe(FORGOT_MESSAGES.generic);
  });
});

describe('RESET_LINK_VALID_MINUTES', () => {
  it('is how long the backend signs a reset token for', () => {
    expect(RESET_LINK_VALID_MINUTES).toBe(30);
  });
});

describe('isAfterPasswordReset', () => {
  it('is true on the page a completed reset goes on to', () => {
    const [, search] = AFTER_RESET_PATH.split('?');
    expect(isAfterPasswordReset(new URLSearchParams(search))).toBe(true);
    expect(isAfterPasswordReset(new URLSearchParams('redirect=%2Fdashboard&reset=true'))).toBe(true);
  });

  it.each([
    ['no parameters', ''],
    ['another value', 'reset=1'],
    ['an empty value', 'reset='],
    ['another parameter', 'registered=true'],
  ])('is false with %s', (_what, search) => {
    expect(isAfterPasswordReset(new URLSearchParams(search))).toBe(false);
  });

  it('has the words the login page shows', () => {
    expect(RESET_MESSAGES.passwordWasReset).toBe('Your password has been reset. Sign in with your new password.');
  });
});

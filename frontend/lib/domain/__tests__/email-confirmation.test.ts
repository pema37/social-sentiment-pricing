// frontend/lib/domain/__tests__/email-confirmation.test.ts

/**
 * The rules of confirming the account's email address (BUG-914): when it counts as not confirmed,
 * and what each refusal tells the user.
 */

import { describe, it, expect } from 'vitest';
import { ApiError } from '@/lib/api/client';
import {
  CONFIRM_MESSAGES,
  SEND_MESSAGES,
  confirmErrorMessage,
  isUnusableConfirmationLink,
  sendErrorMessage,
  unconfirmedAddress,
} from '@/lib/domain/email-confirmation';

const UNREACHABLE = 'Unable to connect to the server. Please check your connection and try again.';
const SERVER_ERROR = 'Something went wrong on our side. Please try again in a moment.';
const GENERIC = 'Something went wrong. Please try again.';

describe('unconfirmedAddress', () => {
  const email = 'merchant@example.com';

  it('is the address the backend says is not confirmed', () => {
    expect(unconfirmedAddress({ email, email_verified: false })).toBe(email);
  });

  it('is null for a confirmed one, and while nothing is known about it', () => {
    expect(unconfirmedAddress({ email, email_verified: true })).toBeNull();
    expect(unconfirmedAddress({ email })).toBeNull(); // an older backend
    expect(unconfirmedAddress(undefined)).toBeNull();
  });
});

describe('a confirmation link that was not accepted', () => {
  it.each([400, 422])('is one to replace (%s), and the text says where', (status) => {
    const refused = new ApiError(status, 'This confirmation link is not valid any more');

    expect(isUnusableConfirmationLink(refused)).toBe(true);
    expect(confirmErrorMessage(refused)).toBe(CONFIRM_MESSAGES.unusableLink);
    expect(CONFIRM_MESSAGES.unusableLink).toContain('Settings → Notifications');
  });

  it.each([
    [429, 'Too many attempts. Please wait a minute and try again.'],
    [0, UNREACHABLE],
    [500, SERVER_ERROR],
    [503, SERVER_ERROR],
    [404, GENERIC],
  ])('may still work after a %s', (status, message) => {
    const failed = new ApiError(status, 'backend text');

    expect(isUnusableConfirmationLink(failed)).toBe(false);
    expect(confirmErrorMessage(failed)).toBe(message);
  });

  it('has a text for anything else', () => {
    expect(isUnusableConfirmationLink(new Error('boom'))).toBe(false);
    expect(confirmErrorMessage(new Error('boom'))).toBe(GENERIC);
  });
});

describe('sendErrorMessage', () => {
  it.each([
    [429, SEND_MESSAGES.tooMany],
    [503, SEND_MESSAGES.unavailable],
    [0, UNREACHABLE],
    [500, SERVER_ERROR],
    [400, GENERIC],
  ])('answers %s with its own text', (status, message) => {
    expect(sendErrorMessage(new ApiError(status, 'backend text'))).toBe(message);
  });
});

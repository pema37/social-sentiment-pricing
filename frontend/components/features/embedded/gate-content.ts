// frontend/components/features/embedded/gate-content.ts
//
// What the embedded gate shows for each state of the sign-in inside the Shopify admin (BUG-902's
// frontend half, design R9 4.4): a fixed title, the state's fixed text
// (lib/domain/embedded-session.ts, embeddedSessionMessage) and one action. Pure: no React, no
// calls. Never a server's or a browser's text.

import {
  embeddedSessionMessage,
  retryActionOf,
  type EmbeddedSessionStatus,
  type InstallFailureStatus,
  type InstallProgress,
} from '@/lib/domain/embedded-session';
import { RESET_MESSAGES } from '@/lib/domain/password-reset';

/**
 * What a card's button does:
 * - `sign_in`: the sign-in again, in place (the hook's retry(); no reload of the frame);
 * - `connect_store`: the install start again with retry=1 (the hook's connectStore()).
 */
export type GateActionKind = 'sign_in' | 'connect_store';

export interface GateAction {
  kind: GateActionKind;
  label: string;
}

export interface GateCard {
  title: string;
  message: string;
  /** True while something is under way: the card shows a spinner. */
  busy: boolean;
  /** The card's one action, or null while it is working (or for needs_account, whose forms are the action). */
  action: GateAction | null;
}

/** The states the gate shows a card for: every one but `ready`. */
export type GateCardStatus = Exclude<EmbeddedSessionStatus, 'ready'>;

const TITLES: Record<GateCardStatus, string> = {
  connecting: 'Connecting to Shopify',
  bridge_unavailable: 'Shopify did not answer',
  session_refused: 'Your Shopify session was not confirmed',
  needs_install: 'Connecting your store',
  needs_connect: 'Your store is not connected',
  connect_failed: 'Connecting did not finish',
  needs_account: 'Link this store to ActualPrice',
  ambiguous: 'This store is linked to more than one account',
  inactive: 'This account is deactivated',
  admin_account: 'This store uses an administrator account',
  unavailable: 'Sign-in is not available right now',
  rate_limited: 'Too many attempts',
  error: 'Something went wrong',
};

const TRY_AGAIN: GateAction = { kind: 'sign_in', label: 'Try again' };
/**
 * ambiguous, inactive and admin_account need a person; once support has helped, or the store was
 * disconnected in that account, the sign-in can be checked again.
 */
const CHECK_AGAIN: GateAction = { kind: 'sign_in', label: 'Check again' };
const CONNECT_STORE: GateAction = { kind: 'connect_store', label: 'Connect store' };
const CONNECT_AGAIN: GateAction = { kind: 'connect_store', label: 'Try again' };

function actionOf(status: GateCardStatus, install: InstallProgress): GateAction | null {
  switch (status) {
    case 'connecting':
    case 'needs_account':
      return null;
    case 'needs_install':
      // Shopify's page was opened at the top: if the admin did not go there, a click does it again.
      return install.phase === 'opened' ? CONNECT_STORE : null;
    case 'needs_connect':
      return CONNECT_STORE;
    case 'connect_failed':
      return CONNECT_AGAIN;
    case 'ambiguous':
    case 'inactive':
    case 'admin_account':
      return CHECK_AGAIN;
    default:
      return retryActionOf(status) === 'sign_in' ? TRY_AGAIN : null;
  }
}

const FALLBACK_MESSAGE = 'Something went wrong while connecting to ActualPrice. Try again.';

/** The card of a state that is not `ready` (null for `ready`: the app is shown). */
export function gateCardOf(status: EmbeddedSessionStatus, install: InstallProgress): GateCard | null {
  if (status === 'ready') return null;
  return {
    title: TITLES[status],
    message: embeddedSessionMessage(status) ?? FALLBACK_MESSAGE,
    busy: status === 'connecting' || (status === 'needs_install' && install.phase !== 'opened'),
    action: actionOf(status, install),
  };
}

// ---------------------------------------------------------------------------
// The banner over a ready app
// ---------------------------------------------------------------------------

export interface BannerContent {
  message: string;
  /** The button's label, or null while it is working. */
  actionLabel: string | null;
  busy: boolean;
}

export const CLAIM_BANNER_TEXT =
  'This store has a newer connection to Shopify that no account owns yet. Review it to link it to this account.';
export const RECONNECT_BANNER_TEXT = 'This store needs to be reconnected to Shopify to keep its prices in sync.';

/**
 * The Reconnect banner (4.4.3), from the install start's progress: a button, never an automatic
 * step. A failed start shows the failure's fixed text and lets the merchant try again.
 */
export function reconnectBannerOf(install: InstallProgress): BannerContent {
  if (install.phase === 'starting') return { message: 'Opening Shopify...', actionLabel: null, busy: true };
  if (install.phase === 'failed') {
    const failure: InstallFailureStatus = install.failure ?? 'error';
    return { message: embeddedSessionMessage(failure) ?? FALLBACK_MESSAGE, actionLabel: 'Try again', busy: false };
  }
  return { message: RECONNECT_BANNER_TEXT, actionLabel: 'Reconnect', busy: false };
}

// ---------------------------------------------------------------------------
// Linking the store to an account (4.4.2): the fixed texts
// ---------------------------------------------------------------------------

/** The claim page's warning (components/features/integrations/ClaimConfirmation.tsx), word for word. */
export const CLAIM_PAGE_WARNING = 'Only continue if you connected this store yourself. If you did not, choose Cancel.';

/** What linking a shop to an account gives away inside the admin (design 4.4.2, step 3). */
export const SHARED_ACCOUNT_WARNING =
  "Anyone who can open ActualPrice in this store's Shopify admin will be able to use this account, its other stores included.";

/**
 * What the account card says above each step of linking the store. (The steps' names are those of
 * use-embedded-account-link.ts.) Its forms say so themselves: the state's own text.
 */
export const ACCOUNT_LINK_STEP_TEXTS = {
  reading: 'You are signed in. The store is linked once you have confirmed it.',
  confirm: 'Check the store and the account, then confirm.',
  claiming: 'You confirmed the store and the account.',
} as const;

export const ACCOUNT_LINK_TEXTS = {
  signInRefused: 'That email and password do not match an ActualPrice account.',
  accountInactive: 'This ActualPrice account has been deactivated. Please contact support.',
  adminAccount: 'Administrator accounts cannot be used inside Shopify. Sign in with another account, or create one.',
  tooManyAttempts: 'Too many attempts. Wait a minute, then try again.',
  /** The sign-in's 429: a minute's limit for this network, or up to 15 minutes after wrong passwords. */
  signInTooMany:
    'Too many attempts. Try again in a few minutes, or reset your password and open the emailed link on this device.',
  signInFailed: 'Signing in did not work. Check your connection and try again.',
  emailTaken: 'An account with this email already exists. Sign in instead.',
  registerInvalid: 'Check the email address and the password.',
  registerFailed: 'Creating the account did not work. Check your connection and try again.',
  passwordsDiffer: 'The two passwords do not match.',
  passwordTooShort: 'Use at least 8 characters for the password.',
  passwordTooCommon: RESET_MESSAGES.passwordTooCommon,
  registeredSignIn: 'Your account was created. Sign in to link this store.',
  previewFailed: 'The store connection could not be read. Sign in again to try once more.',
  claimFailed: 'Linking the store did not work. Sign in again to try once more.',
  cancelled: 'Linking was cancelled. Sign in again whenever you are ready.',
  claimGone: "This store's connection changed while you were signing in. Sign in again to link it.",
} as const;

/** The fixed texts of the claim banner's review (the app's own session, no sign-in). */
export const CLAIM_REVIEW_TEXTS = {
  previewFailed: 'The store connection could not be read. Try again later.',
  claimFailed: 'Linking the store did not work. Try again later.',
  gone: 'This connection is no longer waiting to be linked.',
  linked: 'Store linked. Updating...',
  notUpdated: 'The store was linked, but this page could not be updated yet. Check again in a moment.',
} as const;

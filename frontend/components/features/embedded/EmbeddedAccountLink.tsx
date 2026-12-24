'use client';

// frontend/components/features/embedded/EmbeddedAccountLink.tsx
//
// The gate's needs_account card (design R9 4.4.2): the shop's install is done and waits for an
// account. Sign in, or create an account, inside the frame; then the preview and the armed
// confirmation; then the claim, and the exchange runs again. The flow and the linking token are in
// useEmbeddedAccountLink; this component only renders it. No /login page, no auth store, no
// navigation: everything stays in the frame.

import { useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { Button, Input } from '@/components/ui';
import { embeddedSessionMessage } from '@/lib/domain/embedded-session';
import { EmbeddedCard } from './EmbeddedCard';
import { EmbeddedClaim } from './EmbeddedClaim';
import { ACCOUNT_LINK_STEP_TEXTS, gateCardOf } from './gate-content';
import { StepText, moveFocusTo } from './step-focus';
import { useEmbeddedAccountLink, type AccountLink, type AccountLinkForm } from './use-embedded-account-link';

export interface EmbeddedAccountLinkProps {
  claimIntegrationId: string;
  shop: string | null;
  /** Why the merchant is asked (again), shown on the form at first; or null. */
  initialNotice?: string | null;
  /** True when the merchant's own action led here: the card takes the keyboard focus. */
  takesFocus?: boolean;
  onLinked: () => void;
  onClaimGone: () => void;
}

const WORKING_TEXT: Partial<Record<AccountLink['phase'], string>> = {
  signing_in: 'Signing in...',
  registering: 'Creating your account...',
  reading: 'Checking your store connection...',
};

/** The card's text for the step the merchant is at: the forms' own, then one per step after them. */
function cardTextOf(phase: AccountLink['phase']): string {
  if (phase === 'reading' || phase === 'confirm' || phase === 'claiming') return ACCOUNT_LINK_STEP_TEXTS[phase];
  return embeddedSessionMessage('needs_account') ?? '';
}

export function EmbeddedAccountLink({
  claimIntegrationId,
  shop,
  initialNotice = null,
  takesFocus = false,
  onLinked,
  onClaimGone,
}: EmbeddedAccountLinkProps) {
  const link = useEmbeddedAccountLink({ claimIntegrationId, initialNotice, onLinked, onClaimGone });
  const card = gateCardOf('needs_account', { phase: 'idle', failure: null });
  const working = WORKING_TEXT[link.phase];
  // The merchant changed between the two forms: the new one's first field takes the focus. A form
  // that comes back with a notice leaves it to the notice.
  const [formChosen, setFormChosen] = useState(false);
  const formTakesFocus = formChosen && link.notice === null;
  // The card's title takes the focus only when the card comes up. Its text changes with the steps,
  // and each step puts the focus where it belongs itself.
  const titleTakesFocus = takesFocus && initialNotice === null && link.phase === 'form' && link.notice === null;
  const choose = (form: AccountLinkForm) => {
    setFormChosen(true);
    link.showForm(form);
  };

  return (
    <EmbeddedCard
      title={card?.title ?? 'Link this store to ActualPrice'}
      message={cardTextOf(link.phase)}
      shop={shop}
      takesFocus={titleTakesFocus}
    >
      {link.notice && (
        <StepText
          role="alert"
          className="mt-4 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800"
        >
          {link.notice}
        </StepText>
      )}
      <div className="mt-6 text-left">
        {working ? (
          <StepText role="status" className="text-center text-sm text-gray-500">
            {working}
          </StepText>
        ) : (link.phase === 'confirm' || link.phase === 'claiming') && link.preview ? (
          <EmbeddedClaim
            preview={link.preview}
            claiming={link.phase === 'claiming'}
            onConfirm={link.confirm}
            onCancel={link.cancel}
          />
        ) : link.form === 'register' ? (
          <RegisterForm link={link} takesFocus={formTakesFocus} onSignIn={() => choose('sign_in')} />
        ) : (
          <SignInForm
            key={link.email}
            link={link}
            takesFocus={formTakesFocus}
            onCreateAccount={() => choose('register')}
          />
        )}
      </div>
    </EmbeddedCard>
  );
}

/** The first field of a form the merchant chose takes the focus. */
function useFirstField(takesFocus: boolean) {
  const field = useRef<HTMLInputElement>(null);
  useLayoutEffect(() => {
    if (takesFocus) moveFocusTo(field.current);
  }, [takesFocus]);
  return field;
}

interface SignInFormProps {
  link: AccountLink;
  takesFocus: boolean;
  onCreateAccount: () => void;
}

function SignInForm({ link, takesFocus, onCreateAccount }: SignInFormProps) {
  const firstField = useFirstField(takesFocus);
  const [email, setEmail] = useState(link.email);
  const [password, setPassword] = useState('');

  const submit = (event: FormEvent) => {
    event.preventDefault();
    link.signIn(email, password);
  };

  return (
    <form onSubmit={submit} className="space-y-4" aria-label="Sign in to ActualPrice">
      <Input
        ref={firstField}
        id="embedded-sign-in-email"
        type="email"
        label="Email Address"
        autoComplete="email"
        value={email}
        onChange={(event) => setEmail(event.target.value)}
        required
      />
      <Input
        id="embedded-sign-in-password"
        type="password"
        label="Password"
        autoComplete="current-password"
        value={password}
        onChange={(event) => setPassword(event.target.value)}
        required
      />
      <div className="text-right">
        {/* Opens at top level, in a tab of its own: the e-mailed link opens there anyway. */}
        <a
          href="/forgot-password"
          target="_blank"
          rel="noopener noreferrer"
          className="text-sm text-blue-600 hover:text-blue-700"
        >
          Forgot password?
        </a>
      </div>
      <Button type="submit" className="w-full">
        Sign in
      </Button>
      <p className="text-center text-sm text-gray-500">
        No ActualPrice account yet?{' '}
        <button
          type="button"
          onClick={onCreateAccount}
          className="font-medium text-blue-600 hover:text-blue-700"
        >
          Create an account
        </button>
      </p>
    </form>
  );
}

interface RegisterFormProps {
  link: AccountLink;
  takesFocus: boolean;
  onSignIn: () => void;
}

// A refused sign-up mounts this form again: the hook gives back the name and the e-mail, and the
// passwords are typed again.
function RegisterForm({ link, takesFocus, onSignIn }: RegisterFormProps) {
  const firstField = useFirstField(takesFocus);
  const [fullName, setFullName] = useState(link.fullName);
  const [email, setEmail] = useState(link.email);
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');

  const submit = (event: FormEvent) => {
    event.preventDefault();
    link.register(fullName, email, password, confirmPassword);
  };

  return (
    <form onSubmit={submit} className="space-y-4" aria-label="Create an ActualPrice account">
      <Input
        ref={firstField}
        id="embedded-register-name"
        type="text"
        label="Full Name"
        autoComplete="name"
        value={fullName}
        onChange={(event) => setFullName(event.target.value)}
        required
      />
      <Input
        id="embedded-register-email"
        type="email"
        label="Email Address"
        autoComplete="email"
        value={email}
        onChange={(event) => setEmail(event.target.value)}
        required
      />
      <Input
        id="embedded-register-password"
        type="password"
        label="Password"
        autoComplete="new-password"
        value={password}
        onChange={(event) => setPassword(event.target.value)}
        required
      />
      <Input
        id="embedded-register-confirm"
        type="password"
        label="Confirm Password"
        autoComplete="new-password"
        value={confirmPassword}
        onChange={(event) => setConfirmPassword(event.target.value)}
        required
      />
      <Button type="submit" className="w-full">
        Create account
      </Button>
      <p className="text-center text-sm text-gray-500">
        Already have an account?{' '}
        <button
          type="button"
          onClick={onSignIn}
          className="font-medium text-blue-600 hover:text-blue-700"
        >
          Sign in
        </button>
      </p>
    </form>
  );
}

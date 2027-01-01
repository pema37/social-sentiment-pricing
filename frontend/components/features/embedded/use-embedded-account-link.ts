'use client';

// frontend/components/features/embedded/use-embedded-account-link.ts
//
// Linking a shop to an ActualPrice account inside the Shopify admin (BUG-902's frontend half,
// design R9 4.4.2). Two flows, both over the claim calls of lib/api/integrations.ts:
//
// useEmbeddedAccountLink: the exchange answered 409 SHOP_NOT_LINKED with an integration to claim.
//   1. Sign in (POST /auth/login), or create an account (POST /auth/register, which answers 201
//      without a token) and then sign in. Both go out without a cookie (embedded mode), and
//      neither touches the browser's standalone session: no auth store, no hint cookie, no
//      /auth/logout.
//   2. The access token of the sign-in's answer is the LINKING TOKEN. It lives only in this hook's
//      state and goes only to GET /auth/me and the two claim calls, by the API client's
//      per-request bearer option.
//      It never enters the bearer slot. The answer's refresh token is never read.
//   3. GET /integrations/{id}/claim with it: the shop and the account, as the server names them.
//      GET /auth/me with it: an administrator's account is refused here, because the exchange would
//      refuse it once the shop is linked to it (403 ADMIN_ACCOUNT), and the app would never open.
//   4. After the merchant confirms (the armed button of ClaimConfirmation.tsx):
//      POST /integrations/{id}/claim with it. Then the token is dropped and the exchange runs again
//      (onLinked: the app opens).
//   Cancel, or any failure: the token is dropped and the sign-in form comes back with a message.
//   A 404 (the integration is gone: a newer install replaced it) drops the token and asks for a
//   new exchange (onClaimGone), which names the integration to claim now.
//
// useEmbeddedClaimReview: a ready app whose exchange names an integration nobody owns (the claim
//   banner). The same preview and confirmation with the app's own session; no sign-in.
//
// FIXED (2026-12-23): neither shows a button while a call is under way, and none of the calls had a
// time limit: a server that did not answer left the merchant on "Signing in..." or "Checking your
// store connection..." until the app was reloaded. Each one has 30 seconds now (lib/auth/
// sign-in-call.ts), then counts as failed; what it answers later is not used.

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { authApi } from '@/lib/api/auth';
import { ApiError } from '@/lib/api/client';
import { withinTheLimit } from '@/lib/auth/sign-in-call';
import { claimIntegration, getClaimPreview, type ClaimPreview } from '@/lib/api/integrations';
import { isCommonPasswordRefusal } from '@/lib/domain/password-reset';
import { ACCOUNT_LINK_TEXTS, CLAIM_REVIEW_TEXTS } from './gate-content';

/** The shortest password the sign-up accepts (the register page's rule). */
export const MIN_PASSWORD_LENGTH = 8;

export type AccountLinkForm = 'sign_in' | 'register';

/**
 * - `form`: the sign-in or the sign-up form (`form`);
 * - `signing_in`, `registering`, `reading` (the preview), `claiming`: a call is under way;
 * - `confirm`: the preview is shown with the armed button.
 */
export type AccountLinkPhase = 'form' | 'signing_in' | 'registering' | 'reading' | 'confirm' | 'claiming';

export interface AccountLink {
  form: AccountLinkForm;
  phase: AccountLinkPhase;
  /** The e-mail last sent, to fill either form with when it comes back; '' before. */
  email: string;
  /** The name last sent with a sign-up, to fill that form with when it comes back; '' before. */
  fullName: string;
  /** A fixed text for the form (a refusal, a cancel), or null. */
  notice: string | null;
  /** The shop and the account the claim would link (phase confirm and claiming). */
  preview: ClaimPreview | null;
  signIn: (email: string, password: string) => void;
  register: (fullName: string, email: string, password: string, confirmPassword: string) => void;
  showForm: (form: AccountLinkForm) => void;
  confirm: () => void;
  cancel: () => void;
}

export interface UseEmbeddedAccountLinkOptions {
  /** The unowned integration the exchange named (a UUID). */
  claimIntegrationId: string;
  /** A text to show on the form at first (e.g. why the merchant is asked again), or null. */
  initialNotice?: string | null;
  /** The claim succeeded: run the exchange again. */
  onLinked: () => void;
  /** The integration is gone (404): run the exchange again, which names the current one. */
  onClaimGone: () => void;
}

function statusOf(error: unknown): number | null {
  return error instanceof ApiError ? error.status : null;
}

function signInRefusal(error: unknown): string {
  switch (statusOf(error)) {
    case 401:
      return ACCOUNT_LINK_TEXTS.signInRefused;
    case 403:
      return ACCOUNT_LINK_TEXTS.accountInactive;
    case 429:
      return ACCOUNT_LINK_TEXTS.signInTooMany;
    default:
      return ACCOUNT_LINK_TEXTS.signInFailed;
  }
}

function registerRefusal(error: unknown): string {
  switch (statusOf(error)) {
    case 400:
    case 409:
      return ACCOUNT_LINK_TEXTS.emailTaken;
    case 422:
      return isCommonPasswordRefusal(error)
        ? ACCOUNT_LINK_TEXTS.passwordTooCommon
        : ACCOUNT_LINK_TEXTS.registerInvalid;
    case 429:
      return ACCOUNT_LINK_TEXTS.tooManyAttempts;
    default:
      return ACCOUNT_LINK_TEXTS.registerFailed;
  }
}

/** Only the access token of a sign-in's answer is read (never its refresh token). */
function accessTokenOf(answer: unknown): string | null {
  if (!answer || typeof answer !== 'object') return null;
  const token = (answer as { access_token?: unknown }).access_token;
  return typeof token === 'string' && token !== '' ? token : null;
}

/**
 * Counts the flows: a flow whose number is no longer the current one (cancelled, replaced, or the
 * component unmounted) sets nothing when its call answers.
 * `waitFor` gives each call its time limit; it rejects at once when the component unmounts.
 */
function useFlowCounter() {
  const counter = useRef(0);
  const mounted = useRef<AbortController | null>(null); // aborted by the unmount
  useEffect(() => {
    const controller = new AbortController();
    mounted.current = controller;
    return () => {
      mounted.current = null;
      counter.current += 1;
      controller.abort();
    };
  }, []);
  const start = useCallback(() => {
    counter.current += 1;
    return counter.current;
  }, []);
  const isCurrent = useCallback((flow: number) => mounted.current !== null && counter.current === flow, []);
  const current = useCallback(() => counter.current, []);
  const waitFor = useCallback(
    <T>(call: () => Promise<T>): Promise<T> => withinTheLimit(mounted.current?.signal ?? AbortSignal.abort(), call),
    []
  );
  return useMemo(() => ({ start, isCurrent, current, waitFor }), [start, isCurrent, current, waitFor]);
}

export function useEmbeddedAccountLink({
  claimIntegrationId,
  initialNotice = null,
  onLinked,
  onClaimGone,
}: UseEmbeddedAccountLinkOptions): AccountLink {
  const [form, setForm] = useState<AccountLinkForm>('sign_in');
  const [phase, setPhase] = useState<AccountLinkPhase>('form');
  const [email, setEmail] = useState('');
  const [fullName, setFullName] = useState('');
  const [notice, setNotice] = useState<string | null>(initialNotice);
  const [preview, setPreview] = useState<ClaimPreview | null>(null);
  // The linking token: component state only; dropped on success, cancel and failure.
  const [linkingToken, setLinkingToken] = useState<string | null>(null);
  const flows = useFlowCounter();

  /** Drops the token and the preview, and shows the sign-in form with `message`. */
  const backToSignIn = useCallback((message: string | null) => {
    setLinkingToken(null);
    setPreview(null);
    setForm('sign_in');
    setPhase('form');
    setNotice(message);
  }, []);

  /** Sign in, then read the preview with the linking token. */
  const signInAndRead = useCallback(
    async (flow: number, signInEmail: string, password: string, afterSignUp: boolean) => {
      setPhase('signing_in');
      let linking: string | null;
      try {
        linking = accessTokenOf(await flows.waitFor(() => authApi.login(signInEmail, password)));
      } catch (error) {
        if (flows.isCurrent(flow)) {
          backToSignIn(afterSignUp ? ACCOUNT_LINK_TEXTS.registeredSignIn : signInRefusal(error));
        }
        return;
      }
      if (!flows.isCurrent(flow)) return;
      if (linking === null) {
        backToSignIn(ACCOUNT_LINK_TEXTS.signInFailed);
        return;
      }

      setLinkingToken(linking);
      setPhase('reading');
      try {
        const [account, found] = await flows.waitFor(() =>
          Promise.all([authApi.accountOf(linking), getClaimPreview(claimIntegrationId, { bearer: linking })])
        );
        if (!flows.isCurrent(flow)) return;
        if (account.role === 'ADMIN') {
          backToSignIn(ACCOUNT_LINK_TEXTS.adminAccount);
          return;
        }
        setPreview(found);
        setPhase('confirm');
      } catch (error) {
        if (!flows.isCurrent(flow)) return;
        if (statusOf(error) === 404) {
          backToSignIn(null);
          onClaimGone();
          return;
        }
        backToSignIn(ACCOUNT_LINK_TEXTS.previewFailed);
      }
    },
    [claimIntegrationId, flows, backToSignIn, onClaimGone]
  );

  const signIn = useCallback(
    (signInEmail: string, password: string) => {
      if (phase !== 'form') return;
      setNotice(null);
      setEmail(signInEmail);
      void signInAndRead(flows.start(), signInEmail, password, false);
    },
    [phase, flows, signInAndRead]
  );

  const register = useCallback(
    (name: string, signUpEmail: string, password: string, confirmPassword: string) => {
      if (phase !== 'form') return;
      if (password.length < MIN_PASSWORD_LENGTH) {
        setNotice(ACCOUNT_LINK_TEXTS.passwordTooShort);
        return;
      }
      if (password !== confirmPassword) {
        setNotice(ACCOUNT_LINK_TEXTS.passwordsDiffer);
        return;
      }
      const flow = flows.start();
      setNotice(null);
      // The form goes away while the call runs: a refusal brings it back with these.
      setEmail(signUpEmail);
      setFullName(name);
      setPhase('registering');
      void (async () => {
        try {
          // 201 with the new user and no token: sign in with the same e-mail and password.
          await flows.waitFor(() => authApi.register(signUpEmail, password, name));
        } catch (error) {
          if (!flows.isCurrent(flow)) return;
          setPhase('form');
          setNotice(registerRefusal(error));
          return;
        }
        if (!flows.isCurrent(flow)) return;
        await signInAndRead(flow, signUpEmail, password, true);
      })();
    },
    [phase, flows, signInAndRead]
  );

  const confirm = useCallback(() => {
    const linking = linkingToken;
    if (phase !== 'confirm' || linking === null) return;
    const flow = flows.current();
    setPhase('claiming');
    void (async () => {
      try {
        await flows.waitFor(() => claimIntegration(claimIntegrationId, { bearer: linking }));
      } catch (error) {
        if (!flows.isCurrent(flow)) return;
        if (statusOf(error) === 404) {
          backToSignIn(null);
          onClaimGone();
          return;
        }
        backToSignIn(ACCOUNT_LINK_TEXTS.claimFailed);
        return;
      }
      if (!flows.isCurrent(flow)) return;
      // Linked: the token is dropped, and the exchange runs again (it answers 200 now).
      setLinkingToken(null);
      setPreview(null);
      onLinked();
    })();
  }, [phase, linkingToken, flows, claimIntegrationId, backToSignIn, onClaimGone, onLinked]);

  const cancel = useCallback(() => {
    flows.start();
    backToSignIn(ACCOUNT_LINK_TEXTS.cancelled);
  }, [flows, backToSignIn]);

  const showForm = useCallback(
    (next: AccountLinkForm) => {
      if (phase !== 'form') return;
      setForm(next);
      setNotice(null);
    },
    [phase]
  );

  return { form, phase, email, fullName, notice, preview, signIn, register, showForm, confirm, cancel };
}

// ─────────────────────────────────────────────────────────────────────────────
// The claim banner of a ready app (the app's own session)
// ─────────────────────────────────────────────────────────────────────────────

/**
 * - `closed`: the banner offers "Review";
 * - `reading`, `claiming`: a call is under way;
 * - `confirm`: the preview with the armed button;
 * - `failed`: a fixed text, and the banner again;
 * - `linked`: the claim succeeded and the exchange runs again. Its answer takes the banner away (it
 *   no longer names the integration, or names another one);
 * - `not_updated`: that exchange could not be done, or still named the integration (it had started
 *   before the claim): `checkAgain` runs it once more. There is nothing left to review.
 */
export type ClaimReviewPhase = 'closed' | 'reading' | 'confirm' | 'claiming' | 'failed' | 'linked' | 'not_updated';

export interface ClaimReview {
  phase: ClaimReviewPhase;
  preview: ClaimPreview | null;
  notice: string | null;
  /** True once the merchant chose Cancel: the banner stays hidden for this integration. */
  dismissed: boolean;
  open: () => void;
  confirm: () => void;
  cancel: () => void;
  /** In `not_updated`: run the exchange again. */
  checkAgain: () => void;
}

export interface UseEmbeddedClaimReviewOptions {
  claimIntegrationId: string;
  /**
   * The claim succeeded, or the integration is gone: run the exchange again, keeping the app, and
   * call `onAnswered` once it is over, whatever it ended with.
   */
  onChanged: (onAnswered?: () => void) => void;
}

export function useEmbeddedClaimReview({ claimIntegrationId, onChanged }: UseEmbeddedClaimReviewOptions): ClaimReview {
  const [phase, setPhase] = useState<ClaimReviewPhase>('closed');
  const [preview, setPreview] = useState<ClaimPreview | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const flows = useFlowCounter();

  const fail = useCallback(
    (error: unknown, failure: string) => {
      setPreview(null);
      setPhase('failed');
      if (statusOf(error) === 404) {
        setNotice(CLAIM_REVIEW_TEXTS.gone);
        onChanged();
        return;
      }
      setNotice(failure);
    },
    [onChanged]
  );

  const open = useCallback(() => {
    if (phase !== 'closed' && phase !== 'failed') return;
    const flow = flows.start();
    setNotice(null);
    setPhase('reading');
    flows.waitFor(() => getClaimPreview(claimIntegrationId)).then(
      (found) => {
        if (!flows.isCurrent(flow)) return;
        setPreview(found);
        setPhase('confirm');
      },
      (error: unknown) => {
        if (flows.isCurrent(flow)) fail(error, CLAIM_REVIEW_TEXTS.previewFailed);
      }
    );
  }, [phase, flows, claimIntegrationId, fail]);

  /** Linked: the exchange again. If this banner is still there when it is over, say so. */
  const update = useCallback(
    (flow: number) => {
      setPhase('linked');
      onChanged(() => {
        if (flows.isCurrent(flow)) setPhase('not_updated');
      });
    },
    [flows, onChanged]
  );

  const checkAgain = useCallback(() => {
    if (phase === 'not_updated') update(flows.start());
  }, [phase, flows, update]);

  const confirm = useCallback(() => {
    if (phase !== 'confirm') return;
    const flow = flows.current();
    setPhase('claiming');
    flows.waitFor(() => claimIntegration(claimIntegrationId)).then(
      () => {
        if (!flows.isCurrent(flow)) return;
        setPreview(null);
        update(flow);
      },
      (error: unknown) => {
        if (flows.isCurrent(flow)) fail(error, CLAIM_REVIEW_TEXTS.claimFailed);
      }
    );
  }, [phase, flows, claimIntegrationId, fail, update]);

  const cancel = useCallback(() => {
    flows.start();
    setPreview(null);
    setNotice(null);
    setPhase('closed');
    setDismissed(true);
  }, [flows]);

  return { phase, preview, notice, dismissed, open, confirm, cancel, checkAgain };
}

'use client';

// frontend/components/features/embedded/EmbeddedGate.tsx
//
// The dashboard's gate inside the Shopify admin (BUG-902's frontend half, design R9 4.4). Its
// children (the shell and the page) render only once the sign-in is `ready`: the app JWT is held
// and the account was read. Every other state shows one card with a fixed text and one action,
// and nothing here navigates: "Try again" repeats the sign-in in place (no reload of the frame,
// no /login), "Connect store" asks the install start again, which opens Shopify's authorize page
// at the top (the session hook does that).
//
// EmbeddedSessionBanner is the banner over a ready app: the claim of a newer connection nobody
// owns (4.4.2) before the Reconnect button (4.4.3). A store can need both: once the merchant chose
// Cancel, or the review failed, the Reconnect banner shows too.
//
// What the merchant's own action brings up takes the keyboard focus (step-focus.tsx); a card or a
// banner that shows on its own does not.

import { useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { Button } from '@/components/ui';
import type { EmbeddedSession } from '@/lib/hooks/use-embedded-session';
import { EmbeddedAccountLink } from './EmbeddedAccountLink';
import { EmbeddedCard } from './EmbeddedCard';
import { EmbeddedClaim } from './EmbeddedClaim';
import {
  ACCOUNT_LINK_TEXTS,
  CLAIM_BANNER_TEXT,
  CLAIM_REVIEW_TEXTS,
  gateCardOf,
  reconnectBannerOf,
} from './gate-content';
import { StepText, moveFocusTo } from './step-focus';
import { useEmbeddedClaimReview } from './use-embedded-account-link';

export interface EmbeddedGateProps {
  /** The embedded sign-in (useShopifyEmbedded().session). */
  session: EmbeddedSession;
  /** The app: rendered only in `ready`. */
  children: ReactNode;
}

export function EmbeddedGate({ session, children }: EmbeddedGateProps) {
  // Survives the account card: shown on it again after a new exchange (a claim that was gone).
  const [notice, setNotice] = useState<string | null>(null);
  // The merchant used a card's button: the cards that follow take the focus, until the app opens.
  const [acted, setActed] = useState(false);
  if (acted && session.status === 'ready') setActed(false);

  if (session.status === 'ready') return <>{children}</>;

  if (session.status === 'needs_account' && session.claimIntegrationId !== null) {
    return (
      <EmbeddedAccountLink
        key={session.claimIntegrationId}
        claimIntegrationId={session.claimIntegrationId}
        shop={session.shop}
        initialNotice={notice}
        takesFocus={acted}
        onLinked={() => {
          setActed(true);
          setNotice(null);
          session.retry();
        }}
        onClaimGone={() => {
          setActed(true);
          setNotice(ACCOUNT_LINK_TEXTS.claimGone);
          session.retry();
        }}
      />
    );
  }

  // needs_account always carries a claim id (lib/domain/embedded-session.ts); without one, "Try again".
  const status = session.status === 'needs_account' ? 'error' : session.status;
  const card = gateCardOf(status, session.install);
  if (card === null) return null;
  const action = card.action;
  const act = action?.kind === 'connect_store' ? session.connectStore : session.retry;
  return (
    <EmbeddedCard
      title={card.title}
      message={card.message}
      shop={session.shop}
      busy={card.busy}
      tone={card.busy || status === 'needs_install' ? 'status' : 'alert'}
      actionLabel={action?.label ?? null}
      takesFocus={acted}
      onAction={() => {
        setActed(true);
        act();
      }}
    />
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// The banner over a ready app
// ─────────────────────────────────────────────────────────────────────────────

export function EmbeddedSessionBanner({ session }: { session: EmbeddedSession }) {
  if (session.status !== 'ready' || session.banner === null) return null;
  if (session.banner === 'claim' && session.session?.claimIntegrationId) {
    return (
      <ClaimBanner
        key={session.session.claimIntegrationId}
        claimIntegrationId={session.session.claimIntegrationId}
        session={session}
      />
    );
  }
  if (session.banner === 'reconnect') return <ReconnectBanner session={session} />;
  return null;
}

const BANNER = 'mb-6 rounded-lg border border-amber-200 bg-amber-50 p-4 text-sm text-amber-800';

function ClaimBanner({ claimIntegrationId, session }: { claimIntegrationId: string; session: EmbeddedSession }) {
  const review = useEmbeddedClaimReview({ claimIntegrationId, onChanged: session.refresh });
  // The connection the store has now is broken as well: the claim is offered first, but a merchant
  // who refuses it, or whose review fails, must still be able to repair that one.
  const needsReconnect = session.session?.needsReconnect === true;
  if (review.dismissed) return needsReconnect ? <ReconnectBanner session={session} takesFocus /> : null;

  if ((review.phase === 'confirm' || review.phase === 'claiming') && review.preview) {
    return (
      <section aria-label="Link a store connection" className="mb-6 rounded-lg border border-gray-200 bg-white p-6 shadow-sm">
        <EmbeddedClaim
          preview={review.preview}
          claiming={review.phase === 'claiming'}
          onConfirm={review.confirm}
          onCancel={review.cancel}
        />
      </section>
    );
  }

  // The store is linked: nothing left to review. The banner goes with the exchange's answer; until
  // then it says so, and when that answer did not take it away, the merchant can ask again.
  if (review.phase === 'linked' || review.phase === 'not_updated') {
    const updating = review.phase === 'linked';
    return (
      <>
        <section aria-label="Newer store connection" className={BANNER}>
          <StepText role={updating ? 'status' : 'alert'}>
            {updating ? CLAIM_REVIEW_TEXTS.linked : CLAIM_REVIEW_TEXTS.notUpdated}
          </StepText>
          {!updating && (
            <Button type="button" size="sm" className="mt-3" onClick={review.checkAgain}>
              Check again
            </Button>
          )}
        </section>
        {needsReconnect && !updating && <ReconnectBanner session={session} />}
      </>
    );
  }

  return (
    <>
      <section aria-label="Newer store connection" className={BANNER}>
        {review.notice ? <StepText role="alert">{review.notice}</StepText> : <p>{CLAIM_BANNER_TEXT}</p>}
        {review.phase === 'reading' ? (
          <StepText role="status" className="mt-3">
            Checking the store connection...
          </StepText>
        ) : (
          <Button type="button" size="sm" className="mt-3" onClick={review.open}>
            Review
          </Button>
        )}
      </section>
      {needsReconnect && review.phase === 'failed' && <ReconnectBanner session={session} />}
    </>
  );
}

/** `takesFocus`: the merchant's Cancel brought it up. */
function ReconnectBanner({ session, takesFocus = false }: { session: EmbeddedSession; takesFocus?: boolean }) {
  const content = reconnectBannerOf(session.install);
  const text = useRef<HTMLParagraphElement>(null);
  const [acted, setActed] = useState(takesFocus);
  useLayoutEffect(() => {
    if (acted) moveFocusTo(text.current);
  }, [acted, content.message, content.actionLabel]);
  const connect = () => {
    setActed(true);
    session.connectStore();
  };
  return (
    <section aria-label="Store connection" className={BANNER}>
      <p ref={text} tabIndex={-1} role={session.install.phase === 'failed' ? 'alert' : 'status'}>
        {content.message}
      </p>
      {content.actionLabel && (
        <Button type="button" size="sm" className="mt-3" onClick={connect}>
          {content.actionLabel}
        </Button>
      )}
    </section>
  );
}

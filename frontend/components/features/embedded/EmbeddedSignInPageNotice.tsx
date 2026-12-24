'use client';

// frontend/components/features/embedded/EmbeddedSignInPageNotice.tsx
//
// What a framed visitor of a sign-in page sees when the shop is not known (design R9 4.7): inside
// the Shopify admin the app signs in through Shopify, so there is no sign-in page. The page is not
// left on its own (the middleware could send the visitor back here); "Open ActualPrice" goes to the
// dashboard on a click, where the embedded gate signs in.

import { EmbeddedCard } from './EmbeddedCard';

export const SIGN_IN_PAGE_NOTICE_TITLE = 'ActualPrice opens inside your Shopify admin';
export const SIGN_IN_PAGE_NOTICE_TEXT =
  'Here you are signed in through Shopify, so there is no sign-in page. Open ActualPrice to continue.';

export function EmbeddedSignInPageNotice({ onOpen }: { onOpen: () => void }) {
  return (
    <EmbeddedCard
      title={SIGN_IN_PAGE_NOTICE_TITLE}
      message={SIGN_IN_PAGE_NOTICE_TEXT}
      actionLabel="Open ActualPrice"
      onAction={onOpen}
    />
  );
}

/** While the framed visitor is sent back into the app. */
export function EmbeddedReturning() {
  return <EmbeddedCard title="Opening ActualPrice" message="Opening ActualPrice..." busy />;
}

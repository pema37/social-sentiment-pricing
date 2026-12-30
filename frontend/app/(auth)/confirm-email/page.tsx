// frontend/app/(auth)/confirm-email/page.tsx
// Confirm Email Page: the page a confirmation email links to, /confirm-email?token=<token>
// (BUG-914). Like the reset page, it sends no Referer and asks search engines to leave it out:
// until the component takes the token out of the address bar, the URL holds it.

import { Suspense } from 'react';
import type { Metadata } from 'next';
import { ConfirmEmail } from '@/components/features/auth';

export const metadata: Metadata = {
  title: 'Confirm your email address | ActualPrice',
  referrer: 'no-referrer',
  robots: { index: false, follow: false },
};

export default function ConfirmEmailPage() {
  // useSearchParams (in the component) needs a Suspense boundary.
  return (
    <Suspense fallback={null}>
      <ConfirmEmail />
    </Suspense>
  );
}

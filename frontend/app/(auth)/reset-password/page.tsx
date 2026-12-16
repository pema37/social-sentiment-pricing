// frontend/app/(auth)/reset-password/page.tsx
// Reset Password Page: the page a password-reset e-mail links to, /reset-password?token=<token>
// (BUG-352). The form takes the token out of the address bar as soon as it opens; until then
// the URL holds it, so the page sends no Referer and asks search engines to leave it out.

import { Suspense } from 'react';
import type { Metadata } from 'next';
import { ResetPasswordForm } from '@/components/features/auth';

export const metadata: Metadata = {
  title: 'Reset your password | ActualPrice',
  referrer: 'no-referrer',
  robots: { index: false, follow: false },
};

export default function ResetPasswordPage() {
  // useSearchParams (in the form) needs a Suspense boundary.
  return (
    <Suspense fallback={null}>
      <ResetPasswordForm />
    </Suspense>
  );
}

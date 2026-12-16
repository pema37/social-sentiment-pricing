// frontend/app/(auth)/forgot-password/page.tsx
// Forgot Password Page: asks for a password-reset link by e-mail (BUG-352).

import { ForgotPasswordForm } from '@/components/features/auth';

export default function ForgotPasswordPage() {
  return <ForgotPasswordForm />;
}

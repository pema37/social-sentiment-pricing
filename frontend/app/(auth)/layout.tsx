// Auth Layout
// Wraps every page of this folder.
// Inside Shopify none of them shows: the gate sends the visitor back into the app (embedded-gate.tsx).

import { AuthShell } from '@/components/layout';
import { AuthEmbeddedGate } from './embedded-gate';

export default function AuthLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <AuthEmbeddedGate>
      <AuthShell>{children}</AuthShell>
    </AuthEmbeddedGate>
  );
}


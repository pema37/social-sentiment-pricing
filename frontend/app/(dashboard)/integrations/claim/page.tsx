'use client';

// frontend/app/(dashboard)/integrations/claim/page.tsx
//
// A link to this page names a store connection nobody owns yet (?integration_id=...): an
// install completed while signed out, or a connection the callback kept for a claim. The
// confirmation, and why it is built the way it is, is in
// components/features/integrations/ClaimConfirmation.tsx.

import { Suspense } from 'react';
import { useSearchParams } from 'next/navigation';
import {
  ClaimFlow,
  Spinner,
  integrationIdFromLink,
} from '@/components/features/integrations/ClaimConfirmation';

export default function ClaimIntegrationPage() {
  return (
    <Suspense fallback={<div className="flex min-h-[60vh] items-center justify-center"><Spinner /></div>}>
      <ClaimIntegrationContent />
    </Suspense>
  );
}

function ClaimIntegrationContent() {
  const searchParams = useSearchParams();
  const integrationId = integrationIdFromLink(searchParams.get('integration_id'));
  return <ClaimFlow key={integrationId ?? 'missing'} integrationId={integrationId} />;
}

'use client';

import { useDocumentMode } from '@/lib/hooks/use-document-mode';

/**
 * Keeps the demo pages out of the app inside Shopify. It asks the document, as the gate of the
 * sign-in pages does, not the address: `?embedded=1` can be missing in the admin's frame, and
 * anybody can type it outside (BUG-1130).
 */
export function DemoEmbeddedGate({ children }: { children: React.ReactNode }) {
  const mode = useDocumentMode();

  // Neither the demo nor the notice until the browser has said where it runs.
  if (mode === 'unknown') {
    return <div className="min-h-screen" />;
  }

  if (mode === 'embedded') {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 p-8">
        <div className="text-center max-w-md">
          <h2 className="text-lg font-semibold text-gray-900 mb-2">
            Demo Not Available
          </h2>
          <p className="text-sm text-gray-500">
            Demo pages are not available inside the Shopify app.
            Access your pricing tools from the dashboard.
          </p>
        </div>
      </div>
    );
  }

  return <>{children}</>;
}


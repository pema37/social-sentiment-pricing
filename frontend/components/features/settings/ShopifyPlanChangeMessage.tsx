// frontend/components/features/settings/ShopifyPlanChangeMessage.tsx
'use client';

import { useEffect, useRef } from 'react';
import { Info } from 'lucide-react';

interface ShopifyPlanChangeMessageProps {
  /** The API's text about the change that was just made (planChangeMessage); nothing is seen without one. */
  message: string | null;
}

/**
 * What a change to Free or a cancellation came to, in the API's words (BUG-986). The page threw
 * them away, so the merchant never learned that another store goes on paying for the plan, or that
 * Shopify may go on billing a store that was deleted here.
 *
 * The live region is always on the page, empty until there is a message, so that a screen reader
 * announces it: one that is added with its text already in it is often not announced.
 */
export function ShopifyPlanChangeMessage({ message }: ShopifyPlanChangeMessageProps) {
  const banner = useRef<HTMLDivElement>(null);

  // It shows at the top of the page, and the Cancel button is at its end.
  useEffect(() => {
    if (message) banner.current?.scrollIntoView?.({ block: 'center' });
  }, [message]);

  return (
    <div
      ref={banner}
      role="status"
      className={message ? 'p-4 bg-blue-50 border border-blue-200 rounded-lg flex items-start gap-3' : 'sr-only'}
    >
      {message && (
        <>
          <Info className="w-5 h-5 text-blue-600 shrink-0" aria-hidden="true" />
          <p className="text-sm text-blue-700">{message}</p>
        </>
      )}
    </div>
  );
}

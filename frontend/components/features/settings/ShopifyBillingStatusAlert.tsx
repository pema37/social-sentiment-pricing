// frontend/components/features/settings/ShopifyBillingStatusAlert.tsx
'use client';

import { useId } from 'react';
import Link from 'next/link';
import { AlertCircle, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { billingStatusProblem } from '@/lib/hooks/use-shopify-billing';

/** Why the plan buttons are disabled while the subscription status is unknown (billingStatusUnknown). */
export const PLANS_NEED_STATUS_TEXT = 'Plans can be changed once your subscription status can be read.';

interface ShopifyBillingStatusAlertProps {
  /** The billing status query's error; nothing is shown without one. */
  error: unknown;
  onRetry: () => void;
  isRetrying?: boolean;
}

/**
 * Why the billing page could not read the store's subscription (R9-F, BUG-507 follow-up): the
 * API's text as an alert, and the way out. GET /shopify/billing/status answers 400 with a text
 * asking to reconnect the store when its connection cannot be used: a link to the Integrations
 * page, where the store is reconnected. Any other failure (a 5xx, no answer) gets "Try again".
 */
export function ShopifyBillingStatusAlert({ error, onRetry, isRetrying = false }: ShopifyBillingStatusAlertProps) {
  const messageId = useId();
  const problem = billingStatusProblem(error);
  if (!problem) return null;

  return (
    <div className="p-4 bg-red-50 border border-red-200 rounded-lg flex items-start gap-3">
      <AlertCircle className="w-5 h-5 text-red-600 shrink-0 mt-0.5" aria-hidden="true" />
      <div className="flex-1 space-y-3">
        <div id={messageId} role="alert">
          <p className="font-medium text-red-800">Couldn&apos;t check your subscription</p>
          <p className="text-sm text-red-700">{problem.message}</p>
        </div>
        {problem.needsReconnect ? (
          <Link
            href="/integrations"
            aria-describedby={messageId}
            className="inline-block text-sm font-medium text-red-800 underline hover:text-red-900 focus:outline-none focus-visible:ring-2 focus-visible:ring-red-500 rounded"
          >
            Go to Integrations to reconnect your store
          </Link>
        ) : (
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={onRetry}
            isLoading={isRetrying}
            aria-describedby={messageId}
          >
            <RefreshCw className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
            Try again
          </Button>
        )}
      </div>
    </div>
  );
}

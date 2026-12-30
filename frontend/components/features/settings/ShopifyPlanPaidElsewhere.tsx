// frontend/components/features/settings/ShopifyPlanPaidElsewhere.tsx
'use client';

import Link from 'next/link';
import { AlertCircle } from 'lucide-react';
import { paidElsewhereWarning, paidInAnotherStoreText } from '@/lib/domain/shopify-billing';
import type { ShopifyBillingStatusResponse } from '@/types/payment';

interface PaidElsewhereProps {
  status: ShopifyBillingStatusResponse | undefined;
}

/**
 * In the Current Plan card while another store of the account pays for the plan (BUG-980): the card
 * said "No active subscription". The API says the second sentence too, when it refuses a change of
 * plan, but the plan buttons are disabled here.
 */
export function PaidInAnotherStore({ status }: PaidElsewhereProps) {
  return (
    <div className="text-sm text-gray-500 mt-1 space-y-1">
      <p>{paidInAnotherStoreText(status)}</p>
      <p>
        If you have uninstalled ActualPrice there, delete that store under{' '}
        <Link href="/integrations" className="text-blue-600 hover:underline">
          Integrations
        </Link>{' '}
        first.
      </p>
    </div>
  );
}

/** The merchant pays twice, or would after starting a plan in this store (paidElsewhereWarning). */
export function PaidElsewhereWarning({ status }: PaidElsewhereProps) {
  const warning = paidElsewhereWarning(status);
  if (!warning) return null;

  return (
    <div className="p-4 bg-yellow-50 border border-yellow-200 rounded-lg flex items-start gap-3">
      <AlertCircle className="w-5 h-5 text-yellow-600 shrink-0 mt-0.5" aria-hidden="true" />
      <div>
        <p className="font-medium text-yellow-800">{warning.title}</p>
        <p className="text-sm text-yellow-700">{warning.text}</p>
      </div>
    </div>
  );
}

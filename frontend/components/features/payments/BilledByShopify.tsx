// frontend/components/features/payments/BilledByShopify.tsx

'use client';

import Link from 'next/link';
import { AlertCircle } from 'lucide-react';
import { billedByShopifyTexts, planOnHoldText } from '@/lib/domain/shopify-billing';
import type { Subscription } from '@/types/payment';

interface BilledByShopifyProps {
  subscription: Subscription | undefined;
  /** For the buttons it explains (aria-describedby). */
  id?: string;
  className?: string;
}

/**
 * On the website's plan pages while Shopify bills the plan (BUG-1114): who bills it, and where it is
 * changed. The pages said that it is paid with MNEE, and offered every other plan. The API says the
 * last sentence too, when it refuses a change of plan, but the plan buttons are disabled here.
 */
export function BilledByShopify({ subscription, id, className = '' }: BilledByShopifyProps) {
  const texts = billedByShopifyTexts(subscription);
  if (!texts) return null;

  return (
    <div
      id={id}
      className={`p-4 bg-blue-50 border border-blue-200 rounded-lg text-sm text-blue-700 space-y-1 ${className}`}
    >
      <p className="font-medium text-blue-800">{texts.title}</p>
      <p>{texts.text}</p>
      {subscription?.billed_through === 'store' && (
        <p>
          If you have uninstalled ActualPrice there, use the Shopify admin of another connected store or, if there is
          none, delete the store under{' '}
          <Link href="/integrations" className="underline">
            Integrations
          </Link>
          . Then you can change the plan here.
        </p>
      )}
    </div>
  );
}

/** Why the account has the limits of the Free plan while a payment to Shopify is outstanding. */
export function PlanOnHold({ subscription }: Pick<BilledByShopifyProps, 'subscription'>) {
  const text = planOnHoldText(subscription);
  if (!text) return null;

  return (
    <div className="mt-4 bg-yellow-50 border border-yellow-200 rounded-lg p-4 flex items-start gap-3">
      <AlertCircle className="h-5 w-5 text-yellow-600 shrink-0" aria-hidden="true" />
      <div>
        <p className="font-medium text-yellow-800">Subscription On Hold</p>
        <p className="text-sm text-yellow-700">{text}</p>
      </div>
    </div>
  );
}

// frontend/components/features/pricing/ReviewReasons.tsx

import Link from 'next/link';
import { AUTO_PRICING_IS_OFF, reasonsForReview, type AutomationSettings } from '@/lib/domain/recommendation-review';
import type { PriceRecommendation } from '@/types';

interface ReviewReasonsProps {
  recommendation: PriceRecommendation;
  /** The merchant's pricing settings; without them (not loaded) only the engine's own reasons show. */
  settings?: AutomationSettings;
  /** The product's Auto-Pricing switch; undefined while the product is not loaded. */
  autoPricing?: boolean;
}

/** Why a pending recommendation waits for the merchant instead of being applied automatically. */
export function ReviewReasons({ recommendation, settings, autoPricing }: ReviewReasonsProps) {
  const reasons = reasonsForReview(recommendation, settings, autoPricing);
  if (reasons.length === 0) return null;

  return (
    <div className="p-3 mb-4 bg-amber-50 border border-amber-200 rounded-lg text-sm text-amber-700">
      <p className="font-medium">Needs your review</p>
      <ul className="list-disc pl-5">
        {reasons.map((reason) => (
          <li key={reason}>
            {reason === AUTO_PRICING_IS_OFF ? (
              <Link href={`/products/${recommendation.product_id}`} className="underline hover:no-underline">
                {reason}
              </Link>
            ) : (
              reason
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

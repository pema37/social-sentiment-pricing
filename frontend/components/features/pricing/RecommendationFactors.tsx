// frontend/components/features/pricing/RecommendationFactors.tsx

import { Card } from '@/components/ui/Card';
import { factorGroups } from '@/lib/domain/recommendation-factors';
import type { PriceRecommendation } from '@/types';

/** The detail page's Contributing Factors card: each factor in its own unit (review F4). */
export function RecommendationFactors({ factors }: Pick<PriceRecommendation, 'factors'>) {
  const groups = factorGroups(factors);

  return (
    <Card padding="md">
      <h2 className="text-lg font-semibold text-gray-900 mb-4">Contributing Factors</h2>

      {groups.length === 0 ? (
        <p className="text-gray-500 text-sm">No detailed factors available.</p>
      ) : (
        <div className="space-y-6">
          {groups.map((group) => (
            <section key={group.title}>
              <h3 className="text-sm font-semibold text-gray-700 mb-2">{group.title}</h3>
              <dl className="space-y-2">
                {group.rows.map(({ label, value }, index) => (
                  <div
                    key={`${label}-${index}`}
                    className="flex items-center justify-between gap-4 p-3 bg-gray-50 rounded-lg text-sm"
                  >
                    <dt className="text-gray-700">{label}</dt>
                    <dd className="text-gray-900 text-right">{value}</dd>
                  </div>
                ))}
              </dl>
            </section>
          ))}
        </div>
      )}
    </Card>
  );
}

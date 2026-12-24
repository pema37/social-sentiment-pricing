// frontend/components/features/pricing/RecommendationNote.tsx

import { AlertCircle } from 'lucide-react';
import { applyNoteOf } from '@/lib/domain/recommendation-review';
import type { PriceRecommendation } from '@/types';

/**
 * Why a pending recommendation is back in review, as the backend noted it ("The last apply did not
 * finish. Review and approve it again."), for where the merchant decides. Nothing without a note.
 */
export function RecommendationNote({ recommendation }: { recommendation: PriceRecommendation }) {
  const note = applyNoteOf(recommendation);
  if (!note) return null;

  return (
    <div role="note" className="flex items-start gap-2 p-3 mb-4 bg-amber-50 border border-amber-200 rounded-lg">
      <AlertCircle className="h-4 w-4 text-amber-500 shrink-0 mt-0.5" />
      <p className="text-sm text-amber-700">{note}</p>
    </div>
  );
}

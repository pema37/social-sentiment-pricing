// frontend/components/features/pricing/RecommendationTimeline.tsx

'use client';

import { ExternalLink } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { merchantDecision, recommendationStatusLabel } from '@/lib/domain/recommendation-review';
import { cn, formatDate } from '@/lib/utils';
import type { PriceRecommendation } from '@/types';

interface RecommendationTimelineProps {
  recommendation: PriceRecommendation;
  /** Opens the pricing rule that triggered the recommendation. */
  onViewRule: (ruleId: string) => void;
}

/**
 * When the price was applied: only for a recommendation that was applied.
 *
 * FIXED (2026-12-11, pricing OQ8): "Applied" was shown whenever applied_at was set. The backend
 * also sets applied_at when an apply starts (the claim that keeps a second apply out), so an
 * approved recommendation whose apply was running, or had failed and was released, read
 * "Applied".
 */
export function appliedAtOf(recommendation: Pick<PriceRecommendation, 'status' | 'applied_at'>): string | null {
  return recommendation.status === 'applied' && recommendation.applied_at ? recommendation.applied_at : null;
}

function TimelineRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-center justify-between">
      <span className="text-sm text-gray-500">{label}</span>
      <span className="text-sm text-gray-900">{value}</span>
    </div>
  );
}

/**
 * The recommendation detail page's Timeline card: its dates, the rejection reason and the rule.
 *
 * FIXED (2026-12-23, review F3 and F6): it read rule_id and expires_at, which the API never sent,
 * and called an automatic apply "Reviewed" (it set reviewed_at too until that day).
 */
export function RecommendationTimeline({ recommendation, onViewRule }: RecommendationTimelineProps) {
  const { triggered_rule_id: ruleId, rejection_reason: reason } = recommendation;
  const appliedAt = appliedAtOf(recommendation);
  const decision = merchantDecision(recommendation);
  const isRejected = recommendation.status === 'rejected';

  return (
    <Card padding="md">
      <h2 className="text-lg font-semibold text-gray-900 mb-4">
        Timeline
      </h2>

      <div className="space-y-4">
        <TimelineRow label="Created" value={formatDate(recommendation.created_at)} />
        <TimelineRow label="Expires" value={formatDate(recommendation.valid_until)} />

        {decision && recommendation.reviewed_at && (
          <TimelineRow label={decision} value={formatDate(recommendation.reviewed_at)} />
        )}

        {appliedAt && <TimelineRow label={recommendationStatusLabel(recommendation)} value={formatDate(appliedAt)} />}

        {/* On any but a rejected one it is the backend's note about an apply that failed. */}
        {reason && (
          <div className="pt-3 border-t border-gray-100">
            <p className="text-sm text-gray-500 mb-1">{isRejected ? 'Rejection Reason' : 'Last apply attempt'}</p>
            <p
              className={cn(
                'text-sm p-3 rounded-lg',
                isRejected ? 'text-red-700 bg-red-50' : 'text-amber-700 bg-amber-50'
              )}
            >
              {reason}
            </p>
          </div>
        )}

        {ruleId && (
          <div className="flex items-center justify-between pt-3 border-t border-gray-100">
            <span className="text-sm text-gray-500">Triggered by Rule</span>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => onViewRule(ruleId)}
              className="p-0 h-auto"
            >
              <ExternalLink className="h-4 w-4 mr-1" />
              View Rule
            </Button>
          </div>
        )}
      </div>
    </Card>
  );
}

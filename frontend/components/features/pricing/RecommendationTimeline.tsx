// frontend/components/features/pricing/RecommendationTimeline.tsx

'use client';

import { ExternalLink } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { formatDate } from '@/lib/utils';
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

/** The recommendation detail page's Timeline card: its dates, the rejection reason and the rule. */
export function RecommendationTimeline({ recommendation, onViewRule }: RecommendationTimelineProps) {
  const appliedAt = appliedAtOf(recommendation);
  const ruleId = recommendation.rule_id;

  return (
    <Card padding="md">
      <h2 className="text-lg font-semibold text-gray-900 mb-4">
        Timeline
      </h2>

      <div className="space-y-4">
        <TimelineRow label="Created" value={formatDate(recommendation.created_at)} />
        <TimelineRow label="Expires" value={formatDate(recommendation.expires_at)} />

        {recommendation.reviewed_at && (
          <TimelineRow label="Reviewed" value={formatDate(recommendation.reviewed_at)} />
        )}

        {appliedAt && <TimelineRow label="Applied" value={formatDate(appliedAt)} />}

        {recommendation.rejection_reason && (
          <div className="pt-3 border-t border-gray-100">
            <p className="text-sm text-gray-500 mb-1">Rejection Reason</p>
            <p className="text-sm text-red-700 bg-red-50 p-3 rounded-lg">
              {recommendation.rejection_reason}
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

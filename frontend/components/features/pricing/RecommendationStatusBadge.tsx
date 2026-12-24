// frontend/components/features/pricing/RecommendationStatusBadge.tsx

import { AlertCircle, CheckCircle2, Clock, XCircle, Zap, type LucideIcon } from 'lucide-react';
import { merchantDecision, recommendationStatusLabel } from '@/lib/domain/recommendation-review';
import { cn } from '@/lib/utils';
import type { PriceRecommendation, RecommendationStatus } from '@/types';

const STYLES: Record<RecommendationStatus, { color: string; icon: LucideIcon }> = {
  pending: { color: 'bg-yellow-100 text-yellow-800', icon: Clock },
  auto_approved: { color: 'bg-blue-100 text-blue-800', icon: Zap },
  approved: { color: 'bg-green-100 text-green-800', icon: CheckCircle2 },
  rejected: { color: 'bg-red-100 text-red-800', icon: XCircle },
  applied: { color: 'bg-emerald-100 text-emerald-800', icon: CheckCircle2 },
  expired: { color: 'bg-gray-100 text-gray-800', icon: AlertCircle },
};

const SIZES = {
  sm: { badge: 'gap-1 px-2 py-1 text-xs', icon: 'h-3 w-3' },
  md: { badge: 'gap-2 px-3 py-1.5 text-sm', icon: 'h-4 w-4' },
};

interface RecommendationStatusBadgeProps {
  recommendation: Pick<PriceRecommendation, 'status' | 'reviewed_by' | 'reviewed_at'>;
  size?: keyof typeof SIZES;
}

/**
 * A recommendation's status, and who decided: "Applied automatically", or "Applied" with
 * "Approved by you" under it (review F6).
 */
export function RecommendationStatusBadge({ recommendation, size = 'sm' }: RecommendationStatusBadgeProps) {
  const { status } = recommendation;
  const { color, icon: Icon } = STYLES[status] ?? STYLES.expired;
  const approval = status === 'applied' ? merchantDecision(recommendation) : null;

  return (
    <div className="flex flex-col items-end gap-1">
      <span className={cn('inline-flex items-center rounded-full font-medium', SIZES[size].badge, color)}>
        <Icon className={SIZES[size].icon} />
        {recommendationStatusLabel(recommendation)}
      </span>
      {approval && <span className="text-xs text-gray-500">{approval}</span>}
    </div>
  );
}

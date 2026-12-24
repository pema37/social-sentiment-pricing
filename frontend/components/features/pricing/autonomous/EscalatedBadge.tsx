// frontend/components/features/pricing/autonomous/EscalatedBadge.tsx

import type { PipelineVariant } from './agents';

const STYLES: Record<PipelineVariant, string> = {
  demo: 'bg-orange-900/50 text-orange-300',
  dashboard: 'border border-orange-500/30 bg-orange-500/10 text-orange-700',
};

interface EscalatedBadgeProps {
  variant?: PipelineVariant;
  className?: string;
}

/**
 * Marks the Strategist's decision when it was escalated: nothing was written, and a human is
 * asked to review the recommendation. A warning, shown where a finished step shows "Complete".
 */
export function EscalatedBadge({ variant = 'dashboard', className = '' }: EscalatedBadgeProps) {
  return (
    <span
      className={[
        'inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-medium',
        STYLES[variant],
        className,
      ]
        .filter(Boolean)
        .join(' ')}
    >
      <span aria-hidden="true">⚠</span>
      Escalated for human review
    </span>
  );
}

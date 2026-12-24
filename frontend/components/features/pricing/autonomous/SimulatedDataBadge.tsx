// frontend/components/features/pricing/autonomous/SimulatedDataBadge.tsx

import type { PipelineVariant } from './agents';

const STYLES: Record<PipelineVariant, string> = {
  demo: 'border-zinc-500 text-zinc-300',
  dashboard: 'border-slate-400 text-slate-600',
};

interface SimulatedDataBadgeProps {
  variant?: PipelineVariant;
}

/**
 * Marks a pipeline event that rests on simulated demo data (the stream's simulated_inputs
 * flag): the agents' market functions answered with canned values, not measurements. The flag's
 * own name is never shown.
 */
export function SimulatedDataBadge({ variant = 'dashboard' }: SimulatedDataBadgeProps) {
  return (
    <span
      title="The agents' market data in this run is simulated demo data, not measured."
      className={`inline-flex items-center whitespace-nowrap rounded-full border border-dashed px-2 py-0.5 text-xs font-medium ${STYLES[variant]}`}
    >
      Simulated demo data
    </span>
  );
}

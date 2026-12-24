// frontend/components/features/pricing/autonomous/AgentEventCard.tsx

import { formatLocaleTime } from '@/lib/domain/dates';
import type { AutonomousAgentEvent } from '@/types';
import { agentDisplay, decisionStyle, type PipelineVariant } from './agents';
import { viewAgentEvent } from './agent-event';
import { EscalatedBadge } from './EscalatedBadge';
import { SimulatedDataBadge } from './SimulatedDataBadge';

/** The classes of the card's parts on each page. */
const THEMES: Record<
  PipelineVariant,
  {
    card: string;
    icon: string;
    label: string;
    thinking: string;
    complete: string;
    fieldLabel: string;
    fieldValue: string;
    text: string;
    time: string;
  }
> = {
  demo: {
    card: 'transition-all duration-300 animate-in fade-in slide-in-from-bottom-2',
    icon: 'text-xl',
    label: 'font-semibold',
    thinking: 'text-xs text-zinc-500 ml-auto',
    complete: 'text-xs bg-green-900/50 text-green-400 px-2 py-0.5 rounded-full ml-auto',
    fieldLabel: 'text-zinc-500',
    fieldValue: 'text-zinc-200 font-mono',
    text: 'text-sm text-zinc-300',
    time: 'text-xs text-zinc-600 mt-2',
  },
  dashboard: {
    card: '',
    icon: 'text-lg',
    label: 'font-semibold text-sm',
    thinking: 'text-xs text-muted-foreground ml-auto',
    complete:
      'text-xs bg-emerald-500/10 text-emerald-600 border border-emerald-500/30 px-2 py-0.5 rounded-full ml-auto',
    fieldLabel: 'text-muted-foreground',
    fieldValue: 'font-mono',
    text: 'text-sm text-muted-foreground',
    time: 'text-xs text-muted-foreground mt-2',
  },
};

interface AgentEventCardProps {
  event: AutonomousAgentEvent;
  variant?: PipelineVariant;
}

/**
 * One event of the pipeline stream: an agent's step, the simulated write, the end of the run
 * or a failure.
 *
 * - An event that rests on simulated demo data carries the "Simulated demo data" badge; the
 *   flag's raw key is not listed with the content's fields.
 * - The Strategist's decision, when escalated, is a warning: its own colours and an
 *   "Escalated for human review" badge where a finished step says "Complete". It used the
 *   success green.
 * - A time that cannot be read is "Time unknown", not "Invalid Date" (BUG-505).
 */
export function AgentEventCard({ event, variant = 'dashboard' }: AgentEventCardProps) {
  const agent = agentDisplay(event.agent, variant);
  const { fields, simulated, decision } = viewAgentEvent(event);
  const style = decisionStyle(decision, variant, agent);
  const theme = THEMES[variant];
  const escalated = decision === 'escalate';

  return (
    <div
      data-agent={event.agent}
      data-decision={decision ?? undefined}
      className={['rounded-lg border', style.border, style.bg, 'p-4', theme.card].filter(Boolean).join(' ')}
    >
      <div className="flex flex-wrap items-center gap-2 mb-2">
        <span className={theme.icon}>{agent.icon}</span>
        <span className={`${theme.label} ${style.color}`}>{agent.label}</span>
        {simulated && <SimulatedDataBadge variant={variant} />}
        {agent.thinkingLevel !== 'n/a' && <span className={theme.thinking}>thinking: {agent.thinkingLevel}</span>}
        {escalated ? (
          <EscalatedBadge variant={variant} className="ml-auto" />
        ) : (
          event.is_complete && <span className={theme.complete}>Complete</span>
        )}
      </div>

      {fields ? (
        <div className="grid grid-cols-2 gap-2 mt-2">
          {fields.map(({ key, label, value }) => (
            <div key={key} className="text-sm">
              <span className={theme.fieldLabel}>{label}:</span> <span className={theme.fieldValue}>{value}</span>
            </div>
          ))}
        </div>
      ) : (
        <p className={theme.text}>{event.content}</p>
      )}

      <div className={theme.time}>{formatLocaleTime(event.timestamp, 'Time unknown')}</div>
    </div>
  );
}

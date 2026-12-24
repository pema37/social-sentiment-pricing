// frontend/components/features/pricing/autonomous/__tests__/AgentEventCard.test.tsx

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { AgentEventCard } from '@/components/features/pricing/autonomous';
import type { AutonomousAgentEvent } from '@/types';

const AT = '2026-12-15T09:30:15Z';

function agentEvent(overrides: Partial<AutonomousAgentEvent> = {}): AutonomousAgentEvent {
  return {
    agent: 'scout',
    phase: 'starting',
    content: 'Scout Agent activated',
    timestamp: AT,
    is_complete: false,
    data: null,
    ...overrides,
  };
}

/** The Strategist's "complete" event, as the backend sends it for `action`. */
function decisionEvent(action: string, { simulated = false } = {}): AutonomousAgentEvent {
  const content: Record<string, unknown> = { action, price: '$99.99 → $94.99', confidence: '65%' };
  if (simulated) content.simulated_inputs = true;
  return agentEvent({
    agent: 'strategist',
    phase: 'complete',
    content: JSON.stringify(content),
    is_complete: true,
    data: { simulated_inputs: simulated },
  });
}

/** Render the card of `event`, and return its outer element. */
function renderCard(event: AutonomousAgentEvent, variant?: 'demo' | 'dashboard') {
  const { container } = render(<AgentEventCard event={event} variant={variant} />);
  return container.firstElementChild as HTMLElement;
}

describe('AgentEventCard', () => {
  describe('what a step shows', () => {
    it('names the agent and shows its text', () => {
      const card = renderCard(agentEvent());

      screen.getByText('Scout Agent');
      screen.getByText('Scout Agent activated');
      expect(card.getAttribute('data-agent')).toBe('scout');
    });

    it("shows the agent's thinking level", () => {
      renderCard(agentEvent({ agent: 'analyst' }));

      screen.getByText('thinking: medium');
    });

    it('shows no thinking level for a step that asks no model', () => {
      renderCard(agentEvent({ agent: 'execution', content: 'Simulated write recorded' }));

      screen.getByText('Simulated write');
      expect(screen.queryByText(/^thinking:/)).toBeNull();
    });

    it('lists the fields of a JSON content', () => {
      renderCard(agentEvent({ content: JSON.stringify({ signal_type: 'competitor_price_drop', strength: 0.8 }) }));

      expect(screen.getByText('signal type:').parentElement?.textContent).toBe('signal type: competitor_price_drop');
      expect(screen.getByText('strength:').parentElement?.textContent).toBe('strength: 0.8');
    });

    it('marks a finished step "Complete", and only a finished one', () => {
      const { rerender } = render(<AgentEventCard event={agentEvent({ is_complete: true })} />);
      screen.getByText('Complete');

      rerender(<AgentEventCard event={agentEvent({ is_complete: false })} />);
      expect(screen.queryByText('Complete')).toBeNull();
    });

    it('shows a failure as the error step', () => {
      const card = renderCard(agentEvent({ agent: 'error', phase: 'error', content: 'Pipeline failed.' }), 'demo');

      screen.getByText('Error');
      screen.getByText('Pipeline failed.');
      expect(card.className).toMatch(/red/);
    });

    it('shows an agent it does not know as the pipeline step', () => {
      renderCard(agentEvent({ agent: 'reviewer', content: 'Reviewing' }));

      screen.getByText('Pipeline');
      screen.getByText('Reviewing');
    });
  });

  describe('time', () => {
    it('shows the time of day of the event', () => {
      renderCard(agentEvent());

      screen.getByText(new Date(AT).toLocaleTimeString());
    });

    it.each(['not-a-time', ''])('shows "Time unknown" for a time it cannot read (%j), never "Invalid Date"', (timestamp) => {
      const card = renderCard(agentEvent({ timestamp }));

      screen.getByText('Time unknown');
      expect(card.textContent).not.toContain('Invalid Date');
    });
  });

  describe('simulated demo data', () => {
    it('carries the badge when the event data flags it', () => {
      renderCard(agentEvent({ data: { simulated_inputs: true } }));

      screen.getByText('Simulated demo data');
    });

    it('shows the badge in place of the raw flag of a JSON content', () => {
      const card = renderCard(decisionEvent('hold', { simulated: true }));

      screen.getByText('Simulated demo data');
      expect(card.textContent).not.toMatch(/simulated[_ ]inputs/i);
      expect(card.innerHTML).not.toContain('simulated_inputs');
    });

    it('carries no badge otherwise', () => {
      renderCard(decisionEvent('hold'));

      expect(screen.queryByText('Simulated demo data')).toBeNull();
    });
  });

  describe('the Strategist\'s decision', () => {
    it.each(['demo', 'dashboard'] as const)('shows an escalated one as a warning on the %s page', (variant) => {
      const card = renderCard(decisionEvent('escalate'), variant);

      screen.getByText('Escalated for human review');
      expect(screen.queryByText('Complete')).toBeNull();
      expect(card.getAttribute('data-decision')).toBe('escalate');
      expect(card.className).toMatch(/border-orange-/);
      expect(card.className).toMatch(/bg-orange-/);
      expect(card.className).not.toMatch(/emerald|green/);
      expect(screen.getByText('Strategist Agent').className).toMatch(/text-orange-/);
    });

    it.each(['execute', 'hold'] as const)('keeps the completed look for "%s"', (action) => {
      const card = renderCard(decisionEvent(action), 'demo');

      screen.getByText('Complete');
      expect(screen.queryByText('Escalated for human review')).toBeNull();
      expect(card.getAttribute('data-decision')).toBe(action);
      expect(card.className).toMatch(/emerald/);
      expect(card.className).not.toMatch(/orange/);
    });

    it('still lists what was decided', () => {
      renderCard(decisionEvent('escalate'));

      expect(screen.getByText('action:').parentElement?.textContent).toBe('action: escalate');
      expect(screen.getByText('confidence:').parentElement?.textContent).toBe('confidence: 65%');
    });

    it('marks no decision on a card that states none', () => {
      const card = renderCard(agentEvent({ agent: 'strategist', content: 'Strategist Agent activated' }));

      expect(card.hasAttribute('data-decision')).toBe(false);
    });

    it('can be both escalated and on simulated demo data', () => {
      renderCard(decisionEvent('escalate', { simulated: true }));

      screen.getByText('Escalated for human review');
      screen.getByText('Simulated demo data');
    });
  });

  describe('pages', () => {
    it('is drawn dark on the demo page and light on the dashboard page', () => {
      const demo = renderCard(agentEvent(), 'demo').className;
      const dashboard = renderCard(agentEvent(), 'dashboard').className;

      expect(demo).toContain('bg-blue-950/40');
      expect(dashboard).toContain('bg-blue-500/5');
    });

    it('looks like the dashboard page by default', () => {
      expect(renderCard(agentEvent()).className).toBe(renderCard(agentEvent(), 'dashboard').className);
    });
  });
});

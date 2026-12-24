// frontend/components/features/pricing/autonomous/__tests__/agent-event.test.ts

import { describe, it, expect } from 'vitest';
import { viewAgentEvent } from '@/components/features/pricing/autonomous';
import type { AutonomousAgentEvent } from '@/types';

function agentEvent(overrides: Partial<AutonomousAgentEvent> = {}): AutonomousAgentEvent {
  return {
    agent: 'scout',
    phase: 'complete',
    content: 'Scout Agent activated',
    timestamp: '2026-12-15T09:00:00Z',
    is_complete: true,
    data: null,
    ...overrides,
  };
}

/** The Strategist's "complete" event, as the backend sends it. */
function decisionEvent(content: Record<string, unknown>, overrides: Partial<AutonomousAgentEvent> = {}) {
  return agentEvent({ agent: 'strategist', content: JSON.stringify(content), ...overrides });
}

describe('viewAgentEvent', () => {
  describe('fields', () => {
    it('shows plain text as it is', () => {
      expect(viewAgentEvent(agentEvent()).fields).toBeNull();
    });

    it('lists the fields of a JSON content, in its order, with spaces for underscores', () => {
      const view = viewAgentEvent(
        agentEvent({ content: JSON.stringify({ signal_type: 'competitor_price_drop', strength: 0.8, urgent: true }) })
      );

      expect(view.fields).toEqual([
        { key: 'signal_type', label: 'signal type', value: 'competitor_price_drop' },
        { key: 'strength', label: 'strength', value: '0.8' },
        { key: 'urgent', label: 'urgent', value: 'true' },
      ]);
    });

    it('never lists the simulated-data flag, whatever its value', () => {
      const flagged = [true, false, 'true', null].map((flag) =>
        viewAgentEvent(agentEvent({ content: JSON.stringify({ direction: 'hold', simulated_inputs: flag }) }))
      );

      for (const view of flagged) {
        expect(view.fields).toEqual([{ key: 'direction', label: 'direction', value: 'hold' }]);
      }
    });

    it('keeps the other fields that speak of the simulated write', () => {
      const view = viewAgentEvent(
        agentEvent({ agent: 'execution', content: JSON.stringify({ simulated_tx_hash: '0xa1b2', simulated_at: 'now' }) })
      );

      expect(view.fields?.map((field) => field.label)).toEqual(['simulated tx hash', 'simulated at']);
    });

    it('writes out a nested value, and "null" for none', () => {
      const view = viewAgentEvent(
        agentEvent({ content: JSON.stringify({ competitors: ['a', 'b'], range: { low: 1, high: 2 }, note: null }) })
      );

      expect(view.fields?.map((field) => field.value)).toEqual(['["a","b"]', '{"low":1,"high":2}', 'null']);
    });

    it.each([
      ['a number', '404'],
      ['a quoted text', '"done"'],
      ['a list', '["a","b"]'],
      ['true', 'true'],
      ['null', 'null'],
      ['broken JSON', '{"action": '],
      ['nothing', ''],
    ])('shows a content that is %s as text, not as fields', (_label, content) => {
      // JSON.parse reads all but the last two; none of them is an object of fields. The pages
      // listed the "fields" of a number (none: the text vanished) and of a text (its letters).
      expect(viewAgentEvent(agentEvent({ content })).fields).toBeNull();
    });

    it('lists no field for an empty object', () => {
      expect(viewAgentEvent(agentEvent({ content: '{}' })).fields).toEqual([]);
    });
  });

  describe('simulated', () => {
    it('is true when the event data says so', () => {
      expect(viewAgentEvent(agentEvent({ data: { simulated_inputs: true } })).simulated).toBe(true);
    });

    it('is true when the content says so', () => {
      const event = agentEvent({ content: JSON.stringify({ direction: 'hold', simulated_inputs: true }), data: null });

      expect(viewAgentEvent(event).simulated).toBe(true);
    });

    it.each([
      ['data says false', { simulated_inputs: false }],
      ['data has no flag', { other: true }],
      ['data is null', null],
      ['data is missing', undefined],
      ['the flag is the text "true"', { simulated_inputs: 'true' }],
      ['the flag is 1', { simulated_inputs: 1 }],
    ])('is false when %s', (_label, data) => {
      expect(viewAgentEvent(agentEvent({ data })).simulated).toBe(false);
    });

    it('is false when the content says false', () => {
      const event = agentEvent({ content: JSON.stringify({ simulated_inputs: false }), data: { simulated_inputs: false } });

      expect(viewAgentEvent(event).simulated).toBe(false);
    });
  });

  describe('decision', () => {
    it.each(['execute', 'hold', 'escalate'] as const)('reads the Strategist\'s "%s"', (action) => {
      expect(viewAgentEvent(decisionEvent({ action, price: '$99.99 → $94.99' })).decision).toBe(action);
    });

    it.each([
      ['an action it does not know', { action: 'approve' }],
      ['an action in other letters', { action: 'Escalate' }],
      ['an action that is not text', { action: 1 }],
      ['no action', { price: '$99.99' }],
    ])('reads none from %s', (_label, content) => {
      expect(viewAgentEvent(decisionEvent(content)).decision).toBeNull();
    });

    it('reads none from another agent that uses the word', () => {
      const event = agentEvent({ agent: 'analyst', content: JSON.stringify({ action: 'escalate' }) });

      expect(viewAgentEvent(event).decision).toBeNull();
    });

    it('reads none from the Strategist\'s plain-text steps', () => {
      const event = agentEvent({ agent: 'strategist', phase: 'starting', content: 'escalate', is_complete: false });

      expect(viewAgentEvent(event).decision).toBeNull();
    });

    it('keeps the action among the fields', () => {
      expect(viewAgentEvent(decisionEvent({ action: 'escalate' })).fields).toEqual([
        { key: 'action', label: 'action', value: 'escalate' },
      ]);
    });
  });
});

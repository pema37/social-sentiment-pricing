// frontend/components/features/pricing/autonomous/__tests__/agents.test.ts

import { describe, it, expect } from 'vitest';
import {
  ESCALATED_STYLES,
  RUN_NOTICE,
  SIMULATED_WRITE,
  SIMULATED_WRITE_SHORT,
  agentDisplay,
  decisionStyle,
  type PipelineAgent,
  type PipelineVariant,
} from '@/components/features/pricing/autonomous';

const AGENTS: PipelineAgent[] = ['scout', 'analyst', 'strategist', 'execution', 'pipeline', 'error'];
const VARIANTS: PipelineVariant[] = ['demo', 'dashboard'];

describe('agentDisplay', () => {
  it('names the write a simulated one that changes no store price', () => {
    expect([SIMULATED_WRITE, SIMULATED_WRITE_SHORT]).toEqual([
      'Simulated on-chain write (no store price is changed)',
      'Simulated write',
    ]);

    const write = agentDisplay('execution', 'demo');
    expect([write.label, write.description]).toEqual([SIMULATED_WRITE_SHORT, SIMULATED_WRITE]);
    expect(agentDisplay('strategist', 'demo').description).toBe('Price optimization & simulated write');
  });

  it.each(VARIANTS)('claims no on-chain execution and no smart contract on the %s page', (variant) => {
    const texts = AGENTS.map((agent) => agentDisplay(agent, variant))
      .map(({ label, description }) => `${label} | ${description}`)
      .join('\n');

    expect(texts).not.toMatch(/on-chain execution/i);
    expect(texts).not.toMatch(/smart contract/i);
    expect(texts).not.toMatch(/BNB/i);
  });

  it('keeps the names and thinking levels of the three agents', () => {
    expect(
      (['scout', 'analyst', 'strategist'] as const).map((agent) => {
        const { label, thinkingLevel } = agentDisplay(agent, 'dashboard');
        return [label, thinkingLevel];
      })
    ).toEqual([
      ['Scout Agent', 'minimal'],
      ['Analyst Agent', 'medium'],
      ['Strategist Agent', 'high'],
    ]);
  });

  it('gives a step that asks no model the thinking level "n/a"', () => {
    expect((['execution', 'pipeline', 'error'] as const).map((agent) => agentDisplay(agent, 'demo').thinkingLevel)).toEqual([
      'n/a',
      'n/a',
      'n/a',
    ]);
  });

  it("says the same on both pages, in each page's own colours", () => {
    for (const agent of AGENTS) {
      const [demo, dashboard] = [agentDisplay(agent, 'demo'), agentDisplay(agent, 'dashboard')];

      expect([demo.icon, demo.label, demo.description, demo.thinkingLevel]).toEqual([
        dashboard.icon,
        dashboard.label,
        dashboard.description,
        dashboard.thinkingLevel,
      ]);
      expect([demo.color, demo.bg, demo.border]).not.toEqual([dashboard.color, dashboard.bg, dashboard.border]);
    }
  });

  it('keeps the colours each page had', () => {
    expect(agentDisplay('strategist', 'demo')).toMatchObject({
      color: 'text-emerald-400',
      bg: 'bg-emerald-950/40',
      border: 'border-emerald-800/50',
    });
    expect(agentDisplay('strategist', 'dashboard')).toMatchObject({
      color: 'text-emerald-500',
      bg: 'bg-emerald-500/5',
      border: 'border-emerald-500/30',
    });
    expect(agentDisplay('error', 'dashboard')).toMatchObject({
      color: 'text-destructive',
      bg: 'bg-destructive/5',
      border: 'border-destructive/30',
    });
  });

  it.each(['reviewer', '', 'constructor', 'toString', '__proto__'])(
    'shows an agent it does not know (%j) as the pipeline step',
    (agent) => {
      expect(agentDisplay(agent, 'demo')).toEqual(agentDisplay('pipeline', 'demo'));
    }
  );
});

describe('RUN_NOTICE', () => {
  it('says that a run starts when it is started, and that a human decides when the agents are unsure', () => {
    // Not "24/7 on a schedule", nor "zero human intervention": nothing schedules the pipeline.
    expect(RUN_NOTICE).toBe('A run starts when you start it, and escalates to a human when unsure');
  });
});

describe('decisionStyle', () => {
  it.each(VARIANTS)('gives an escalated decision the warning colours on the %s page', (variant) => {
    const own = agentDisplay('strategist', variant);

    expect(decisionStyle('escalate', variant, own)).toBe(ESCALATED_STYLES[variant]);
  });

  it.each(VARIANTS)("leaves any other decision in the card's own colours on the %s page", (variant) => {
    const own = agentDisplay('strategist', variant);

    expect(decisionStyle('execute', variant, own)).toBe(own);
    expect(decisionStyle('hold', variant, own)).toBe(own);
    expect(decisionStyle(null, variant, own)).toBe(own);
  });

  it.each(VARIANTS)('uses a warning colour no step of the %s page has: not success green', (variant) => {
    const warning = ESCALATED_STYLES[variant];
    const steps = AGENTS.map((agent) => agentDisplay(agent, variant));

    for (const part of ['color', 'bg', 'border'] as const) {
      expect(warning[part]).toMatch(/orange/);
      expect(steps.map((step) => step[part])).not.toContain(warning[part]);
    }
    expect(steps.flatMap(({ color, bg, border }) => [color, bg, border]).join(' ')).not.toMatch(/orange/);
  });
});

// frontend/app/demo/autonomous-pipeline/__tests__/demo-page.test.tsx

/**
 * What the demo pipeline page tells its visitor, and what it lets them start.
 *
 * The pipeline writes no store price: the Strategist's write is a simulated on-chain write, a
 * run on the demo's canned market data is flagged simulated_inputs, and a decision the agents
 * are not sure of is escalated to a human. Until 2026-12-15 the page said otherwise: "On-Chain
 * Execution", "BNB Chain smart contract write", "Zero Human Intervention", "Powered by Gemini
 * 2.0 Flash" (a model Google has shut down). It showed the flag as a raw "simulated inputs:
 * true" row, an escalated decision in the success colours, "Invalid Date" for an unreadable
 * time, and it sent an emptied number field as 0. Until 2026-12-23 it still named the write's
 * row "BNB Chain", and said "No human prompting required" and that "in production, this runs on a
 * schedule": nothing schedules it.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import { removeAllTokens } from '@/lib/auth/token';
import DemoPage from '@/app/demo/autonomous-pipeline/page';

const AT = '2026-12-15T09:00:00Z';

function agentEvent(agent: string, phase: string, content: unknown, extra: Record<string, unknown> = {}) {
  return {
    agent,
    phase,
    content: typeof content === 'string' ? content : JSON.stringify(content),
    timestamp: AT,
    is_complete: phase === 'complete',
    data: null,
    ...extra,
  };
}

const DONE = agentEvent('pipeline', 'complete', 'Autonomous pipeline complete. No price was changed.');
const REASONING = 'Competitor X lowered its price by 15%.';

/** The Strategist's "complete" event, as the backend sends it for `action`. */
function strategistDecision(action: string, { simulated = false } = {}) {
  const content: Record<string, unknown> = {
    action,
    price: '$99.99 → $99.99',
    change: '+0.0%',
    confidence: '65%',
    reasoning: REASONING,
  };
  if (simulated) content.simulated_inputs = true;
  return agentEvent('strategist', 'complete', content, { data: { simulated_inputs: simulated } });
}

function eventStream(events: object[]) {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      events.forEach((event) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`)));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

type FetchCall = [input: string, init: RequestInit];

describe('Demo autonomous pipeline page', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const runButton = () => screen.getByRole('button', { name: /Run Autonomous Pipeline/ }) as HTMLButtonElement;

  /** Render the page, start a run answered by `events`, and wait for its last card. */
  async function runAnswering(events: object[]) {
    fetchMock.mockImplementation(async () => eventStream([...events, DONE]));
    const view = render(<DemoPage />);
    fireEvent.click(runButton());
    await screen.findByText(DONE.content);
    return view;
  }

  /** The event card that shows `text`. */
  const cardWith = (text: string | RegExp) => {
    const card = screen.getByText(text).closest('[data-agent]');
    expect(card).not.toBeNull();
    return card as HTMLElement;
  };

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'https://api.example');
    removeAllTokens();
    // happy-dom has no layout: the page scrolls its event list into view on every change.
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  describe('labels', () => {
    it('calls the write a simulated on-chain write that changes no store price', () => {
      const { container } = render(<DemoPage />);

      screen.getByText('Simulated on-chain write (no store price is changed)');
      screen.getByText('Price optimization & simulated write');
      expect(container.textContent).not.toMatch(/on-chain execution/i);
      expect(container.textContent).not.toMatch(/smart contract write/i);
      expect(container.textContent).not.toMatch(/BNB/i);
      screen.getByText('Simulated write');
    });

    it('titles the write event "Simulated write"', async () => {
      const written = agentEvent('execution', 'complete', {
        write: 'Simulated on-chain write: nothing was sent to a blockchain, and no store price was changed.',
        simulated_tx_hash: '0xa1b2',
        simulated_at: AT,
      });

      const { container } = await runAnswering([written]);

      expect(container.textContent).not.toMatch(/on-chain execution/i);
      within(cardWith(/nothing was sent to a blockchain/)).getByText('Simulated write');
    });

    it('says a human is asked when the agents are unsure, not that none ever is', () => {
      const { container } = render(<DemoPage />);

      screen.getByText(/· Escalates to a human when unsure$/);
      expect(container.textContent).not.toMatch(/zero human intervention/i);
      expect(container.textContent).not.toMatch(/zero intervention/i);
    });

    it('says that a run starts when it is started, not that it runs by itself', () => {
      const { container } = render(<DemoPage />);

      expect(container.textContent).not.toMatch(/24\/7/);
      expect(container.textContent).not.toMatch(/schedule/i);
      expect(container.textContent).not.toMatch(/no human/i);
      screen.getByText('Ready to run');
      screen.getByText(/A run starts when you start it, and escalates to a human when unsure\.$/);
    });

    it('names Gemini without a version', () => {
      const { container } = render(<DemoPage />);

      screen.getByText(/· Powered by Gemini$/);
      expect(container.textContent).not.toMatch(/Gemini\s*\d/);
    });
  });

  describe('event cards', () => {
    it('shows "Time unknown" for a time it cannot read, never "Invalid Date"', async () => {
      const { container } = await runAnswering([
        agentEvent('scout', 'starting', 'Scout Agent activated', { timestamp: 'not-a-time' }),
      ]);

      expect(container.textContent).not.toContain('Invalid Date');
      within(cardWith('Scout Agent activated')).getByText('Time unknown');
    });

    it('shows the time of an event it can read', async () => {
      await runAnswering([agentEvent('scout', 'starting', 'Scout Agent activated', { timestamp: '2026-12-15T09:30:15Z' })]);

      screen.getByText(new Date('2026-12-15T09:30:15Z').toLocaleTimeString());
    });

    it('marks an event that rests on simulated demo data with a badge, not with the raw key', async () => {
      const { container } = await runAnswering([strategistDecision('execute', { simulated: true })]);

      expect(container.textContent).not.toMatch(/simulated[_ ]inputs/i);
      within(cardWith(REASONING)).getByText('Simulated demo data');
    });

    it('shows no badge on an event that does not', async () => {
      await runAnswering([strategistDecision('execute')]);

      expect(screen.queryByText('Simulated demo data')).toBeNull();
    });

    it('shows an escalated decision as a warning, not as a success', async () => {
      await runAnswering([strategistDecision('escalate')]);

      const card = cardWith('Escalated for human review');
      expect(card.getAttribute('data-decision')).toBe('escalate');
      expect(within(card).queryByText('Complete')).toBeNull();
      expect(card.className).toMatch(/orange/);
      expect(card.className).not.toMatch(/emerald|green/);
    });

    it('keeps the completed look for a decision that was carried out', async () => {
      await runAnswering([strategistDecision('execute')]);

      expect(screen.queryByText('Escalated for human review')).toBeNull();
      const card = screen.getByText(REASONING).closest('.rounded-lg') as HTMLElement;
      within(card).getByText('Complete');
      expect(card.className).toMatch(/emerald/);
      expect(card.className).not.toMatch(/orange/);
    });
  });

  describe('inputs', () => {
    const field = (value: string) => screen.getByDisplayValue(value) as HTMLInputElement;
    const type = (input: HTMLInputElement, value: string) => fireEvent.change(input, { target: { value } });

    it('starts a run with the values typed', async () => {
      fetchMock.mockImplementation(async () => eventStream([DONE]));
      render(<DemoPage />);
      type(field('demo-product-001'), 'prod-42');
      type(field('99.99'), '59.5');
      type(field('45'), '0');
      type(field('20'), '12.5');

      fireEvent.click(runButton());
      await screen.findByText(DONE.content);

      const opened = new URL(calls()[0][0]);
      expect(opened.pathname).toBe('/api/v1/autonomous/stream/prod-42');
      expect(Object.fromEntries(opened.searchParams)).toEqual({
        current_price: '59.5',
        product_category: 'electronics',
        cost_basis: '0',
        margin_floor_pct: '12.5',
      });
    });

    it.each([
      ['an emptied price', '99.99', '', 'Enter the current price as a number.'],
      ['a price of zero', '99.99', '0', 'The current price must be greater than 0.'],
      ['a price above a billion', '99.99', '1000000001', 'The current price must be at most 1,000,000,000.'],
      ['an emptied cost', '45', '', 'Enter the cost basis as a number.'],
      ['a negative cost', '45', '-1', 'The cost basis must be 0 or more.'],
      ['an emptied margin floor', '20', '', 'Enter the margin floor as a number.'],
      ['a margin floor above 1000%', '20', '1001', 'The margin floor must be at most 1,000%.'],
      ['an emptied product id', 'demo-product-001', '', 'Enter a product ID.'],
      [
        'a product id of 256 characters',
        'demo-product-001',
        'p'.repeat(256),
        'The product ID must be at most 255 characters.',
      ],
    ])('shows the error of %s and does not start a run', (_label, current, typed, message) => {
      render(<DemoPage />);
      const input = field(current);

      type(input, typed);

      expect(screen.getByRole('alert').textContent).toBe(message);
      expect(input.getAttribute('aria-invalid')).toBe('true');
      expect(runButton().disabled).toBe(true);
      fireEvent.click(runButton());
      expect(fetchMock).not.toHaveBeenCalled();
      screen.getByText('idle');
    });

    it('shows the error of every invalid field, each beside its own input', () => {
      render(<DemoPage />);
      const [price, cost] = [field('99.99'), field('45')];

      type(price, '0');
      type(cost, '-1');

      expect(screen.getAllByRole('alert').map((alert) => alert.textContent)).toEqual([
        'The current price must be greater than 0.',
        'The cost basis must be 0 or more.',
      ]);
      expect(document.getElementById(price.getAttribute('aria-describedby') ?? '')?.textContent).toBe(
        'The current price must be greater than 0.'
      );
      expect(document.getElementById(cost.getAttribute('aria-describedby') ?? '')?.textContent).toBe(
        'The cost basis must be 0 or more.'
      );
    });

    it('lets the run start again once the field is corrected', () => {
      render(<DemoPage />);
      const price = field('99.99');
      type(price, '');
      expect(runButton().disabled).toBe(true);

      type(price, '89.5');

      expect(screen.queryByRole('alert')).toBeNull();
      expect(price.getAttribute('aria-invalid')).toBeNull();
      expect(runButton().disabled).toBe(false);
    });

    it("shows the backend's own text when it still answers 422", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse(422, {
          detail: [
            {
              type: 'less_than_equal',
              loc: ['query', 'current_price'],
              msg: 'Input should be less than or equal to 500',
              input: '99.99',
              ctx: { le: 500 },
            },
          ],
        })
      );
      render(<DemoPage />);

      fireEvent.click(runButton());

      await screen.findByText('Current price: Input should be less than or equal to 500');
      screen.getByText('error');
    });
  });
});

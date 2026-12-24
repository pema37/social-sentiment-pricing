// frontend/app/(dashboard)/pricing/autonomous/__tests__/dashboard-page.test.tsx

/**
 * What the dashboard's pipeline page tells the merchant, and what it sends.
 *
 * Until 2026-12-23 the page said "Zero human intervention — AI agents run 24/7 on a schedule" and
 * "No human prompting required" (nothing schedules the pipeline: a run starts when the merchant
 * starts it), and called the simulated write "On-Chain Execution" and "BNB Chain smart contract
 * write". It showed the simulated-data flag as a raw "simulated inputs: true" row and an escalated
 * decision in the success colours, sent an emptied number field as 0, and showed "Electronics" for
 * a product whose category was empty or not in its list, while it sent the product's own.
 *
 * The products hook is mocked; the pipeline hook, the API client and the stream are the real ones.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import { removeAllTokens } from '@/lib/auth/token';

const LAMP = { id: 'prod-lamp', name: 'Desk Lamp', sku: 'LAMP-1', current_price: 59.5, category: 'home_goods', cost: 45 };
const BOARD = { id: 'prod-board', name: 'Freeride Board', sku: null, current_price: 340, category: 'Snowboards', cost: 45 };
// A merchant's own word for a category that is on the list, in the capitals the list shows.
const RADIO = { id: 'prod-radio', name: 'Pocket Radio', sku: null, current_price: 25, category: 'Electronics', cost: 45 };
const EMPTY = { id: 'prod-empty', name: 'Unsorted Mug', sku: null, current_price: 12, category: '', cost: 45 };
const NONE = { id: 'prod-none', name: 'Gift Card', sku: null, current_price: 50, category: null, cost: 45 };
// As a store sync makes it.
const NO_COST = { id: 'prod-synced', name: 'Synced Mug', sku: 'MUG-1', current_price: 12, category: null, cost: null };
const CHEAP = { id: 'prod-cheap', name: 'Pencil', sku: null, current_price: 3, category: '', cost: 0.75 };
const LONG = { id: 'prod-long', name: 'Tent', sku: null, current_price: 199, category: 'x'.repeat(101), cost: 45 };
const FREE = { id: 'prod-free', name: 'Sticker', sku: null, current_price: 0, category: 'fashion', cost: 45 };

vi.mock('@/lib/hooks/use-products', () => ({
  useProducts: () => ({ data: { items: [LAMP, BOARD, RADIO, EMPTY, NONE, LONG, FREE, NO_COST, CHEAP] }, isLoading: false }),
}));

import AutonomousPipelinePage from '@/app/(dashboard)/pricing/autonomous/page';

const AT = '2026-12-23T09:00:00Z';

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
    price: '$59.5 → $59.5',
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

function jsonResponse(status: number, body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } });
}

type FetchCall = [input: string, init: RequestInit];

describe('Dashboard autonomous pipeline page', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const runButton = () => screen.getByRole('button', { name: /Run Autonomous Pipeline/ }) as HTMLButtonElement;

  /** The select that offers `option`. */
  const selectWith = (option: string | RegExp) => {
    const select = screen.getByText(option, { selector: 'option' }).closest('select');
    expect(select).not.toBeNull();
    return select as HTMLSelectElement;
  };
  const choose = (product: { id: string }) =>
    fireEvent.change(selectWith(/Desk Lamp/), { target: { value: product.id } });
  const categorySelect = () => selectWith('Fashion');
  /** What the category select shows. (Not from `selectedOptions`, which happy-dom keeps as first read.) */
  const categoryShown = () => {
    const select = categorySelect();
    return select.options[select.selectedIndex]?.textContent;
  };

  /** Start a run and return the query it was sent with. */
  async function startedWith() {
    fireEvent.click(runButton());
    await screen.findByText(DONE.content);
    return Object.fromEntries(new URL(calls()[calls().length - 1][0]).searchParams);
  }

  /** Render the page, start a run answered by `events`, and wait for its last card. */
  async function runAnswering(events: object[]) {
    fetchMock.mockImplementation(async () => eventStream([...events, DONE]));
    const view = render(<AutonomousPipelinePage />);
    choose(LAMP);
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
    fetchMock = vi.fn().mockImplementation(async () => eventStream([DONE]));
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
      const { container } = render(<AutonomousPipelinePage />);

      expect(container.textContent).not.toMatch(/on-chain execution/i);
      expect(container.textContent).not.toMatch(/BNB/i);
      screen.getByText('Price optimization & simulated write');
      screen.getByText('Simulated write');
      screen.getByText('Simulated on-chain write (no store price is changed)');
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

    it('says that a run starts when the merchant starts it, not that it runs by itself', () => {
      const { container } = render(<AutonomousPipelinePage />);

      expect(container.textContent).not.toMatch(/24\/7/);
      expect(container.textContent).not.toMatch(/schedule/i);
      expect(container.textContent).not.toMatch(/zero (human )?intervention/i);
      expect(container.textContent).not.toMatch(/no human/i);
      // Under the title, and not once more where the events will be.
      expect(
        screen.getAllByText(/A run starts when you start it, and escalates to a human when unsure/)
      ).toHaveLength(1);
      screen.getByText('Ready to run');
    });
  });

  describe('event cards', () => {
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

    it('waits for a product, without an error for a choice nobody has made yet', () => {
      render(<AutonomousPipelinePage />);

      expect(runButton().disabled).toBe(true);
      expect(screen.queryByRole('alert')).toBeNull();

      choose(LAMP);

      expect(runButton().disabled).toBe(false);
    });

    it('starts a run with the values typed', async () => {
      render(<AutonomousPipelinePage />);
      choose(LAMP);
      type(field('59.5'), '61.25');
      type(field('45'), '0');
      type(field('20'), '12.5');

      expect(await startedWith()).toEqual({
        current_price: '61.25',
        product_category: 'home_goods',
        cost_basis: '0',
        margin_floor_pct: '12.5',
      });
      expect(new URL(calls()[0][0]).pathname).toBe('/api/v1/autonomous/stream/prod-lamp');
    });

    it.each([
      ['an emptied price', '59.5', '', 'Enter the current price as a number.'],
      ['a price of zero', '59.5', '0', 'The current price must be greater than 0.'],
      ['a price above a billion', '59.5', '1000000001', 'The current price must be at most 1,000,000,000.'],
      ['an emptied cost', '45', '', 'Enter the cost basis as a number.'],
      ['a negative cost', '45', '-1', 'The cost basis must be 0 or more.'],
      ['an emptied margin floor', '20', '', 'Enter the margin floor as a number.'],
      ['a margin floor above 1000%', '20', '1001', 'The margin floor must be at most 1,000%.'],
    ])('shows the error of %s and does not start a run', (_label, current, typed, message) => {
      render(<AutonomousPipelinePage />);
      choose(LAMP);
      const input = field(current);

      type(input, typed);

      expect(screen.getByRole('alert').textContent).toBe(message);
      expect(input.value).toBe(typed);
      expect(input.getAttribute('aria-invalid')).toBe('true');
      expect(runButton().disabled).toBe(true);
      fireEvent.click(runButton());
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('lets the run start again once the field is corrected', () => {
      render(<AutonomousPipelinePage />);
      choose(LAMP);
      const price = field('59.5');
      type(price, '');
      expect(runButton().disabled).toBe(true);

      type(price, '89.5');

      expect(screen.queryByRole('alert')).toBeNull();
      expect(runButton().disabled).toBe(false);
    });

    it('says so when the product chosen has no price a run can use', () => {
      render(<AutonomousPipelinePage />);

      choose(FREE);

      expect(screen.getByRole('alert').textContent).toBe('The current price must be greater than 0.');
      expect(runButton().disabled).toBe(true);
    });

    it("runs with the chosen product's own cost, and asks for one it has not (BUG-991)", async () => {
      render(<AutonomousPipelinePage />);

      choose(NO_COST);

      expect(screen.getByRole('alert').textContent).toBe('Enter the cost basis as a number.');
      expect(runButton().disabled).toBe(true);

      choose(CHEAP);

      expect(screen.queryByRole('alert')).toBeNull();
      expect((await startedWith()).cost_basis).toBe('0.75');
    });

    it("shows the backend's own text, and which input it is about, when it still answers 422", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse(422, {
          detail: [
            {
              type: 'less_than_equal',
              loc: ['query', 'current_price'],
              msg: 'Input should be less than or equal to 50',
              input: '59.5',
              ctx: { le: 50 },
            },
          ],
        })
      );
      render(<AutonomousPipelinePage />);
      choose(LAMP);

      fireEvent.click(runButton());

      await screen.findByText('Current price: Input should be less than or equal to 50');
      screen.getByText('error');
    });
  });

  describe('category', () => {
    it('shows the name of a listed category and sends its value', async () => {
      render(<AutonomousPipelinePage />);

      choose(LAMP);

      expect(categoryShown()).toBe('Home Goods');
      expect((await startedWith()).product_category).toBe('home_goods');
    });

    it('shows and sends a product category that is not on the list', async () => {
      render(<AutonomousPipelinePage />);

      choose(BOARD);

      expect(categoryShown()).toBe('Snowboards (from the product)');
      expect((await startedWith()).product_category).toBe('Snowboards');
    });

    it("tells the product's own word for a category from the list's", async () => {
      render(<AutonomousPipelinePage />);

      choose(RADIO);

      expect(categoryShown()).toBe('Electronics (from the product)');
      expect((await startedWith()).product_category).toBe('Electronics');
    });

    it.each([
      ['an empty category', EMPTY],
      ['no category', NONE],
    ])('shows "No category" for a product with %s, and sends none', async (_label, product) => {
      render(<AutonomousPipelinePage />);
      choose(BOARD); // the category of the product before must not stay

      choose(product);

      expect(categoryShown()).toBe('No category');
      expect((await startedWith()).product_category).toBe('');
    });

    it("sends the category the merchant picks, and keeps the product's own one to go back to", async () => {
      render(<AutonomousPipelinePage />);
      choose(BOARD);

      fireEvent.change(categorySelect(), { target: { value: 'fashion' } });
      expect(categoryShown()).toBe('Fashion');
      expect((await startedWith()).product_category).toBe('fashion');

      fireEvent.change(categorySelect(), { target: { value: 'Snowboards' } });
      expect(categoryShown()).toBe('Snowboards (from the product)');
      fireEvent.change(categorySelect(), { target: { value: '' } });
      expect(categoryShown()).toBe('No category');
    });

    it('still shows what it would send when the product is taken away again', () => {
      render(<AutonomousPipelinePage />);
      choose(BOARD);

      choose({ id: '' });

      expect(runButton().disabled).toBe(true);
      expect(categoryShown()).toBe('Snowboards');
    });

    it('refuses a category longer than the backend takes, with its own message', () => {
      render(<AutonomousPipelinePage />);

      choose(LONG);

      expect(screen.getByRole('alert').textContent).toBe('The category must be at most 100 characters.');
      expect(categorySelect().getAttribute('aria-invalid')).toBe('true');
      expect(runButton().disabled).toBe(true);
      fireEvent.click(runButton());
      expect(fetchMock).not.toHaveBeenCalled();

      fireEvent.change(categorySelect(), { target: { value: '' } });

      expect(screen.queryByRole('alert')).toBeNull();
      expect(runButton().disabled).toBe(false);
    });
  });

  it("shows the server's text when too many runs were started, and lets the merchant try again", async () => {
    // What core/rate_limit.py answers beyond 5 runs a minute or 40 an hour, as main.py's handler sends it.
    const refusal = 'Too many requests. Please try again later.';
    fetchMock.mockResolvedValueOnce(
      jsonResponse(
        429,
        { detail: refusal, error: refusal, status_code: 429, correlation_id: 'c-1' },
        { 'Retry-After': '37' }
      )
    );
    render(<AutonomousPipelinePage />);
    choose(LAMP);

    fireEvent.click(runButton());

    await screen.findByText(refusal);
    screen.getByText('error');
    expect(runButton().disabled).toBe(false);
    expect((await startedWith()).current_price).toBe('59.5');
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(refusal)).toBeNull();
    screen.getByText('complete');
  });
});

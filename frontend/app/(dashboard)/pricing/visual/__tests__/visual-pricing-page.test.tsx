// frontend/app/(dashboard)/pricing/visual/__tests__/visual-pricing-page.test.tsx

/**
 * R9-H: the dashboard Visual Pricing page.
 *
 * It opened the analysis stream with its own fetch() (the session cookie only: no bearer, so
 * not inside the Shopify admin, where the app is framed and no cookie is sent), showed a
 * refused request as "Analysis failed: <status text>" and showed nothing when the stream ended
 * early. It now runs on visualPricingApi.streamAnalysis through useVisualPricing, shows each
 * failure (role="alert") and checks the route's bounds before sending.
 *
 * Only fetch, next/image and the products hook are stubbed: the page, its components, its
 * hook, lib/api/visual-pricing.ts and the API client run as they do in the browser. The fields
 * are found by placeholder, so the same tests also ran against the page before the change.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';

vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span role="img" aria-label={alt} />;
  },
}));

const productsState = vi.hoisted(() => ({
  data: { items: [{ id: 'p1', name: 'Trail Shoe', sku: 'TS-1', current_price: 120, base_price: 110 }] } as
    | { items: object[] }
    | undefined,
  isLoading: false,
}));

vi.mock('@/lib/hooks/use-products', () => ({ useProducts: () => productsState }));

import VisualPricingPage from '@/app/(dashboard)/pricing/visual/page';

const API = 'https://api.example';
const STREAM = '/api/v1/visual-pricing/analyze';

// Frames as the route sends them (agent_message_to_dict, then {"done": true}).
const SCOUTING = { agent: 'scout', thought_type: 'observation', content: 'Reading the screenshot', is_final: false, metadata: null };
const RECOMMENDED = {
  agent: 'strategist',
  thought_type: 'recommendation',
  content: 'Strategist Agent complete',
  is_final: true,
  metadata: {
    recommendation: {
      recommended_price: 109.5,
      confidence: 0.8,
      strategy: 'decrease',
      risk_level: 'low',
      price_change_percent: -8.75,
      key_factors: ['Competitor promo'],
      reasoning: 'The competitor is cheaper.',
    },
  },
};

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

const SHOT = new File([new Uint8Array([137, 80, 78, 71])], 'shot.png', { type: 'image/png' });

function fileInput(container: HTMLElement): HTMLInputElement {
  const input = container.querySelector('input[type="file"]');
  if (!(input instanceof HTMLInputElement)) throw new Error('no file input');
  return input;
}

function fill(container: HTMLElement, { name = 'Trail Shoe', price = '120' } = {}) {
  fireEvent.change(fileInput(container), { target: { files: [SHOT] } });
  fireEvent.change(screen.getByPlaceholderText('e.g., Premium Wireless Headphones'), { target: { value: name } });
  fireEvent.change(screen.getByPlaceholderText('99.99'), { target: { value: price } });
}

function analyzeButton(): HTMLButtonElement {
  return screen.getByRole('button', { name: 'Analyze & Get Pricing' }) as HTMLButtonElement;
}

describe('VisualPricingPage', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    // jsdom has no object URLs (the screenshot's preview).
    Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:preview'), revokeObjectURL: vi.fn() });
    removeAllTokens();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    removeAllTokens();
  });

  it('streams the analysis through the API client and shows the messages and the recommendation', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING, RECOMMENDED, { done: true }]));
    const { container } = render(<VisualPricingPage />);

    fill(container);
    fireEvent.click(analyzeButton());

    await screen.findByText('Pricing Recommendation');
    expect(screen.getByText('Reading the screenshot')).toBeTruthy();
    expect(screen.getByText('The competitor is cheaper.')).toBeTruthy();
    expect(screen.getByText('Competitor promo')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    expect(url).toBe(`${API}${STREAM}`);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    const form = init.body as FormData;
    expect(form.get('screenshot')).toBeInstanceOf(File);
    expect(form.get('product_name')).toBe('Trail Shoe');
    expect(form.get('product_price')).toBe('120');
    expect(form.get('product_currency')).toBe('USD');
    expect(form.get('product_features')).toBe('');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Reset' })).toBeTruthy());
  });

  it("prints the recommended price in the merchant's currency, not always in dollars (BUG-623)", async () => {
    const recommendation = { ...RECOMMENDED.metadata.recommendation, currency: 'EUR' };
    fetchMock.mockResolvedValueOnce(eventStream([{ ...RECOMMENDED, metadata: { recommendation } }, { done: true }]));
    const { container } = render(<VisualPricingPage />);

    fill(container);
    fireEvent.click(analyzeButton());

    expect(await screen.findByText('€109.50')).toBeTruthy();
    expect(screen.queryByText('$109.50')).toBeNull();
  });

  it('shows why there is no recommendation, and marks no agent complete (BUG-623)', async () => {
    const reason = 'No price could be read from the screenshot.';
    const frame = { agent: 'scout', thought_type: 'decision', metadata: null };
    fetchMock.mockResolvedValueOnce(
      eventStream([
        SCOUTING,
        { ...frame, content: reason, is_final: false },
        { ...frame, content: '', is_final: true, metadata: { failure: reason } },
        { done: true },
      ])
    );
    const { container } = render(<VisualPricingPage />);

    fill(container);
    fireEvent.click(analyzeButton());

    expect(await screen.findByText(reason)).toBeTruthy();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Reset' })).toBeTruthy());
    expect(screen.queryByText(/Complete/)).toBeNull();
    expect(screen.queryByText('Pricing Recommendation')).toBeNull();
  });

  it('sends the bearer token the client holds (the Shopify admin session has no cookie)', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING, { done: true }]));
    const { container } = render(<VisualPricingPage />);

    fill(container);
    fireEvent.click(analyzeButton());

    await screen.findByText('Reading the screenshot');
    expect(calls()[0][1].headers).toMatchObject({ Authorization: 'Bearer shopify-session-token' });
  });

  it('shows the AI budget refusal (429) with its text', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));
    const { container } = render(<VisualPricingPage />);

    fill(container);
    fireEvent.click(analyzeButton());

    expect((await screen.findByRole('alert')).textContent).toContain('Too many requests. Please try again later.');
  });

  it('shows the error the server reports inside the stream', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING, { error: 'Analysis failed. Please try again.' }]));
    const { container } = render(<VisualPricingPage />);

    fill(container);
    fireEvent.click(analyzeButton());

    expect((await screen.findByRole('alert')).textContent).toContain('Analysis failed. Please try again.');
    expect(screen.getByText('Reading the screenshot')).toBeTruthy();
  });

  it('shows an interrupted stream as an error', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTING]));
    const { container } = render(<VisualPricingPage />);

    fill(container);
    fireEvent.click(analyzeButton());

    expect((await screen.findByRole('alert')).textContent).toContain('The analysis stopped before it finished.');
  });

  it('refuses a product name over the route bound in the form, and sends nothing', () => {
    const { container } = render(<VisualPricingPage />);

    fill(container, { name: 'x'.repeat(256) });

    expect(screen.getByRole('alert').textContent).toContain('The product name is too long (at most 255 characters).');
    expect(analyzeButton().disabled).toBe(true);
    fireEvent.click(analyzeButton());
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('refuses a price the route does not take in the form', () => {
    const { container } = render(<VisualPricingPage />);

    fill(container, { price: '0' });

    expect(screen.getByRole('alert').textContent).toContain(
      'The current price must be a number from 0.01 to 99,999,999.99.'
    );
    expect(analyzeButton().disabled).toBe(true);
  });

  it('refuses a screenshot over 10MB, with an alert', () => {
    const { container } = render(<VisualPricingPage />);
    const big = new File(['x'], 'big.png', { type: 'image/png' });
    Object.defineProperty(big, 'size', { value: 10 * 1024 * 1024 + 1 });

    fireEvent.change(fileInput(container), { target: { files: [big] } });

    expect(screen.getByRole('alert').textContent).toContain('Maximum is 10MB.');
  });

  it('offers no GIF, and refuses one that is dropped on it (BUG-720)', () => {
    const { container } = render(<VisualPricingPage />);
    expect(fileInput(container).accept).toBe('image/png,image/jpeg,image/webp');

    const gif = new File(['GIF89a'], 'shot.gif', { type: 'image/gif' });
    fireEvent.drop(screen.getByText('Upload competitor screenshot'), { dataTransfer: { files: [gif] } });

    expect(screen.getByRole('alert').textContent).toBe('Invalid file type. Please upload PNG, JPEG, or WebP.');
    expect(screen.queryByText('shot.gif')).toBeNull();
  });

  it('pre-fills the name and the price from the catalog', () => {
    render(<VisualPricingPage />);

    fireEvent.change(screen.getByRole('combobox', { name: /Pre-fill from your catalog/ }), { target: { value: 'p1' } });

    expect((screen.getByPlaceholderText('e.g., Premium Wireless Headphones') as HTMLInputElement).value).toBe('Trail Shoe');
    expect((screen.getByPlaceholderText('99.99') as HTMLInputElement).value).toBe('120');
  });
});

// frontend/app/demo/visual-pricing/__tests__/demo-page.test.tsx

/**
 * BUG-714: the demo visual pricing page asked with a fetch() of its own, without credentials. The
 * route requires sign-in, so every run was refused, with "Analysis failed: " as the only text. It
 * runs on the dashboard's hook (useVisualPricing) now.
 *
 * Only fetch is stubbed: the page, its components, the hook, lib/api/visual-pricing.ts and the API
 * client run as they do in the browser.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, render, screen, fireEvent } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import VisualPricingDemo from '@/app/demo/visual-pricing/page';

const API = 'https://api.example';

const SCOUTED = { agent: 'scout', thought_type: 'observation', content: 'Read the screenshot', is_final: true };
const recommended = (risk_level: string) => ({
  agent: 'strategist',
  thought_type: 'recommendation',
  content: 'Recommendation ready',
  is_final: true,
  metadata: {
    recommendation: {
      recommended_price: 104.5,
      currency: 'EUR',
      confidence: 0.8,
      reasoning: 'Most stores sell it at 105.',
      price_change_percent: 4.5,
      strategy: 'maintain',
      risk_level,
      key_factors: [],
    },
  },
});
const DONE = { done: true };

function eventStream(events: object[]) {
  return new Response(events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''), {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  });
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

type FetchCall = [input: string, init: RequestInit];

describe('Demo visual pricing page', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const runButton = () => screen.getByRole('button', { name: 'Analyze & Get Pricing' }) as HTMLButtonElement;

  function fillIn(price = '100') {
    const { container } = render(<VisualPricingDemo />);
    const screenshot = new File(['image'], 'shop.png', { type: 'image/png' });
    fireEvent.change(container.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [screenshot] },
    });
    fireEvent.change(screen.getByPlaceholderText('e.g., Premium Wireless Headphones'), { target: { value: 'Mug' } });
    fireEvent.change(screen.getByPlaceholderText('99.99'), { target: { value: price } });
    fireEvent.change(screen.getByDisplayValue('USD ($)'), { target: { value: 'EUR' } });
  }

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    // jsdom has neither; the page calls them for the preview and as messages arrive.
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: () => 'blob:preview', revokeObjectURL: () => undefined }));
    Element.prototype.scrollIntoView = vi.fn();
    removeAllTokens();
  });

  afterEach(() => {
    cleanup(); // first: a run that is still going must not meet the page without the stand-ins
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    Reflect.deleteProperty(Element.prototype, 'scrollIntoView');
    removeAllTokens();
  });

  it('asks through the shared client: the session cookies and the bearer token', async () => {
    setToken('session-token');
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTED, DONE]));
    fillIn();

    fireEvent.click(runButton());
    await screen.findByText('Read the screenshot');

    const [url, init] = calls()[0];
    expect(url).toBe(`${API}/api/v1/visual-pricing/analyze`);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(init.headers).toMatchObject({ Authorization: 'Bearer session-token' });
    const form = init.body as FormData;
    expect(form.get('screenshot')).toBeInstanceOf(File);
    expect([form.get('product_name'), form.get('product_price'), form.get('product_currency')]).toEqual([
      'Mug',
      '100',
      'EUR',
    ]);
  });

  it.each([
    ['low', 'text-emerald-400'],
    ['medium', 'text-yellow-400'],
    ['high', 'text-red-400'],
    ['unknown', 'text-gray-400'],
  ])('shows the recommendation in its currency, with a %s risk in %s', async (risk, colour) => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTED, recommended(risk), DONE]));
    fillIn();

    fireEvent.click(runButton());

    expect(await screen.findByText('€104.50')).toBeTruthy();
    expect(screen.getByText(`${risk.toUpperCase()} RISK`).className).toContain(colour);
    expect(screen.getAllByText('✓ Complete')).toHaveLength(2);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says why a run was refused', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));
    fillIn();

    fireEvent.click(runButton());

    expect((await screen.findByRole('alert')).textContent).toContain('Too many requests. Please try again later.');
  });

  it('shows an interrupted analysis as an error', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCOUTED]));
    fillIn();

    fireEvent.click(runButton());

    expect((await screen.findByRole('alert')).textContent).toContain('The analysis stopped before it finished.');
    expect(screen.getByText('Read the screenshot')).toBeTruthy();
  });

  it('offers no GIF, and refuses one that is dropped on it (BUG-720)', () => {
    const { container } = render(<VisualPricingDemo />);
    expect(container.querySelector<HTMLInputElement>('input[type="file"]')?.accept).toBe(
      'image/png,image/jpeg,image/webp'
    );

    const gif = new File(['GIF89a'], 'shop.gif', { type: 'image/gif' });
    fireEvent.drop(screen.getByText('Upload competitor screenshot'), { dataTransfer: { files: [gif] } });

    expect(screen.getByText('Invalid file type. Please upload PNG, JPEG, or WebP.')).toBeTruthy();
    expect(screen.queryByText('shop.gif')).toBeNull();
  });

  it('refuses in the form a price the route refuses', () => {
    fillIn('0');

    expect(screen.getByRole('alert').textContent).toContain('The current price must be a number from 0.01');
    expect(runButton().disabled).toBe(true);
    fireEvent.click(runButton());
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

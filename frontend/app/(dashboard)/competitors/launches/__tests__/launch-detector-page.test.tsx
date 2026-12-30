// frontend/app/(dashboard)/competitors/launches/__tests__/launch-detector-page.test.tsx

/**
 * R9-E: the dashboard Launch Detector page.
 *
 * - BUG-545: an analysis reads real posts, and the page says which. The made-up ones are for
 *   "Simulate Launch" only, off until it is ticked: such a run is labelled as sample data.
 * - It opened the stream with its own fetch() (cookies only: no bearer, so not inside the
 *   Shopify admin) and sent every failure to the console. It now runs on
 *   launchApi.streamAnalysis through useLaunchDetector, and shows each failure (role="alert").
 *
 * Only fetch and the two list hooks are stubbed: the page, its components, its hook,
 * lib/api/launch.ts and the API client run as they do in the browser.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import { LAUNCH_IMAGE_MAX_BYTES } from '@/lib/api/launch';

vi.mock('next/image', () => ({
  default: function MockImage({ alt }: { alt: string }) {
    return <span role="img" aria-label={alt} />;
  },
}));

const competitorsState = vi.hoisted(() => ({
  data: {
    items: [
      { id: 'c1', name: 'Acme', website: 'acme.example', is_active: true },
      { id: 'c2', name: 'Gone Ltd', website: null, is_active: false },
    ],
  } as { items: object[] } | undefined,
  isLoading: false,
}));
const productsState = vi.hoisted(() => ({
  data: { items: [{ id: 'p1', name: 'Mug', sku: 'MUG-1' }] } as { items: object[] } | undefined,
  isLoading: false,
}));

vi.mock('@/lib/hooks/use-competitors', () => ({ useCompetitors: () => competitorsState }));
vi.mock('@/lib/hooks/use-products', () => ({ useProducts: () => productsState }));

import LaunchDetectorPage from '@/app/(dashboard)/competitors/launches/page';

const API = 'https://api.example';
const STREAM = '/api/v1/launch/analyze/stream';

// Frames as the route sends them (LaunchMessage fields, then {"done": true}).
const SCANNING = { agent: 'scanner', thought_type: 'observation', content: 'Scanning 3 signals', is_final: false, metadata: {} };
const ASSESSED = {
  agent: 'assessor',
  thought_type: 'recommendation',
  content: 'Launch confirmed',
  is_final: true,
  metadata: { assessment: { threat_level: 'high' } },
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

function choose() {
  fireEvent.change(screen.getByLabelText('Competitor'), { target: { value: 'Acme' } });
  fireEvent.change(screen.getByLabelText('Your Product'), { target: { value: 'p1' } });
}

function detect() {
  fireEvent.click(screen.getByRole('button', { name: 'Detect Launch' }));
}

describe('LaunchDetectorPage', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    removeAllTokens();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    removeAllTokens();
  });

  it('says what is analysed, before any run', () => {
    render(<LaunchDetectorPage />);

    const note = screen.getByRole('complementary', { name: 'What is analysed' });
    expect(note.textContent).toMatch(/Reddit posts of the last 30 days that name the competitor/);
    expect(screen.queryByText('Sample data')).toBeNull();
    expect((screen.getByRole('checkbox', { name: /Simulate Launch/ }) as HTMLInputElement).checked).toBe(false);
  });

  it('offers the competitors the merchant has not switched off', () => {
    render(<LaunchDetectorPage />);

    const options = [...screen.getByLabelText<HTMLSelectElement>('Competitor').options];
    expect(options.map((option) => option.text)).toEqual(['— Select a competitor —', 'Acme · acme.example']);
  });

  it('labels a simulated run as sample data, and only that run', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, ASSESSED, { done: true }]));
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, ASSESSED, { done: true }]));
    render(<LaunchDetectorPage />);
    const simulate = screen.getByRole('checkbox', { name: 'Simulate Launch (made-up example posts)' });

    choose();
    fireEvent.click(simulate);
    detect();

    await screen.findByText('Launch confirmed');
    expect((calls()[0][1].body as FormData).get('simulate_launch')).toBe('true');
    const note = screen.getByRole('complementary', { name: 'Sample data' });
    expect(note.textContent).toMatch(/made-up examples/);
    expect(screen.getByText(/Threat Level \(sample data\)/)).toBeTruthy();
    expect(screen.getByRole('heading', { name: /Analysis Stream/ }).textContent).toContain('Sample data');

    // The label is the run's, not the checkbox's.
    await waitFor(() => expect((simulate as HTMLInputElement).disabled).toBe(false));
    fireEvent.click(simulate);
    expect(screen.getByRole('complementary', { name: 'Sample data' })).toBeTruthy();
    detect();
    await waitFor(() => expect(screen.queryByText('Sample data')).toBeNull());
    await screen.findByText('Launch confirmed');
    expect(screen.queryByText(/sample data/i)).toBeNull();
  });

  it('says that the launch behind a threat level is not confirmed', async () => {
    const unconfirmed = { ...ASSESSED, metadata: { ...ASSESSED.metadata, launch_confirmed: false } };
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, unconfirmed, { done: true }]));
    render(<LaunchDetectorPage />);

    choose();
    detect();

    expect(await screen.findByText(/Threat Level \(launch not confirmed\)/)).toBeTruthy();
  });

  it('streams the analysis through the API client and shows the messages and the threat level', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, ASSESSED, { done: true }]));
    render(<LaunchDetectorPage />);

    choose();
    detect();

    await screen.findByText('Launch confirmed');
    expect(screen.getByText('Scanning 3 signals')).toBeTruthy();
    expect(screen.getByText('high')).toBeTruthy();
    expect(screen.getByText('Threat Level:')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    expect(url).toBe(`${API}${STREAM}`);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    const form = init.body as FormData;
    expect(form.get('competitor')).toBe('Acme');
    expect(form.get('your_product')).toBe('Mug');
    expect(form.get('simulate_launch')).toBe('false');
    expect(form.get('image')).toBeNull();
    await waitFor(() => expect((screen.getByRole('button', { name: 'Detect Launch' }) as HTMLButtonElement).disabled).toBe(false));
  });

  it('sends the bearer token the client holds (the Shopify admin session has no cookie)', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, { done: true }]));
    render(<LaunchDetectorPage />);

    choose();
    detect();

    await screen.findByText('Scanning 3 signals');
    expect(calls()[0][1].headers).toMatchObject({ Authorization: 'Bearer shopify-session-token' });
  });

  it('shows the AI budget refusal (429) with its text', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));
    render(<LaunchDetectorPage />);

    choose();
    detect();

    expect((await screen.findByRole('alert')).textContent).toContain('Too many requests. Please try again later.');
  });

  it('shows an error the server reports inside the stream', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, { error: 'Launch analysis failed.' }]));
    render(<LaunchDetectorPage />);

    choose();
    detect();

    expect((await screen.findByRole('alert')).textContent).toContain('Launch analysis failed.');
    expect(screen.getByText('Scanning 3 signals')).toBeTruthy();
  });

  it('shows an interrupted stream as an error', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING]));
    render(<LaunchDetectorPage />);

    choose();
    detect();

    expect((await screen.findByRole('alert')).textContent).toContain('The analysis stopped before it finished.');
  });

  it('refuses a screenshot over the limit in the form, and sends nothing', () => {
    render(<LaunchDetectorPage />);
    choose();
    const big = new File(['x'], 'shot.png', { type: 'image/png' });
    Object.defineProperty(big, 'size', { value: LAUNCH_IMAGE_MAX_BYTES + 1 });

    fireEvent.change(screen.getByLabelText(/Product Screenshot/), { target: { files: [big] } });

    expect(screen.getByRole('alert').textContent).toContain('Image too large. Maximum size is 10MB.');
    expect((screen.getByRole('button', { name: 'Detect Launch' }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: 'Remove screenshot' }));
    expect(screen.queryByRole('alert')).toBeNull();
    expect((screen.getByRole('button', { name: 'Detect Launch' }) as HTMLButtonElement).disabled).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ['a file that is not an image', 'doc.pdf', 'application/pdf'],
    ['a GIF (BUG-720)', 'shot.gif', 'image/gif'],
  ])('refuses %s', (_what, name, type) => {
    render(<LaunchDetectorPage />);
    choose();
    expect(screen.getByLabelText<HTMLInputElement>(/Product Screenshot/).accept).toBe('image/png,image/jpeg,image/webp');

    fireEvent.change(screen.getByLabelText(/Product Screenshot/), {
      target: { files: [new File(['content'], name, { type })] },
    });

    expect(screen.getByRole('alert').textContent).toContain('File must be an image (PNG, JPEG, or WebP)');
    expect((screen.getByRole('button', { name: 'Detect Launch' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('sends a valid screenshot in the form', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([{ done: true }]));
    render(<LaunchDetectorPage />);
    choose();
    const shot = new File(['png'], 'shot.png', { type: 'image/png' });

    fireEvent.change(screen.getByLabelText(/Product Screenshot/), { target: { files: [shot] } });
    detect();

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect((calls()[0][1].body as FormData).get('image')).toBeInstanceOf(File);
  });

  it('closes the stream when the page is left', async () => {
    let signal: AbortSignal | undefined;
    fetchMock.mockImplementationOnce((_url: string, init: RequestInit) => {
      signal = init.signal ?? undefined;
      return new Promise<Response>(() => {});
    });
    const { unmount } = render(<LaunchDetectorPage />);
    choose();
    detect();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    unmount();

    expect(signal?.aborted).toBe(true);
  });
});

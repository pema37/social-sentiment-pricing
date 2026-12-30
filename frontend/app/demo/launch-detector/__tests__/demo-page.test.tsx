// frontend/app/demo/launch-detector/__tests__/demo-page.test.tsx

/**
 * BUG-714: the demo launch detector page asked with a fetch() of its own, without credentials
 * and without a look at the status. The route requires sign-in, so every run was refused and
 * the page said nothing. It runs on the dashboard's hook (useLaunchDetector) now.
 *
 * Only fetch is stubbed: the page, the hook, lib/api/launch.ts and the API client run as they do
 * in the browser.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import LaunchDetectorDemo from '@/app/demo/launch-detector/page';

const API = 'https://api.example';

const SCANNING = { agent: 'scanner', thought_type: 'observation', content: 'Scanning launch signals' };
const ASSESSED = {
  agent: 'assessor',
  thought_type: 'recommendation',
  content: 'Prepare a promotion',
  is_final: true,
  metadata: { assessment: { threat_level: 'high' } },
};
const DONE = { done: true };

function eventStream(events: object[], { open = false } = {}) {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      events.forEach((event) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`)));
      if (!open) controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

type FetchCall = [input: string, init: RequestInit];

describe('Demo launch detector page', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const runButton = () => screen.getByRole('button', { name: 'Detect Launch' }) as HTMLButtonElement;

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    removeAllTokens();
  });

  afterEach(() => {
    cleanup(); // first: a run that is still going must not meet the page without the stand-ins
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    removeAllTokens();
  });

  it('asks through the shared client: the session cookies and the bearer token', async () => {
    setToken('session-token');
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, DONE]));
    render(<LaunchDetectorDemo />);

    fireEvent.click(runButton());
    await screen.findByText('Scanning launch signals');

    const [url, init] = calls()[0];
    expect(url).toBe(`${API}/api/v1/launch/analyze/stream`);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(init.headers).toMatchObject({ Authorization: 'Bearer session-token' });
    expect(Object.fromEntries((init.body as FormData).entries())).toEqual({
      competitor: 'Apple',
      your_product: 'Galaxy S24',
      simulate_launch: 'true',
    });
  });

  it('shows the messages and the threat level, and no error', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, ASSESSED, DONE]));
    render(<LaunchDetectorDemo />);

    fireEvent.click(runButton());

    await screen.findByText('Prepare a promotion');
    expect(screen.getByText('Scanning launch signals')).toBeTruthy();
    expect(screen.getByText('high').className).toContain('text-orange-400');
    // BUG-545: the posts of this run, simulated by default here, are made up, and the page says so.
    expect(screen.getByRole('complementary', { name: 'Sample data' }).textContent).toMatch(/made-up examples/);
    expect(screen.getByText(/Threat Level \(sample data\)/)).toBeTruthy();
    await waitFor(() => expect(runButton()).toBeTruthy()); // the run ended
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows no sample-data note for a run on real posts', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, ASSESSED, DONE]));
    render(<LaunchDetectorDemo />);

    fireEvent.click(screen.getByRole('checkbox', { name: /Simulate Launch/ }));
    fireEvent.click(runButton());

    await screen.findByText('Prepare a promotion');
    expect((calls()[0][1].body as FormData).get('simulate_launch')).toBe('false');
    expect(screen.queryByText(/sample data/i)).toBeNull();
    expect(screen.getByText('Threat Level:')).toBeTruthy();
  });

  it('says why a run was refused', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));
    render(<LaunchDetectorDemo />);

    fireEvent.click(runButton());

    expect((await screen.findByRole('alert')).textContent).toBe('Too many requests. Please try again later.');
    expect(runButton().disabled).toBe(false);
  });

  it('shows a failure the stream reports, after the messages it got', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING, { error: 'The analysis failed.' }]));
    render(<LaunchDetectorDemo />);

    fireEvent.click(runButton());

    expect((await screen.findByRole('alert')).textContent).toBe('The analysis failed.');
    expect(screen.getByText('Scanning launch signals')).toBeTruthy();
  });

  it('shows no error for a run stopped with the button', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([SCANNING], { open: true }));
    render(<LaunchDetectorDemo />);

    fireEvent.click(runButton());
    await screen.findByText('Scanning launch signals');
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));

    await waitFor(() => expect(runButton()).toBeTruthy());
    expect(screen.queryByRole('alert')).toBeNull();
    expect((calls()[0][1].signal as AbortSignal).aborted).toBe(true);
  });

  it('offers no GIF, and refuses one before it is sent (BUG-720)', async () => {
    const { container } = render(<LaunchDetectorDemo />);
    const picker = container.querySelector('input[type="file"]') as HTMLInputElement;
    expect(picker.accept).toBe('image/png,image/jpeg,image/webp');

    fireEvent.change(picker, { target: { files: [new File(['GIF89a'], 'shot.gif', { type: 'image/gif' })] } });

    expect((await screen.findByRole('alert')).textContent).toBe('File must be an image (PNG, JPEG, or WebP)');
    expect(runButton().disabled).toBe(true);
    fireEvent.click(runButton());
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('does not ask without both names', () => {
    render(<LaunchDetectorDemo />);

    fireEvent.change(screen.getByDisplayValue('Apple'), { target: { value: '  ' } });

    expect(runButton().disabled).toBe(true);
    fireEvent.click(runButton());
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

// frontend/app/demo/crisis-detector/__tests__/demo-page.test.tsx

/**
 * The demo crisis detector page reads the analysis stream like the rest of the app, and says
 * why a run did not start.
 *
 * GET /api/v1/crisis/analyze/stream requires sign-in since 2026-12-15 and counts against the
 * user's AI budget. Until then the page asked with a fetch() of its own, without credentials
 * and without a look at the status: a refused request (401, 429, 422) left the page empty,
 * with the reason only in the console.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import CrisisDetectorDemo from '@/app/demo/crisis-detector/page';

const API = 'https://api.example';

const MONITORING = { agent: 'monitor', thought_type: 'observation', content: 'Scanning sentiment data' };
const RESPONDING = { agent: 'response', thought_type: 'recommendation', content: 'Reply to the reviews' };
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

describe('Demo crisis detector page', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];
  const runButton = () => screen.getByRole('button', { name: 'Run Analysis' }) as HTMLButtonElement;
  const productInput = () => screen.getByRole('textbox') as HTMLInputElement;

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
    window.history.replaceState({}, '', '/');
  });

  it('asks through the shared client: the session cookies and the bearer token', async () => {
    setToken('session-token');
    fetchMock.mockResolvedValueOnce(eventStream([MONITORING, DONE]));
    render(<CrisisDetectorDemo />);

    fireEvent.click(runButton());
    await screen.findByText('Scanning sentiment data');

    const [url, init] = calls()[0];
    expect(url).toBe(`${API}/api/v1/crisis/analyze/stream?product=iPhone+15+Pro&simulate_crisis=false`);
    expect(init).toMatchObject({ method: 'GET', credentials: 'include' });
    expect(init.headers).toMatchObject({ Authorization: 'Bearer session-token' });
  });

  it('shows each agent message as it arrives, and no error', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([MONITORING, RESPONDING, DONE]));
    render(<CrisisDetectorDemo />);

    fireEvent.click(runButton());

    await screen.findByText('Scanning sentiment data');
    await screen.findByText('Reply to the reviews');
    await waitFor(() => expect(runButton()).toBeTruthy()); // the run ended: the button is "Run Analysis" again
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says so when the AI budget is spent', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }));
    render(<CrisisDetectorDemo />);

    fireEvent.click(runButton());

    const alert = await screen.findByRole('alert');
    expect(alert.textContent?.trim()).not.toBe('');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(runButton().disabled).toBe(false));
  });

  it('says so when the visitor is not signed in', async () => {
    window.history.replaceState({}, '', '/login'); // the client does not navigate away from /login
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'Refresh token missing' }));
    render(<CrisisDetectorDemo />);

    fireEvent.click(runButton());

    const alert = await screen.findByRole('alert');
    expect(alert.textContent?.trim()).not.toBe('');
  });

  it('shows a failure the stream reports, after the messages it got', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([MONITORING, { error: 'Crisis analysis failed.' }]));
    render(<CrisisDetectorDemo />);

    fireEvent.click(runButton());

    expect((await screen.findByRole('alert')).textContent).toBe('Crisis analysis failed.');
    screen.getByText('Scanning sentiment data');
  });

  it('clears the last failure when a new run starts', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(429, { detail: 'Too many requests. Please try again later.' }))
      .mockResolvedValueOnce(eventStream([MONITORING, DONE]));
    render(<CrisisDetectorDemo />);

    fireEvent.click(runButton());
    await screen.findByRole('alert');
    await waitFor(() => expect(runButton().disabled).toBe(false));
    fireEvent.click(runButton());

    await screen.findByText('Scanning sentiment data');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows no error for a run stopped with the button', async () => {
    fetchMock.mockResolvedValueOnce(eventStream([MONITORING], { open: true }));
    render(<CrisisDetectorDemo />);

    fireEvent.click(runButton());
    await screen.findByText('Scanning sentiment data');
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));

    await waitFor(() => expect(runButton()).toBeTruthy());
    expect(screen.queryByRole('alert')).toBeNull();
    expect((calls()[0][1].signal as AbortSignal).aborted).toBe(true);
  });

  it('does not ask without a product name', () => {
    render(<CrisisDetectorDemo />);

    fireEvent.change(productInput(), { target: { value: '   ' } });

    expect(runButton().disabled).toBe(true);
    fireEvent.click(runButton());
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

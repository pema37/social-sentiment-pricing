// frontend/app/demo/autonomous-pipeline/__tests__/demo-stream.test.tsx

/**
 * The demo page reads the pipeline stream at /api/v1/autonomous/stream/... the way every API
 * call authenticates.
 *
 * NEXT_PUBLIC_API_URL names the API host only (lib/api adds /api/v1 to it). The page used the
 * variable as its whole base, so with it set the stream URL lacked /api/v1. It then read the
 * stream with an EventSource, which sends cookies only: no bearer token for the Shopify
 * embedded session and no refresh of an expired access cookie. Since 2026-12-10 it reads it
 * with fetch through lib/api.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { removeAllTokens } from '@/lib/auth/token';
import DemoPage from '@/app/demo/autonomous-pipeline/page';

const SCOUTING = {
  agent: 'scout',
  phase: 'scanning',
  content: 'Scanning 4 competitors',
  timestamp: '2026-12-10T09:00:00Z',
  is_complete: false,
};
const DONE = { ...SCOUTING, agent: 'pipeline', phase: 'complete', content: 'Pipeline finished', is_complete: true };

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

type FetchCall = [input: string, init: RequestInit];

describe('Demo autonomous pipeline stream', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  async function runDemo(until = 'Pipeline finished') {
    const view = render(<DemoPage />);
    fireEvent.click(screen.getByRole('button', { name: /Run Autonomous Pipeline/ }));
    await screen.findByText(until);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = calls()[0];
    return { view, opened: new URL(url), init };
  }

  beforeEach(() => {
    fetchMock = vi.fn().mockImplementation(async () => eventStream([SCOUTING, DONE]));
    vi.stubGlobal('fetch', fetchMock);
    removeAllTokens();
    // happy-dom has no layout: the page scrolls its event list into view on every change.
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it('adds /api/v1 to the API host it is given, and sends the session cookie', async () => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'https://api.example');

    const { opened, init } = await runDemo();

    expect(opened.origin).toBe('https://api.example');
    expect(opened.pathname).toBe('/api/v1/autonomous/stream/demo-product-001');
    expect(init).toMatchObject({ method: 'GET', credentials: 'include' });
    screen.getByText('complete');
  });

  it('uses the local API, with /api/v1, when no host is set', async () => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', '');

    const { opened } = await runDemo();

    expect(opened.origin).toBe('http://localhost:8000');
    expect(opened.pathname).toBe('/api/v1/autonomous/stream/demo-product-001');
  });

  it('closes the stream when the page is left', async () => {
    fetchMock.mockImplementation(async () => eventStream([SCOUTING], { open: true }));

    const { view, init } = await runDemo('Scanning 4 competitors');
    expect(init.signal?.aborted).toBe(false);
    view.unmount();

    expect(init.signal?.aborted).toBe(true);
  });
});

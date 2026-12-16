// frontend/app/(dashboard)/pricing/autonomous/__tests__/page.timestamps.test.tsx
//
// BUG-492: each event card of the pipeline stream printed its time with
// new Date(event.timestamp).toLocaleTimeString(), unguarded: "Invalid Date" for a timestamp
// that does not parse, and the time of the 1970 epoch ("12:00:00 AM" in UTC) for
// null. Such an event now shows "Time unknown". A valid timestamp reads exactly as before.
//
// The pipeline and products hooks are mocked; the page and its cards are the real ones.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { AutonomousAgentEvent } from '@/types';

const mocks = vi.hoisted(() => ({ pipeline: { events: [] as unknown[] } }));

vi.mock('@/lib/hooks/use-products', () => ({
  useProducts: () => ({ data: { items: [] }, isLoading: false }),
}));

vi.mock('@/lib/hooks/use-autonomous-pipeline', () => ({
  useAutonomousPipeline: () => ({
    events: mocks.pipeline.events,
    status: 'complete',
    elapsed: 0,
    run: vi.fn(),
    stop: vi.fn(),
  }),
}));

import AutonomousPipelinePage from '@/app/(dashboard)/pricing/autonomous/page';

// The stream may send anything in place of a timestamp, so the fixtures type it loosely.
type EventFromStream = Omit<AutonomousAgentEvent, 'timestamp'> & { timestamp?: unknown };

function event(content: string, timestamp: unknown): AutonomousAgentEvent {
  const fromStream: EventFromStream = { agent: 'scout', phase: 'scanning', content, timestamp, is_complete: false };
  // The type promises a string timestamp; the stream does not.
  return fromStream as AutonomousAgentEvent;
}

/** The time printed under an event's text. */
function timeOf(content: string): string | null {
  return screen.getByText(content).nextElementSibling?.textContent ?? null;
}

describe('Autonomous pipeline event times', () => {
  beforeEach(() => {
    mocks.pipeline.events = [];
    // happy-dom has no layout: the page scrolls its event list into view on every change.
    Element.prototype.scrollIntoView = vi.fn();
  });

  it('prints a valid timestamp exactly as before', () => {
    const valid = '2026-12-10T12:00:00Z';
    mocks.pipeline.events = [event('Scanning 4 competitors', valid)];
    render(<AutonomousPipelinePage />);

    expect(timeOf('Scanning 4 competitors')).toBe(new Date(valid).toLocaleTimeString());
  });

  it('shows "Time unknown" for a timestamp that is missing or does not parse', () => {
    mocks.pipeline.events = [
      event('Garbage time', 'garbage'), // it showed "Invalid Date"
      event('Empty time', ''), // it showed "Invalid Date"
      event('Null time', null), // it showed the 1970 epoch's time
      event('No time', undefined), // it showed "Invalid Date"
      event('Valid time', '2026-12-10T12:00:00.123456+00:00'),
    ];
    render(<AutonomousPipelinePage />);

    expect(timeOf('Garbage time')).toBe('Time unknown');
    expect(timeOf('Empty time')).toBe('Time unknown');
    expect(timeOf('Null time')).toBe('Time unknown');
    expect(timeOf('No time')).toBe('Time unknown');
    expect(timeOf('Valid time')).toBe(new Date('2026-12-10T12:00:00.123456+00:00').toLocaleTimeString());
    expect(screen.queryByText('Invalid Date')).toBeNull();
  });
});

// frontend/lib/__tests__/utils.format-relative-time.test.ts
//
// BUG-505: formatRelativeTime and formatDate returned the literal 'Invalid date' for a value that
// does not parse, shown for example as IntegrationCard's "Last Sync: Invalid date". They now
// return 'Date unknown', which reads as a value on its own like BUG-481/492's fallbacks. A missing
// value still gives 'N/A', and readable values print exactly as before.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { formatDate, formatRelativeTime } from '../utils';

// The relative times below depend on the time between two instants only, not on the zone.
const NOW = new Date('2026-12-10T12:00:00Z');

describe('formatRelativeTime', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ['30 seconds ago', '2026-12-10T11:59:30Z', 'just now'],
    ['5 minutes ago', '2026-12-10T11:55:00Z', '5m ago'],
    ['2 hours ago', '2026-12-10T10:00:00Z', '2h ago'],
    ['3 days ago', '2026-12-07T12:00:00Z', '3d ago'],
  ])('prints a readable value %s as before', (_label, value, expected) => {
    expect(formatRelativeTime(value)).toBe(expected);
    expect(formatRelativeTime(new Date(value))).toBe(expected);
  });

  it('prints an older value as its date, through formatDate, as before', () => {
    const value = '2026-11-01T12:00:00Z';
    expect(formatRelativeTime(value)).toBe(formatDate(value));
    // The literal holds wherever noon UTC is the same calendar day as in UTC.
    if (new Date(value).getDate() === new Date(value).getUTCDate()) {
      expect(formatRelativeTime(value)).toBe('Nov 1, 2026');
    }
  });

  it.each([
    ['an unparseable string', 'garbage'],
    ['a blank string', '   '],
    ['an out-of-range ISO string', '2026-13-45T99:00:00Z'],
    ['an Invalid Date', new Date('garbage')],
  ])('returns "Date unknown" for %s, never "Invalid date"', (_label, value) => {
    const text = formatRelativeTime(value);
    expect(text).toBe('Date unknown');
    expect(text).not.toMatch(/invalid/i);
  });

  it.each([
    ['null', null],
    ['undefined', undefined],
    ['an empty string', ''],
  ])('keeps "N/A" for %s', (_label, value) => {
    expect(formatRelativeTime(value)).toBe('N/A');
  });
});

describe('formatDate', () => {
  it('prints a readable value as its day', () => {
    expect(formatDate('2026-11-01T12:00:00')).toBe('Nov 1, 2026'); // local noon: the same day in any zone
    expect(formatDate(new Date(2026, 10, 1, 12))).toBe('Nov 1, 2026');
  });

  it.each(['garbage', '   ', '2026-13-45T99:00:00Z', new Date('garbage')])(
    'returns "Date unknown" for %s, never "Invalid date"',
    (value) => {
      expect(formatDate(value)).toBe('Date unknown');
    }
  );

  it.each([null, undefined, ''])('keeps "N/A" for %s', (value) => {
    expect(formatDate(value)).toBe('N/A');
  });
});

// frontend/lib/domain/__tests__/dates.test.ts
//
// BUG-481: components handed API timestamps straight to date-fns, e.g.
// formatDistanceToNow(new Date(alert.created_at), { addSuffix: true }). A missing, empty or
// unparseable value makes an Invalid Date, and date-fns 4 throws RangeError "Invalid time value"
// while the component renders. A null value does not throw: new Date(null) is the 1970 epoch,
// shown as "almost 57 years ago". These helpers give null, or a fallback text, for both.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { format } from 'date-fns';
import { UNKNOWN_DATE, parseTimestamp, formatTimestamp, formatTimeAgo } from '@/lib/domain/dates';

const NOW = new Date('2026-12-11T18:00:00Z');
const CREATED = '2026-12-10T09:30:00Z'; // a day and a half before NOW

/** Values that are not a usable timestamp, whatever the field's type says. */
const NOT_A_TIMESTAMP: ReadonlyArray<readonly [string, unknown]> = [
  ['null', null],
  ['undefined', undefined],
  ['an empty string', ''],
  ['a blank string', '   '],
  ['"garbage"', 'garbage'],
  ['a word', 'yesterday'],
  ['an ISO string with out-of-range fields', '2026-13-45T99:00:00Z'],
  ['the number 0 (the 1970 epoch)', 0],
  ['a number of milliseconds', NOW.getTime()],
  ['NaN', Number.NaN],
  ['a boolean', true],
  ['an object', { created_at: CREATED }],
  ['an array', [CREATED]],
  ['an Invalid Date', new Date('garbage')],
];

describe('parseTimestamp', () => {
  it.each(NOT_A_TIMESTAMP)('returns null for %s', (_case, value) => {
    expect(parseTimestamp(value)).toBeNull();
  });

  it.each([
    ['in UTC', '2026-12-10T09:30:00Z', Date.UTC(2026, 11, 10, 9, 30)],
    ['with microseconds and +00:00, as Pydantic sends it', '2026-12-10T09:30:00.123456+00:00', Date.UTC(2026, 11, 10, 9, 30, 0, 123)],
    ['with another offset', '2026-12-10T09:30:00+05:30', Date.UTC(2026, 11, 10, 4, 0)],
  ])('parses an ISO 8601 timestamp %s', (_case, value, expected) => {
    const date = parseTimestamp(value);
    expect(date).toBeInstanceOf(Date);
    expect(date?.getTime()).toBe(expected);
  });

  it('reads a timestamp without an offset as local time, as new Date does', () => {
    expect(parseTimestamp('2026-12-10T09:30:00')?.getTime()).toBe(
      new Date(2026, 11, 10, 9, 30).getTime()
    );
  });

  it('returns a valid Date unchanged', () => {
    const date = new Date(CREATED);
    expect(parseTimestamp(date)).toBe(date);
  });
});

describe('formatTimestamp', () => {
  it('formats a valid timestamp as date and time', () => {
    const text = formatTimestamp(CREATED);
    expect(text).toBe(format(new Date(CREATED), 'PPp'));
    expect(text).toMatch(/^Dec \d{1,2}, 2026, \d{1,2}:\d{2} [AP]M$/);
  });

  it('formats a Date', () => {
    expect(formatTimestamp(new Date(CREATED))).toBe(format(new Date(CREATED), 'PPp'));
  });

  it.each(NOT_A_TIMESTAMP)('shows "Unknown" for %s', (_case, value) => {
    expect(formatTimestamp(value)).toBe('Unknown');
  });

  it('shows the given fallback instead of "Unknown"', () => {
    expect(formatTimestamp(null, 'Never')).toBe('Never');
    expect(formatTimestamp('garbage', '')).toBe('');
  });

  it('exports the default fallback', () => {
    expect(UNKNOWN_DATE).toBe('Unknown');
  });
});

describe('formatTimeAgo', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('says how long ago a valid timestamp was', () => {
    expect(formatTimeAgo(CREATED)).toBe('1 day ago');
    expect(formatTimeAgo('2026-12-11T15:00:00Z')).toBe('about 3 hours ago');
  });

  it('accepts a Date', () => {
    expect(formatTimeAgo(new Date('2026-12-11T17:55:00Z'))).toBe('5 minutes ago');
  });

  it('says how far ahead a timestamp in the future is', () => {
    expect(formatTimeAgo('2026-12-11T18:05:00Z')).toBe('in 5 minutes');
  });

  it.each(NOT_A_TIMESTAMP)('shows "Unknown" for %s, never a time since 1970', (_case, value) => {
    expect(formatTimeAgo(value)).toBe('Unknown');
  });

  it('shows the given fallback instead of "Unknown"', () => {
    expect(formatTimeAgo(undefined, 'Date unknown')).toBe('Date unknown');
    expect(formatTimeAgo(CREATED, 'Date unknown')).toBe('1 day ago');
  });
});

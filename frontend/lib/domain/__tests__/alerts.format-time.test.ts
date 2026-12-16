// frontend/lib/domain/__tests__/alerts.format-time.test.ts
//
// BUG-492: formatAlertTime(dateString) computed the minutes since new Date(dateString). For a
// value that does not parse every difference is NaN, every comparison is false, and it fell
// through to date.toLocaleDateString(): "Invalid Date". null is new Date(0), the 1970 epoch, so
// it printed that day ("12/31/1969" west of UTC). Both now give "Date unknown". Valid
// timestamps read as before: "Just now", "5m ago", "3h ago", "2d ago", then the date.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { formatAlertTime } from '@/lib/domain/alerts';

const NOW = new Date('2026-12-11T18:00:00Z');

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  vi.useRealTimers();
});

describe('formatAlertTime', () => {
  it.each([
    ['null', null],
    ['undefined', undefined],
    ['an empty string', ''],
    ['a blank string', '   '],
    ['"garbage"', 'garbage'],
    ['an ISO string with out-of-range fields', '2026-13-45T99:00:00Z'],
  ])('shows "Date unknown" for %s', (_case, value) => {
    expect(formatAlertTime(value)).toBe('Date unknown');
  });

  it('never shows "Invalid Date" or the 1970 epoch', () => {
    for (const value of [null, undefined, '', 'garbage']) {
      const text = formatAlertTime(value);
      expect(text).not.toBe('Invalid Date');
      expect(text).not.toBe(new Date(0).toLocaleDateString());
    }
  });

  it('shows a valid timestamp relative to now, as before', () => {
    expect(formatAlertTime('2026-12-11T17:59:30Z')).toBe('Just now');
    expect(formatAlertTime('2026-12-11T17:55:00Z')).toBe('5m ago');
    expect(formatAlertTime('2026-12-11T14:30:00.123456+00:00')).toBe('3h ago');
    expect(formatAlertTime('2026-12-09T18:00:00Z')).toBe('2d ago');
  });

  it('shows a future timestamp as "Just now", as before', () => {
    expect(formatAlertTime('2026-12-11T18:05:00Z')).toBe('Just now');
  });

  it('shows the date of a timestamp a week or more ago, exactly as toLocaleDateString() did', () => {
    const old = '2026-11-20T12:00:00Z';
    expect(formatAlertTime(old)).toBe(new Date(old).toLocaleDateString());
  });
});

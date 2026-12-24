// frontend/lib/domain/__tests__/dates.locale.test.ts
//
// BUG-492: views showed API timestamps with new Date(value).toLocaleDateString() (or
// toLocaleTimeString() / toLocaleString()), unguarded. That never throws, but it prints
// "Invalid Date" for a value that does not parse, and the 1970 epoch for null ("12/31/1969" west
// of UTC). formatLocaleDate, formatLocaleTime and formatLocaleDateTime print exactly
// what that call printed for a valid timestamp, and the caller's fallback for anything else;
// with a null fallback they return null, so that a chart can leave the point out.

import { describe, it, expect } from 'vitest';
import { formatLocaleDate, formatLocaleTime, formatLocaleDateTime } from '@/lib/domain/dates';

// Noon on Dec 10, 2026 in the runner's time zone, sent as the API sends timestamps (UTC ISO 8601).
// Its local day is Dec 10 in every zone (UTC-12 to UTC+14), so the literal checks below hold
// wherever the tests run. A fixed instant such as noon UTC is Dec 11 east of UTC+11.
const VALID = new Date(2026, 11, 10, 12).toISOString();
const VALID_AS_PYDANTIC_SENDS_IT = VALID.replace(/\.\d{3}Z$/, '.123456+00:00');

/** Values that are not a usable timestamp, whatever the field's type says. */
const NOT_A_TIMESTAMP: ReadonlyArray<readonly [string, unknown]> = [
  ['null', null],
  ['undefined', undefined],
  ['an empty string', ''],
  ['a blank string', '   '],
  ['"garbage"', 'garbage'],
  ['an ISO string with out-of-range fields', '2026-13-45T99:00:00Z'],
  ['the number 0 (the 1970 epoch)', 0],
  ['an Invalid Date', new Date('garbage')],
];

/** The options the views pass (see BUG-492's call sites). */
const VIEW_FORMATS: ReadonlyArray<readonly [string, Intl.LocalesArgument, Intl.DateTimeFormatOptions | undefined]> = [
  ['the runtime default', undefined, undefined],
  ['a chart day (en-US, short month)', 'en-US', { month: 'short', day: 'numeric' }],
  ['a billing date (en-US, short month, year)', 'en-US', { year: 'numeric', month: 'short', day: 'numeric' }],
  ['the profile date (en-US, long month)', 'en-US', { year: 'numeric', month: 'long', day: 'numeric' }],
  ['the audit date (en-US, month first)', 'en-US', { month: 'short', day: 'numeric', year: 'numeric' }],
];

describe('the calls these helpers replace', () => {
  it('print "Invalid Date" for a value that does not parse and the 1970 epoch for null', () => {
    expect(new Date('garbage').toLocaleDateString()).toBe('Invalid Date');
    expect(new Date('').toLocaleTimeString()).toBe('Invalid Date');
    // new Date(null) is new Date(0): the views showed the epoch's date for a null timestamp.
    expect(new Date(0).getTime()).toBe(0);
    expect(new Date(0).toLocaleString()).not.toBe('Invalid Date');
  });
});

describe('formatLocaleDate', () => {
  it.each(VIEW_FORMATS)('prints a valid timestamp exactly as toLocaleDateString did, for %s', (_case, locales, options) => {
    for (const value of [VALID, VALID_AS_PYDANTIC_SENDS_IT]) {
      expect(formatLocaleDate(value, 'Date unknown', locales, options)).toBe(
        new Date(value).toLocaleDateString(locales, options)
      );
    }
  });

  it('prints the en-US formats the views use', () => {
    expect(formatLocaleDate(VALID, 'x', 'en-US', { month: 'short', day: 'numeric' })).toBe('Dec 10');
    expect(formatLocaleDate(VALID, 'x', 'en-US', { year: 'numeric', month: 'short', day: 'numeric' })).toBe(
      'Dec 10, 2026'
    );
    expect(formatLocaleDate(VALID, 'x', 'en-US', { year: 'numeric', month: 'long', day: 'numeric' })).toBe(
      'December 10, 2026'
    );
  });

  it('uses the runtime default locale and format when none is given, as toLocaleDateString() does', () => {
    expect(formatLocaleDate(VALID, 'x')).toBe(new Date(VALID).toLocaleDateString());
  });

  it('accepts a valid Date', () => {
    const date = new Date(VALID);
    expect(formatLocaleDate(date, 'x', 'en-US', { month: 'short', day: 'numeric' })).toBe('Dec 10');
  });

  it.each(NOT_A_TIMESTAMP)('prints the fallback for %s, never "Invalid Date" or a 1969/1970 date', (_case, value) => {
    const text = formatLocaleDate(value, 'Date unknown', 'en-US', { year: 'numeric', month: 'short', day: 'numeric' });
    expect(text).toBe('Date unknown');
  });

  it.each(NOT_A_TIMESTAMP)('returns null for %s when the fallback is null', (_case, value) => {
    expect(formatLocaleDate(value, null, 'en-US', { month: 'short', day: 'numeric' })).toBeNull();
  });

  it('returns the text, not null, for a valid timestamp when the fallback is null', () => {
    expect(formatLocaleDate(VALID, null, 'en-US', { month: 'short', day: 'numeric' })).toBe('Dec 10');
  });
});

describe('formatLocaleTime', () => {
  it.each(VIEW_FORMATS)('prints a valid timestamp exactly as toLocaleTimeString did, for %s', (_case, locales, options) => {
    expect(formatLocaleTime(VALID, 'Time unknown', locales, options)).toBe(
      new Date(VALID).toLocaleTimeString(locales, options)
    );
  });

  it('uses the runtime default when none is given, as toLocaleTimeString() does', () => {
    expect(formatLocaleTime(VALID_AS_PYDANTIC_SENDS_IT, 'x')).toBe(new Date(VALID_AS_PYDANTIC_SENDS_IT).toLocaleTimeString());
  });

  it.each(NOT_A_TIMESTAMP)('prints the fallback for %s', (_case, value) => {
    expect(formatLocaleTime(value, 'Time unknown')).toBe('Time unknown');
  });

  it('returns null for a value that does not parse when the fallback is null', () => {
    expect(formatLocaleTime('garbage', null)).toBeNull();
  });
});

describe('formatLocaleDateTime', () => {
  it.each(VIEW_FORMATS)('prints a valid timestamp exactly as toLocaleString did, for %s', (_case, locales, options) => {
    expect(formatLocaleDateTime(VALID, 'at an unknown time', locales, options)).toBe(
      new Date(VALID).toLocaleString(locales, options)
    );
  });

  it('uses the runtime default when none is given, as toLocaleString() does', () => {
    expect(formatLocaleDateTime(VALID, 'x')).toBe(new Date(VALID).toLocaleString());
  });

  it.each(NOT_A_TIMESTAMP)('prints the fallback for %s', (_case, value) => {
    expect(formatLocaleDateTime(value, 'at an unknown time')).toBe('at an unknown time');
  });

  it('returns null for null when the fallback is null', () => {
    expect(formatLocaleDateTime(null, null)).toBeNull();
  });
});

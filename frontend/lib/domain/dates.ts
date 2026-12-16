// frontend/lib/domain/dates.ts
// Display helpers for API timestamps (BUG-114, BUG-481, BUG-492).
//
// The API sends timestamps as ISO 8601 strings, and the client hands response JSON to components
// unchecked, so a field typed `string` can still arrive null, missing, empty or unparseable.
// date-fns throws RangeError "Invalid time value" when asked to format an Invalid Date, which
// crashes the component that renders it, and new Date(null) is the 1970 epoch ("almost 57 years
// ago"). Parse with parseTimestamp, or format with the helpers below, instead of passing
// new Date(value) to date-fns.

import { format, formatDistanceToNow, isDate, isValid } from 'date-fns';

/** Shown in place of a date that is missing or does not parse. */
export const UNKNOWN_DATE = 'Unknown';

/**
 * An API timestamp as a Date, or null when it is missing or does not parse.
 *
 * Accepts a non-blank string that `new Date()` can parse, such as the ISO 8601 the backend sends
 * ("Z" or an offset, up to microseconds; one without an offset is read as local time, as
 * `new Date()` does), and a valid Date, which is returned as it is. Anything else gives null,
 * including numbers: an API timestamp is never a number, and 0 would be the 1970 epoch.
 */
export function parseTimestamp(value: unknown): Date | null {
  if (isDate(value)) {
    return isValid(value) ? value : null;
  }
  if (typeof value !== 'string' || value.trim() === '') {
    return null;
  }
  const date = new Date(value);
  return isValid(date) ? date : null;
}

/** The timestamp as date and time, e.g. "Dec 10, 2026, 1:30 AM", or `fallback` when it is not a date. */
export function formatTimestamp(value: unknown, fallback: string = UNKNOWN_DATE): string {
  const date = parseTimestamp(value);
  return date ? format(date, 'PPp') : fallback;
}

/**
 * How long ago the timestamp was, e.g. "about 3 hours ago" ("in 5 minutes" for a future one),
 * or `fallback` when it is not a date.
 */
export function formatTimeAgo(value: unknown, fallback: string = UNKNOWN_DATE): string {
  const date = parseTimestamp(value);
  return date ? formatDistanceToNow(date, { addSuffix: true }) : fallback;
}

// The runtime's own date formats (BUG-492).
//
// Views printed API timestamps with new Date(value).toLocaleDateString(locales, options), or
// toLocaleTimeString / toLocaleString. That never throws, but it prints "Invalid Date" for a
// value that does not parse, and the 1970 epoch for null (new Date(null) is new Date(0):
// "12/31/1969" west of UTC). The helpers below print exactly what that call printed
// for a timestamp parseTimestamp accepts: the same Date, with the same locales and options
// (left out, they are the runtime's default locale and format, as when the call has none).
// For anything else they return `fallback`, which each view words to read naturally where the
// date appears ("Date unknown", "Renews on an unknown date", ...). A null fallback gives null,
// e.g. for a chart to leave out a point it cannot place on its time axis.

/** The date as `toLocaleDateString(locales, options)` prints it, e.g. "12/10/2026", or `fallback`. */
export function formatLocaleDate<F extends string | null>(
  value: unknown,
  fallback: F,
  locales?: Intl.LocalesArgument,
  options?: Intl.DateTimeFormatOptions
): string | F {
  const date = parseTimestamp(value);
  return date ? date.toLocaleDateString(locales, options) : fallback;
}

/** The time of day as `toLocaleTimeString(locales, options)` prints it, e.g. "4:00:00 AM", or `fallback`. */
export function formatLocaleTime<F extends string | null>(
  value: unknown,
  fallback: F,
  locales?: Intl.LocalesArgument,
  options?: Intl.DateTimeFormatOptions
): string | F {
  const date = parseTimestamp(value);
  return date ? date.toLocaleTimeString(locales, options) : fallback;
}

/**
 * Date and time as `toLocaleString(locales, options)` prints them, e.g. "12/10/2026, 4:00:00 AM",
 * or `fallback`.
 */
export function formatLocaleDateTime<F extends string | null>(
  value: unknown,
  fallback: F,
  locales?: Intl.LocalesArgument,
  options?: Intl.DateTimeFormatOptions
): string | F {
  const date = parseTimestamp(value);
  return date ? date.toLocaleString(locales, options) : fallback;
}

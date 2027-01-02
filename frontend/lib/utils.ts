// Utility functions used throughout the app

import { type ClassValue, clsx } from 'clsx';
import { twMerge } from 'tailwind-merge';

// Merge Tailwind classes safely (handles conflicts like "p-2 p-4" → "p-4")
export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** How amounts in `currency` (ISO 4217) are written. In US dollars while nobody has said the currency. */
function currencyFormat(currency?: string | null, options?: Intl.NumberFormatOptions): Intl.NumberFormat {
  // Intl throws for a code that is not three letters.
  const code = currency && /^[a-z]{3}$/i.test(currency) ? currency : 'USD';
  return new Intl.NumberFormat('en-US', { style: 'currency', currency: code, ...options });
}

/**
 * An amount in its currency: 1234.56 is "$1,234.56", in CAD "CA$1,234.56", in EUR "€1,234.56". One that is missing
 * or not a number is 0.
 */
export function formatCurrency(
  amount: number | string | null | undefined,
  currency?: string | null,
  options?: Intl.NumberFormatOptions
): string {
  const value = typeof amount === 'string' ? parseFloat(amount) : amount;
  return currencyFormat(currency, options).format(value == null || Number.isNaN(value) ? 0 : value);
}

/** What stands before the amounts in `currency`: "$", "CA$", "€", "CHF". */
export function currencySign(currency?: string | null): string {
  return currencyFormat(currency).formatToParts(0).find(({ type }) => type === 'currency')?.value ?? '$';
}

// Format percentage with sign (e.g., 3.5 → "+3.5%", -2.1 → "-2.1%")
export function formatPercentage(value: number | string, decimals = 1): string {
  const numValue = typeof value === 'string' ? parseFloat(value) : value;
  
  if (isNaN(numValue)) {
    return '0%';
  }
  
  return `${numValue >= 0 ? '+' : ''}${numValue.toFixed(decimals)}%`;
}

// Format date (e.g., "2024-01-15" → "Jan 15, 2024"). 'N/A' and 'Date unknown' as in formatRelativeTime.
export function formatDate(date: string | Date | null | undefined): string {
  if (!date) {
    return 'N/A';
  }
  
  const dateObj = new Date(date);
  
  if (isNaN(dateObj.getTime())) {
    return 'Date unknown';
  }
  
  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  }).format(dateObj);
}

// Format relative time (e.g., "5m ago", "2h ago", "3d ago").
// A missing value gives 'N/A'. A value that does not parse gives 'Date unknown' (BUG-505: it was
// the literal 'Invalid date'), which reads as a value on its own ("Last Sync", "Connected", table
// cells) like BUG-481/492's fallbacks do. For a time in the past: a later one is 'just now', as the
// server's clock can be a little ahead. For one still to come: formatTimeAgo in lib/domain/dates.
export function formatRelativeTime(date: string | Date | null | undefined): string {
  if (!date) {
    return 'N/A';
  }

  const then = new Date(date);

  if (isNaN(then.getTime())) {
    return 'Date unknown';
  }
  
  const now = new Date();
  const seconds = Math.floor((now.getTime() - then.getTime()) / 1000);
  
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  if (seconds < 604800) return `${Math.floor(seconds / 86400)}d ago`;
  
  return formatDate(date);
}

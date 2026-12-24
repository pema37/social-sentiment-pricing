// frontend/lib/domain/currencies.ts
//
// The currency of a competitor's price: an ISO 4217 code, or '' while nobody has said it. The
// backend stores '' when a page shows only "$49.99", which is several countries' (BUG-625).

/** The currencies to choose from: those the backend recognises beside a price (services/price_text.py). */
export const CURRENCY_CODES = [
  'AED', 'ARS', 'AUD', 'BGN', 'BHD', 'BRL', 'CAD', 'CHF', 'CLP', 'CNY', 'COP', 'CZK', 'DKK', 'EGP',
  'EUR', 'GBP', 'HKD', 'HUF', 'IDR', 'ILS', 'INR', 'IQD', 'ISK', 'JOD', 'JPY', 'KRW', 'KWD', 'LYD',
  'MAD', 'MXN', 'MYR', 'NGN', 'NOK', 'NZD', 'OMR', 'PEN', 'PHP', 'PLN', 'QAR', 'RON', 'RUB', 'SAR',
  'SEK', 'SGD', 'THB', 'TND', 'TRY', 'TWD', 'UAH', 'USD', 'VND', 'ZAR',
] as const;

/** False only when both currencies are known and differ: such prices are not compared. */
export function canBeCompared(currency?: string | null, other?: string | null): boolean {
  return !currency || !other || currency === other;
}

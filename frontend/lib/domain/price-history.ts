// frontend/lib/domain/price-history.ts

/**
 * The rows of a product's price history (GET /api/v1/products/{id}/price-history), as the
 * product page shows them. Pure functions.
 *
 * The API sends each change as {old_price, new_price, change_percent, change_reason,
 * created_at, ...}, its Decimals as text ("29.99"). Some entries carry `price` (the shape the
 * frontend's PriceHistoryEntry type still names); it is read when new_price is not there.
 *
 * FIXED (2026-12-11, audit-r2-3): the card parsed `price` as it came, so a price that was missing
 * (every row of the API, which has no `price`) or not a number read "$NaN". Such a price is
 * null here, and the card shows a dash.
 */

/** One row of the price history. */
export interface PriceHistoryRow {
  /** The entry's id; null when it has none. */
  id: string | null;
  /** The price after the change; null when it is missing or not a number. */
  price: number | null;
  /** The price before the change; null when it is not known. */
  previousPrice: number | null;
  /** The change in percent from previousPrice to price; null when it cannot be computed. */
  changePercent: number | null;
  /** When the price changed (the API's created_at); null when it is missing or not a date. */
  date: string | null;
  /** Why the price changed (the API's change_reason, e.g. "manual"); null when there is none. */
  reason: string | null;
}

/** A price as the API sends it (a number, or a Decimal as text); null when it is not a finite number. */
export function priceValue(value: unknown): number | null {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === 'string' && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

/** The fields of an entry, or none for a value that is not an object. */
function fieldsOf(entry: unknown): Record<string, unknown> {
  return entry && typeof entry === 'object' ? (entry as Record<string, unknown>) : {};
}

/** The price after the change: new_price, else price. */
function priceAfter(fields: Record<string, unknown>): number | null {
  return 'new_price' in fields ? priceValue(fields.new_price) : priceValue(fields.price);
}

function textOf(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function dateOf(value: unknown): string | null {
  return typeof value === 'string' && !Number.isNaN(Date.parse(value)) ? value : null;
}

/**
 * The rows of `entries`, newest first as the API sends them. The price before a change is the
 * entry's old_price; an entry without one (the `price` shape) takes the price of the entry
 * after it in the list (the change before it), as the card always did.
 */
export function priceHistoryRows(entries: readonly unknown[]): PriceHistoryRow[] {
  return entries.map((entry, index) => {
    const fields = fieldsOf(entry);
    const price = priceAfter(fields);
    const previousPrice =
      'old_price' in fields
        ? priceValue(fields.old_price)
        : index + 1 < entries.length
          ? priceAfter(fieldsOf(entries[index + 1]))
          : null;
    const changePercent =
      price !== null && previousPrice !== null && previousPrice !== 0
        ? ((price - previousPrice) / previousPrice) * 100
        : null;

    return {
      id: textOf(fields.id),
      price,
      previousPrice,
      changePercent,
      date: dateOf(fields.created_at),
      reason: textOf(fields.change_reason),
    };
  });
}

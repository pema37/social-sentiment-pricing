// frontend/lib/domain/product-lines.ts
//
// Reads a pasted list of products, a line each: "Name, price" or "Name, price, SKU", separated by
// commas, ";" or tabs. The public audit page (app/audit) sends them to /api/v1/prospect/audit.
//
// FIX (2026-12-21, BUG-624): "Classic T-Shirt, 29,99" was 29 with the SKU "99", "Sofa, 1,299.00"
// was 1, and a line with "$29.99" was left out.
// FIX (2026-12-21, review of BUG-624): a SKU of digits ("Shirt, 29.99, 12345", an EAN) or with
// letters before its digits ("ABC123") was read as the price; and one line the server refuses (see
// ProspectProductRow in backend/schemas/prospect_audit.py) made it refuse the whole audit.

import { readPrice } from './price-text';

/** What the audit takes (backend/schemas/prospect_audit.py). */
export const MAX_PRODUCTS = 1000;
const MAX_NAME_LENGTH = 500;
const MAX_SKU_LENGTH = 100;
const MAX_PRICE = 100_000_000;
/**
 * No line of a product is longer: one that is is not read (the time to read a line grows with its
 * square). A name of 500 characters outside the Basic Multilingual Plane is 1000 UTF-16 units.
 */
const MAX_LINE_LENGTH = 1500;
/** How many of the lines left out a note names. */
const NAMED_LINES = 5;

export interface ListedProduct {
  name: string;
  price: number;
  sku?: string;
}

export interface ProductList {
  /** At most MAX_PRODUCTS, each within what the server takes. */
  products: ListedProduct[];
  /** What the merchant should know: the lines left out, and why. */
  notes: string[];
}

export function readProductLines(text: string): ProductList {
  const products: ListedProduct[] = [];
  const leftOut: string[] = [];
  const lines = text.split(/\r\n?|\n/);
  let index = 0;
  for (; index < lines.length && products.length < MAX_PRODUCTS; index += 1) {
    const line = lines[index];
    if (line.length > MAX_LINE_LENGTH) {
      leftOut.push(`line ${index + 1}, longer than ${MAX_LINE_LENGTH} characters`);
      continue;
    }
    const product = readProductLine(line.trim());
    const problem = product && whyNotTaken(product);
    if (problem) leftOut.push(`line ${index + 1}, ${problem}`);
    else if (product) products.push(product);
  }

  const notes: string[] = [];
  if (leftOut.length) {
    const more = leftOut.length - NAMED_LINES;
    const named = leftOut.slice(0, NAMED_LINES).join('; ');
    notes.push(`Left out: ${named}${more > 0 ? `; and ${more} more ${more === 1 ? 'line' : 'lines'}` : ''}.`);
  }
  if (lines.slice(index).some((line) => line.trim())) {
    notes.push(`An audit takes ${MAX_PRODUCTS} products at most: the lines after line ${index} are left out.`);
  }
  return { products, notes };
}

/** Why the server would refuse a product, or null. It counts characters, not UTF-16 units. */
function whyNotTaken({ name, price, sku }: ListedProduct): string | null {
  if (price > MAX_PRICE) return `a price over ${MAX_PRICE.toLocaleString('en-US')}`;
  if ([...name].length > MAX_NAME_LENGTH) return `a name longer than ${MAX_NAME_LENGTH} characters`;
  if (sku && [...sku].length > MAX_SKU_LENGTH) return `a SKU longer than ${MAX_SKU_LENGTH} characters`;
  return null;
}

/** A price as nobody writes a SKU: with a decimal or thousands mark, or a currency sign ("89.00", "$89"). */
function isWrittenAsPrice(text: string): boolean {
  return readPrice(text) !== null && /[.,]\d|\p{Sc}/u.test(text);
}

/**
 * The product of a line, or null when it has no name or no price above 0 (a header line). In the
 * order the page asks for them, the first reading that has a price:
 *   1. the name is the first cell, the rest is the price ("Sofa, 1,299.00");
 *   2. the name is the first cell, the last is the SKU ("Shirt, 29,99, 12345");
 *   3. the name has commas, the price is the end of the line written as one ("Sofa, grey, 1,299");
 *   4. the name has commas, the last cell is the SKU ("Sofa, grey, 899, 12345");
 *   5. the name has commas, the price is the end of the line ("Sofa, grey, 3-seater, 899").
 * A reading with a SKU is not taken when the SKU is written as a price and the price is not
 * ("Shoes, EU 42, 89.00": "EU" may be a currency). Of the readings 3 and 5 the longest price wins,
 * so that "29,99" is not cut at its comma.
 */
function readProductLine(line: string): ListedProduct | null {
  const separator = line.includes('\t') ? '\t' : line.includes(';') ? ';' : ',';
  const pattern = new RegExp(`\\s*${separator}[${separator}\\s]*`, 'g');
  const cuts = [...line.matchAll(pattern)].map((match) => [match.index ?? 0, (match.index ?? 0) + match[0].length]);
  const last = cuts.at(-1);
  const first = cuts[0];
  if (!first || !last) return null;

  const withoutSku = ([start, end]: number[], isPrice: (text: string) => boolean): ListedProduct | null => {
    const name = line.slice(0, start);
    const text = line.slice(end);
    const price = isPrice(text) ? readPrice(text) : null;
    return name && price ? { name, price } : null;
  };
  const withSku = ([start, end]: number[]): ListedProduct | null => {
    if (end > last[0]) return null;
    const name = line.slice(0, start);
    const text = line.slice(end, last[0]);
    const sku = line.slice(last[1]);
    const price = readPrice(text);
    if (!name || !price || (isWrittenAsPrice(sku) && !isWrittenAsPrice(text))) return null;
    return { name, price, sku: sku || undefined };
  };
  const anyPrice = (text: string) => readPrice(text) !== null;
  const later = cuts.slice(1);
  const firstOf = (some: number[][], read: (cut: number[]) => ListedProduct | null): ListedProduct | null => {
    for (const cut of some) {
      const product = read(cut);
      if (product) return product;
    }
    return null;
  };

  return (
    withoutSku(first, anyPrice) ??
    withSku(first) ??
    firstOf(later, (cut) => withoutSku(cut, isWrittenAsPrice)) ??
    firstOf(later.slice(0, -1), withSku) ??
    firstOf(later, (cut) => withoutSku(cut, anyPrice))
  );
}

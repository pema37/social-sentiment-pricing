// frontend/lib/domain/product-csv.ts
//
// Reads the products of a CSV file: a merchant's own list, or what WooCommerce and Shopify export.
//
// FIX (2026-12-21, BUG-624): a price "29,99" was read as 2999. WooCommerce exports the prices of a
// store with a decimal comma like that.
// FIX (2026-12-21, BUG-627): no product of a Shopify export could be imported (its price column was
// unknown), a description with a line break split its row, a file with ";" was one column, and one
// value the server cannot store made it refuse the whole file.

import type { ImportProductRow } from '@/lib/api/products';
import { readPrice } from './price-text';
import { MAX_DESCRIPTION, MAX_IMAGE_URL, ONE_LINK, takesMoreThan, tooLong } from './field-limits';

/** What one import takes (POST /api/v1/products/import). */
export const MAX_PRODUCTS = 1000;
// What the server stores. It refuses the whole import for one row outside these.
const MAX_NAME_LENGTH = 255;
const MAX_SKU_LENGTH = 100;
const MAX_CATEGORY_LENGTH = 100;
const MIN_PRICE = 0.01;
const MAX_PRICE = 99_999_999.99;

/** How many rows whose cost cannot be read are named. */
const NAMED_ROWS = 5;

type Field = 'name' | 'sku' | 'base_price' | 'cost' | 'description' | 'category' | 'image_url';

/**
 * The columns a field is read from, the first with a value in it: the names of our own list, of
 * WooCommerce's export, and of Shopify's ("Variant Price" in older files, "Price" in current ones).
 */
const COLUMNS: Record<Field, readonly string[]> = {
  name: ['name', 'product name', 'title', 'product title'],
  sku: ['sku', 'product sku', 'variant sku', 'item number', 'item_number'],
  base_price: ['price', 'base_price', 'base price', 'regular_price', 'regular price', 'variant price'],
  cost: ['cost', 'cost per item', 'cost_price', 'cost price', 'unit cost', 'cost of goods'],
  description: ['description', 'product description', 'body (html)', 'short_description', 'short description'],
  category: ['category', 'categories', 'type', 'product category'],
  image_url: ['image', 'image_url', 'image url', 'images', 'image src', 'product image url', 'featured_image'],
};
/** What ties the rows of one product together in a Shopify export. */
const SHOPIFY_HANDLES = ['handle', 'url handle'];

export interface ProductFile {
  /** At most MAX_PRODUCTS. */
  products: ImportProductRow[];
  /** Why a row was left out, a sentence for each. */
  errors: string[];
  /** What the merchant should know about the file as a whole. */
  notes: string[];
  ignoredColumns: string[];
}

export function readProductFile(text: string): ProductFile {
  const { records, unclosedRow } = parseCsv(text);
  const [headers = [], ...rows] = records;
  const names = headers.map((header) => header.toLowerCase());
  const isWooCommerce = names.includes('categories');
  const columns = findColumns(names, isWooCommerce);
  const handle = names.findIndex((name) => SHOPIFY_HANDLES.includes(name));
  const used = new Set(Object.values(columns).flat());

  const products: ImportProductRow[] = [];
  const errors: string[] = [];
  const notes: string[] = [];
  const ignoredColumns = headers.filter((header, index) => header && !used.has(index));

  if (unclosedRow) {
    notes.push(`A quotation mark (") in row ${unclosedRow} is never closed: that row and what follows it are left out.`);
  }
  const missing = !columns.name.length ? 'name' : !columns.base_price.length ? 'price' : null;
  if (missing) {
    notes.push(`The file has no "${missing}" column. Rename the one that holds your products' ${missing}s to "${missing}" and choose the file again.`);
    return { products, errors, notes, ignoredColumns };
  }

  let furtherRows = 0;
  const withoutCost: number[] = [];
  rows.forEach((row, index) => {
    const valueOf = (field: Field) => columns[field].map((column) => row[column]).find(Boolean) ?? '';
    if (!row.some(Boolean)) return;
    if (row[handle] && !valueOf('name')) {
      furtherRows += 1;
      return;
    }
    const result = readRow(valueOf, isWooCommerce);
    if ('error' in result) {
      errors.push(`Row ${index + 2}: ${result.error}`);
      return;
    }
    products.push(result.product);
    if (valueOf('cost') && result.product.cost === undefined) withoutCost.push(index + 2);
  });

  if (furtherRows) {
    notes.push(`${furtherRows} ${furtherRows === 1 ? 'row holds' : 'rows hold'} further variants or images. A product is imported once, with the price and SKU of its first variant.`);
  }
  if (withoutCost.length) notes.push(withoutCostNote(withoutCost));
  if (products.length > MAX_PRODUCTS) {
    notes.push(`An import takes ${MAX_PRODUCTS} products at most. The last ${products.length - MAX_PRODUCTS} of this file are left out: import them from a second file.`);
  }
  return { products: products.slice(0, MAX_PRODUCTS), errors, notes, ignoredColumns };
}

/** The rows whose cost cannot be read: their products are imported without one. */
function withoutCostNote(rows: number[]): string {
  const named = rows.slice(0, NAMED_ROWS).join(', ');
  const more = rows.length > NAMED_ROWS ? ` and ${rows.length - NAMED_ROWS} more` : '';
  const [where, what] = rows.length === 1 ? ['row', 'product is'] : ['rows', 'products are'];
  return `The cost in ${where} ${named}${more} cannot be read. The ${what} imported without a cost: you can enter it afterwards.`;
}

/** Where the file has the columns of each field, the best first. */
function findColumns(names: string[], isWooCommerce: boolean): Record<Field, number[]> {
  const find = (field: Field) =>
    COLUMNS[field]
      // In WooCommerce "Type" is a kind of product ("simple"), not a category.
      .filter((name) => !(isWooCommerce && name === 'type'))
      .map((name) => names.indexOf(name))
      .filter((index) => index >= 0);
  return {
    name: find('name'),
    sku: find('sku'),
    base_price: find('base_price'),
    cost: find('cost'),
    description: find('description'),
    category: find('category'),
    image_url: find('image_url'),
  };
}

/** The first entry of a list, as WooCommerce writes one: "first, second", with a comma in an entry as "\,". */
const firstOf = (list: string) => (/^(?:[^\\,]+|\\,?)*/.exec(list)?.[0] ?? '').replaceAll('\\,', ',').trim();

/** "1.299" is 1299 in a German list and 1.30 in an American one. */
const CAN_BE_TWO_PRICES = /^\D*[1-9]\d{0,2}\.\d{3}\D*$/;

/** What the merchant pays for one, or undefined: none in the row, or none that can be read. */
function readCost(text: string): number | undefined {
  const cost = CAN_BE_TWO_PRICES.test(text) ? null : readPrice(text);
  return cost === null || cost > MAX_PRICE ? undefined : cost;
}

function readRow(
  valueOf: (field: Field) => string,
  isWooCommerce: boolean,
): { product: ImportProductRow } | { error: string } {
  const name = valueOf('name');
  const sku = valueOf('sku');
  const priceText = valueOf('base_price');
  const price = readPrice(priceText);

  if (!name) return { error: 'Missing product name' };
  if (name.length > MAX_NAME_LENGTH) return { error: `The name "${name.slice(0, 40)}..." is longer than ${MAX_NAME_LENGTH} characters` };
  if (sku.length > MAX_SKU_LENGTH) return { error: `The SKU of "${name}" is longer than ${MAX_SKU_LENGTH} characters` };
  if (!priceText) return { error: `No price for "${name}"` };
  if (CAN_BE_TWO_PRICES.test(priceText)) {
    return { error: `The price "${priceText}" of "${name}" can be read in two ways. Write it with two decimals, or without the point` };
  }
  if (price === null || price < MIN_PRICE || price > MAX_PRICE) return { error: `Invalid price "${priceText}" for "${name}"` };

  let description = valueOf('description');
  let category = valueOf('category');
  if (isWooCommerce) {
    // Its line breaks are written "\n".
    description = description.replaceAll('\\n', '\n');
    category = firstOf(category);
  }
  if (takesMoreThan(MAX_DESCRIPTION, [description])) return { error: tooLong(`The description of "${name}"`, MAX_DESCRIPTION) };
  const imageUrl = firstOf(valueOf('image_url'));
  if (takesMoreThan(MAX_IMAGE_URL, [imageUrl])) return { error: tooLong(`The image address of "${name}"`, MAX_IMAGE_URL, ONE_LINK) };
  if (category.length > MAX_CATEGORY_LENGTH) {
    category = (category.split('>').at(-1) ?? '').trim().slice(0, MAX_CATEGORY_LENGTH); // of a path its last part
  }
  return {
    product: {
      name,
      base_price: price,
      cost: readCost(valueOf('cost')),
      sku: sku || undefined,
      description: description || undefined,
      category: category || undefined,
      image_url: imageUrl || undefined,
    },
  };
}

/** What Windows-1252 has at 0x80 to 0x9F, where Latin-1 has control characters. Five are unused. */
const WINDOWS_1252 =
  '\u20ac\u0081\u201a\u0192\u201e\u2026\u2020\u2021\u02c6\u2030\u0160\u2039\u0152\u008d\u017d\u008f' +
  '\u0090\u2018\u2019\u201c\u201d\u2022\u2013\u2014\u02dc\u2122\u0161\u203a\u0153\u009d\u017e\u0178';

/**
 * The text of a file. Excel's CSV in Europe is Windows-1252, whose "€" and "ü" are not UTF-8.
 * A browser's TextDecoder reads it; some Node releases read it as Latin-1 (Node 20.20 turns "€"
 * into a control character), and the tests run in Node, so what is left of 0x80 to 0x9F is read here.
 */
export function decodeCsv(bytes: ArrayBuffer): string {
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    return new TextDecoder('windows-1252')
      .decode(bytes)
      .replace(/[\u0080-\u009f]/g, (character) => WINDOWS_1252[character.charCodeAt(0) - 0x80]);
  }
}

/**
 * The records of a CSV text (RFC 4180: a quoted cell may hold line breaks), its cells separated by
 * the one of "," ";" and tab that its first line has most of. Excel writes ";" where "," is the
 * decimal separator. A quotation mark that is never closed takes in the rest of the file: that
 * record is left out, its number (from 1) in `unclosedRow`.
 */
export function parseCsv(text: string): { records: string[][]; unclosedRow: number | null } {
  const source = text.replace(/\r\n?/g, '\n').trimEnd();
  const header = source.split('\n', 1)[0].replace(/"[^"]*"/g, '');
  const cells = (separator: string) => header.split(separator).length;
  const separator = [';', '\t'].reduce((best, other) => (cells(other) > cells(best) ? other : best), ',');

  const records: string[][] = [[]];
  let cell = '';
  let quoted = false;
  const endCell = () => {
    records[records.length - 1].push(cell.trim());
    cell = '';
  };
  for (let i = 0; i < source.length; i += 1) {
    const char = source[i];
    if (quoted) {
      if (char !== '"') cell += char;
      else if (source[i + 1] === '"') {
        cell += '"';
        i += 1;
      } else quoted = false;
    } else if (char === '"' && !cell.trim()) {
      quoted = true;
    } else if (char === separator || char === '\n') {
      endCell();
      if (char === '\n') records.push([]);
    } else {
      cell += char;
    }
  }
  if (quoted) return { records: records.slice(0, -1), unclosedRow: records.length };
  endCell();
  return { records, unclosedRow: null };
}

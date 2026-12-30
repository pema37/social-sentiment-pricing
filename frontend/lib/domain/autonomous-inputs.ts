// frontend/lib/domain/autonomous-inputs.ts

/**
 * The inputs of an autonomous pipeline run, as a pipeline page's form holds them, and the rules
 * they must meet before a run starts. Pure functions.
 *
 * The rules are the backend's limits (backend/api/v1/routes/autonomous_pipeline.py:
 * PRODUCT_ID_MAX_LENGTH, CATEGORY_MAX_LENGTH, PRICE_MAX, MARGIN_FLOOR_PCT_MAX), which answers 422
 * to anything else:
 *   product id      1 to 255 characters
 *   current price   above 0, at most 1,000,000,000
 *   category        at most 100 characters; it may be empty
 *   cost basis      0 to 1,000,000,000
 *   margin floor    0 to 1,000 percent
 *
 * Why the form holds text: a page that keeps each number as `parseFloat(text) || 0` sends an
 * emptied or unreadable field as 0, so a run starts on a cost of 0 nobody typed, and a price of
 * 0 comes back as a bare 422 (the demo page did until 2026-12-15, the dashboard page until
 * 2026-12-23). A form of the text of each field can show what is wrong with it, and a run starts
 * only with values these rules accept.
 */

import type { AutonomousPipelineConfig, Product } from '@/types';

export const PRODUCT_ID_MAX_LENGTH = 255;
export const CATEGORY_MAX_LENGTH = 100;
export const PRICE_MAX = 1_000_000_000;
export const MARGIN_FLOOR_PCT_MAX = 1000;

/** A pipeline page's form: the text of each input, as typed. */
export interface AutonomousInputForm {
  product_id: string;
  current_price: string;
  product_category: string;
  cost_basis: string;
  margin_floor_pct: string;
}

/** The fields the rules check: all of them. */
export type AutonomousInputField = keyof AutonomousInputForm;

/** The message to show beside each field that breaks a rule. A valid field has no entry. */
export type AutonomousInputErrors = Partial<Record<AutonomousInputField, string>>;

export interface AutonomousInputCheck {
  errors: AutonomousInputErrors;
  /** What to run the pipeline with; null while any field is invalid. */
  config: AutonomousPipelineConfig | null;
}

/** The form that shows `config`: each number as its input displays it. */
export function autonomousFormFrom(config: AutonomousPipelineConfig): AutonomousInputForm {
  return {
    product_id: config.product_id,
    current_price: String(config.current_price),
    product_category: config.product_category,
    cost_basis: String(config.cost_basis),
    margin_floor_pct: String(config.margin_floor_pct),
  };
}

/** A product's own category as a run sends it: '' when it has none. A select does not show the spaces around it. */
function ownCategory(category: string | null | undefined): string {
  return (category ?? '').trim();
}

/**
 * The form once `product` is chosen: its id, its price, its category and its cost. A store sync
 * makes products without a cost: the field is then left empty, for the merchant to fill in, since
 * the run's lowest price is the cost plus the margin floor. (Until 2026-12-24 it kept the page's
 * example of 45, or the cost of the product chosen before: BUG-991.)
 */
export function fillFromProduct(
  form: AutonomousInputForm,
  product: Pick<Product, 'id' | 'base_price' | 'current_price' | 'category' | 'cost'>
): AutonomousInputForm {
  return {
    ...form,
    product_id: product.id,
    current_price: String(product.current_price ?? product.base_price ?? form.current_price),
    product_category: ownCategory(product.category),
    cost_basis: String(product.cost ?? ''),
  };
}

export interface AutonomousCategoryOption {
  value: string;
  label: string;
}

const COMMON_CATEGORIES: readonly AutonomousCategoryOption[] = [
  { value: 'electronics', label: 'Electronics' },
  { value: 'fashion', label: 'Fashion' },
  { value: 'home_goods', label: 'Home Goods' },
  { value: 'software', label: 'Software / SaaS' },
  { value: 'food_beverage', label: 'Food & Beverage' },
];

/**
 * The options of a category select: no category, the chosen product's own one when it is not a
 * common one, and the common ones. `category`, what the form holds, is always among them: a
 * select shows its first option for a value it has no option for, so the dashboard page showed
 * "Electronics" while it sent the product's own category, or an empty one (until 2026-12-23).
 */
export function autonomousCategoryOptions(
  category: string,
  productCategory?: string | null
): AutonomousCategoryOption[] {
  const own = ownCategory(productCategory);
  const listed = ['', ...COMMON_CATEGORIES.map(({ value }) => value)];
  const unlisted = [...new Set([own, category])].filter((value) => !listed.includes(value));
  return [
    { value: '', label: 'No category' },
    ...unlisted.map((value) => ({ value, label: value === own ? `${value} (from the product)` : value })),
    ...COMMON_CATEGORIES,
  ];
}

// A plain decimal number, with an optional sign and exponent: what a number input can hold.
const DECIMAL = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i;

/**
 * The number a field's text states, or null when the text is empty or is not a plain decimal
 * number ("12abc", "99,99", "0x1f", "Infinity"). A number too large for a float is read as
 * infinite, which no range accepts.
 */
export function parseDecimalInput(text: string): number | null {
  const trimmed = text.trim();
  return DECIMAL.test(trimmed) ? Number(trimmed) : null;
}

/** How the messages name each field. */
const FIELD_NAMES: Record<AutonomousInputField, string> = {
  product_id: 'product ID',
  current_price: 'current price',
  product_category: 'category',
  cost_basis: 'cost basis',
  margin_floor_pct: 'margin floor',
};

/**
 * What the backend says of inputs it still refuses (422), each text with the name of its field:
 * "Input should be less than or equal to 1000000000" can be the price or the cost.
 */
export function refusedInputsText(fieldErrors: Record<string, string[]>): string {
  return Object.entries(fieldErrors)
    .map(([field, texts]) => {
      const name = FIELD_NAMES[field as AutonomousInputField] ?? field;
      return `${name.charAt(0).toUpperCase()}${name.slice(1)}: ${texts.join('. ')}`;
    })
    .join('. ');
}

interface NumberRule {
  /** How the messages name the field. */
  name: string;
  /** 0 itself is refused. */
  aboveZero: boolean;
  max: number;
  /** Follows the maximum in its message. */
  unit: string;
}

const NUMBER_RULES: Record<Exclude<AutonomousInputField, 'product_id' | 'product_category'>, NumberRule> = {
  current_price: { name: FIELD_NAMES.current_price, aboveZero: true, max: PRICE_MAX, unit: '' },
  cost_basis: { name: FIELD_NAMES.cost_basis, aboveZero: false, max: PRICE_MAX, unit: '' },
  margin_floor_pct: { name: FIELD_NAMES.margin_floor_pct, aboveZero: false, max: MARGIN_FLOOR_PCT_MAX, unit: '%' },
};

/** Why `value` breaks `rule`, or null when it does not. */
function numberError(value: number | null, rule: NumberRule): string | null {
  if (value === null) {
    return `Enter the ${rule.name} as a number.`;
  }
  if (rule.aboveZero ? value <= 0 : value < 0) {
    return `The ${rule.name} must be ${rule.aboveZero ? 'greater than 0' : '0 or more'}.`;
  }
  if (value > rule.max) {
    return `The ${rule.name} must be at most ${rule.max.toLocaleString('en-US')}${rule.unit}.`;
  }
  return null;
}

/** Why `text` is too long, or null. In characters (code points), as the backend counts: an emoji is one, not two. */
function lengthError(name: string, text: string, max: number): string | null {
  return Array.from(text).length > max ? `The ${name} must be at most ${max} characters.` : null;
}

/** Why `productId` (already trimmed) cannot be sent, or null when it can. */
function productIdError(productId: string): string | null {
  return productId === ''
    ? 'Enter a product ID.'
    : lengthError(FIELD_NAMES.product_id, productId, PRODUCT_ID_MAX_LENGTH);
}

/**
 * Check a form against the backend's limits: the message for each invalid field, and the values
 * to run the pipeline with when there is none. The product id is sent without the spaces
 * around it.
 */
export function validateAutonomousInputs(form: AutonomousInputForm): AutonomousInputCheck {
  const productId = form.product_id.trim();
  const numbers = {
    current_price: parseDecimalInput(form.current_price),
    cost_basis: parseDecimalInput(form.cost_basis),
    margin_floor_pct: parseDecimalInput(form.margin_floor_pct),
  };

  const errors: AutonomousInputErrors = {};
  const productProblem = productIdError(productId);
  if (productProblem) errors.product_id = productProblem;
  const categoryProblem = lengthError(FIELD_NAMES.product_category, form.product_category, CATEGORY_MAX_LENGTH);
  if (categoryProblem) errors.product_category = categoryProblem;
  for (const field of ['current_price', 'cost_basis', 'margin_floor_pct'] as const) {
    const problem = numberError(numbers[field], NUMBER_RULES[field]);
    if (problem) errors[field] = problem;
  }

  const { current_price, cost_basis, margin_floor_pct } = numbers;
  if (Object.keys(errors).length > 0 || current_price === null || cost_basis === null || margin_floor_pct === null) {
    return { errors, config: null };
  }
  return {
    errors,
    config: {
      product_id: productId,
      current_price,
      product_category: form.product_category,
      cost_basis,
      margin_floor_pct,
    },
  };
}

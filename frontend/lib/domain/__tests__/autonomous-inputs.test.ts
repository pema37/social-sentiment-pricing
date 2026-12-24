// frontend/lib/domain/__tests__/autonomous-inputs.test.ts

/**
 * The inputs of an autonomous pipeline run, checked before the run starts.
 *
 * The pipeline pages kept each number as `parseFloat(text) || 0`: an emptied or unreadable field
 * was sent as 0. A run then started on a cost of 0 nobody typed, and a price of 0 came back as a
 * bare 422. The rules here are the backend's limits (backend/api/v1/routes/autonomous_pipeline.py):
 * a product id of 1 to 255 characters, a price above 0 and at most a billion, a category of at
 * most 100 characters (or none), a cost from 0 to a billion, a margin floor from 0 to 1000 percent.
 */

import { describe, it, expect } from 'vitest';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  CATEGORY_MAX_LENGTH,
  MARGIN_FLOOR_PCT_MAX,
  PRICE_MAX,
  PRODUCT_ID_MAX_LENGTH,
  autonomousCategoryOptions,
  autonomousFormFrom,
  fillFromProduct,
  refusedInputsText,
  parseDecimalInput,
  validateAutonomousInputs,
  type AutonomousInputForm,
} from '@/lib/domain/autonomous-inputs';

/** The demo page's defaults, as its form holds them. */
const VALID: AutonomousInputForm = {
  product_id: 'demo-product-001',
  current_price: '99.99',
  product_category: 'electronics',
  cost_basis: '45',
  margin_floor_pct: '20',
};

const form = (fields: Partial<AutonomousInputForm> = {}): AutonomousInputForm => ({ ...VALID, ...fields });

describe('the limits', () => {
  it('are a product id of 255 characters, a category of 100, a billion for a price or a cost, and 1000 percent', () => {
    expect([PRODUCT_ID_MAX_LENGTH, CATEGORY_MAX_LENGTH, PRICE_MAX, MARGIN_FLOOR_PCT_MAX]).toEqual([
      255, 100, 1_000_000_000, 1000,
    ]);
  });

  const backendRoute = resolve(
    dirname(fileURLToPath(import.meta.url)),
    '../../../../backend/api/v1/routes/autonomous_pipeline.py'
  );

  // Skipped where the frontend is checked out without the backend beside it.
  it.skipIf(!existsSync(backendRoute))("are the ones the backend's route declares", () => {
    const source = readFileSync(backendRoute, 'utf8');
    const declared = (name: string) => {
      const match = source.match(new RegExp(`^${name} = ([0-9_.]+)$`, 'm'));
      return match ? Number(match[1].replace(/_/g, '')) : null;
    };

    expect(declared('PRODUCT_ID_MAX_LENGTH')).toBe(PRODUCT_ID_MAX_LENGTH);
    expect(declared('CATEGORY_MAX_LENGTH')).toBe(CATEGORY_MAX_LENGTH);
    expect(declared('PRICE_MAX')).toBe(PRICE_MAX);
    expect(declared('MARGIN_FLOOR_PCT_MAX')).toBe(MARGIN_FLOOR_PCT_MAX);
  });
});

describe('parseDecimalInput', () => {
  it.each([
    ['99.99', 99.99],
    [' 45 ', 45],
    ['0', 0],
    ['.5', 0.5],
    ['5.', 5],
    ['-3', -3],
    ['+3', 3],
    ['1e3', 1000],
    ['1E-2', 0.01],
  ])('reads %j as %j', (text, expected) => {
    expect(parseDecimalInput(text)).toBe(expected);
  });

  it('reads a number too large for a float as infinite, for the range check to refuse', () => {
    expect(parseDecimalInput('1e999')).toBe(Number.POSITIVE_INFINITY);
  });

  it.each([
    ['empty', ''],
    ['blank', '   '],
    ['text', 'abc'],
    ['a number followed by text', '12abc'],
    ['a comma decimal', '99,99'],
    ['a thousands separator', '1,000'],
    ['hexadecimal', '0x1f'],
    ['the word Infinity', 'Infinity'],
    ['the word NaN', 'NaN'],
    ['a lone sign', '-'],
    ['a lone point', '.'],
    ['an unfinished exponent', '1e'],
    ['two numbers', '1 2'],
  ])('is null for %s', (_label, text) => {
    expect(parseDecimalInput(text)).toBeNull();
  });
});

describe('autonomousFormFrom', () => {
  it('shows each number as the input would', () => {
    expect(
      autonomousFormFrom({
        product_id: 'demo-product-001',
        current_price: 99.99,
        product_category: 'electronics',
        cost_basis: 45.0,
        margin_floor_pct: 20.0,
      })
    ).toEqual(VALID);
  });
});

describe('refusedInputsText', () => {
  it('names the input each text is about', () => {
    expect(
      refusedInputsText({
        current_price: ['Input should be less than or equal to 50'],
        product_id: ['String should have at most 255 characters', 'String is odd'],
        margin_floor_pct: ['Field required'],
      })
    ).toBe(
      'Current price: Input should be less than or equal to 50. ' +
        'Product ID: String should have at most 255 characters. String is odd. Margin floor: Field required'
    );
  });

  it('keeps the name of an input the page does not know', () => {
    expect(refusedInputsText({ run_mode: ['Field required'] })).toBe('Run_mode: Field required');
  });
});

describe('fillFromProduct', () => {
  const PRODUCT = { id: 'prod-42', base_price: 70, current_price: 59.5, category: 'Snowboards', cost: 31.25 };

  it('takes the id, the price, the category and the cost of the product, and keeps the margin floor', () => {
    expect(fillFromProduct(form({ cost_basis: '12', margin_floor_pct: '' }), PRODUCT)).toEqual({
      product_id: 'prod-42',
      current_price: '59.5',
      product_category: 'Snowboards',
      cost_basis: '31.25',
      margin_floor_pct: '',
    });
  });

  // The API's own shapes, which types/product.ts states otherwise: a price is a decimal's text,
  // and a product without a category has null.
  const fromApi = (fields: Record<string, unknown>) => ({ ...PRODUCT, ...fields }) as typeof PRODUCT;

  it("shows the price as the API's text states it", () => {
    const filled = fillFromProduct(VALID, fromApi({ current_price: '59.50' }));

    expect(filled.current_price).toBe('59.50');
    expect(validateAutonomousInputs(filled).config?.current_price).toBe(59.5);
  });

  it("shows the cost as the API's text states it", () => {
    const filled = fillFromProduct(VALID, fromApi({ cost: '18.00' }));

    expect(filled.cost_basis).toBe('18.00');
    expect(validateAutonomousInputs(filled).config?.cost_basis).toBe(18);
  });

  it('keeps a cost of 0', () => {
    expect(fillFromProduct(VALID, fromApi({ cost: 0 })).cost_basis).toBe('0');
  });

  // BUG-991: a store sync makes products without a cost. The field kept what it held: the page's
  // example of 45, or the cost of the product chosen before.
  it.each([
    ['null', null],
    ['missing', undefined],
  ])("asks for the cost when the product's is %s, whatever the form held", (_label, cost) => {
    const filled = fillFromProduct(VALID, fromApi({ cost }));

    expect(filled.cost_basis).toBe('');
    expect(validateAutonomousInputs(filled)).toEqual({
      errors: { cost_basis: 'Enter the cost basis as a number.' },
      config: null,
    });
  });

  it('takes the base price of a product that has no current one', () => {
    expect(fillFromProduct(VALID, fromApi({ current_price: null })).current_price).toBe('70');
  });

  it('keeps a price of 0, for the rules to refuse', () => {
    const filled = fillFromProduct(VALID, fromApi({ current_price: 0 }));

    expect(filled.current_price).toBe('0');
    expect(validateAutonomousInputs(filled).errors).toEqual({
      current_price: 'The current price must be greater than 0.',
    });
  });

  it.each([
    ['null', null],
    ['missing', undefined],
    ['empty', ''],
    ['blank', '   '],
  ])("leaves the category empty when the product's is %s, whatever the form held", (_label, category) => {
    expect(fillFromProduct(form({ product_category: 'home_goods' }), fromApi({ category })).product_category).toBe('');
  });

  it('takes the category without the spaces around it, which a select would not show', () => {
    expect(fillFromProduct(VALID, fromApi({ category: ' Snowboards ' })).product_category).toBe('Snowboards');
  });
});

describe('autonomousCategoryOptions', () => {
  const COMMON = [
    { value: 'electronics', label: 'Electronics' },
    { value: 'fashion', label: 'Fashion' },
    { value: 'home_goods', label: 'Home Goods' },
    { value: 'software', label: 'Software / SaaS' },
    { value: 'food_beverage', label: 'Food & Beverage' },
  ];
  const NO_CATEGORY = { value: '', label: 'No category' };

  it('offers no category, and the five common ones', () => {
    expect(autonomousCategoryOptions('electronics')).toEqual([NO_CATEGORY, ...COMMON]);
  });

  it("adds the product's own category when it is not one of them, and says whose it is", () => {
    expect(autonomousCategoryOptions('Snowboards', 'Snowboards')).toEqual([
      NO_CATEGORY,
      { value: 'Snowboards', label: 'Snowboards (from the product)' },
      ...COMMON,
    ]);
  });

  it("keeps the product's own category while another one is chosen", () => {
    expect(autonomousCategoryOptions('fashion', 'Snowboards')[1]).toEqual({
      value: 'Snowboards',
      label: 'Snowboards (from the product)',
    });
  });

  it('adds nothing for a product category that is one of the common ones, or for none', () => {
    for (const category of ['home_goods', '', '  ', null, undefined]) {
      expect(autonomousCategoryOptions('fashion', category)).toEqual([NO_CATEGORY, ...COMMON]);
    }
  });

  it("tells the product's own word from the common category that reads the same", () => {
    expect(autonomousCategoryOptions('Electronics', 'Electronics').map(({ label }) => label)).toEqual([
      'No category',
      'Electronics (from the product)',
      'Electronics',
      'Fashion',
      'Home Goods',
      'Software / SaaS',
      'Food & Beverage',
    ]);
  });

  it.each([
    ['', ''],
    ['', 'Snowboards'],
    ['Snowboards', undefined],
    ['Snowboards', 'Boards'],
    ['Snowboards', ' Snowboards '],
    ['home_goods', 'Snowboards'],
  ])('has exactly one option for the category %j a run would send (product: %j)', (category, productCategory) => {
    const values = autonomousCategoryOptions(category, productCategory).map(({ value }) => value);

    expect(values.filter((value) => value === category)).toHaveLength(1);
    expect(new Set(values).size).toBe(values.length);
  });
});

describe('validateAutonomousInputs', () => {
  it('accepts the demo defaults, and gives the values to run with', () => {
    expect(validateAutonomousInputs(VALID)).toEqual({
      errors: {},
      config: {
        product_id: 'demo-product-001',
        current_price: 99.99,
        product_category: 'electronics',
        cost_basis: 45,
        margin_floor_pct: 20,
      },
    });
  });

  it.each([
    ['the smallest price', { current_price: '0.01' }, { current_price: 0.01 }],
    ['the largest price', { current_price: '1000000000' }, { current_price: 1_000_000_000 }],
    ['a price in exponent form', { current_price: '1e9' }, { current_price: 1_000_000_000 }],
    ['a cost of zero', { cost_basis: '0' }, { cost_basis: 0 }],
    ['the largest cost', { cost_basis: '1000000000' }, { cost_basis: 1_000_000_000 }],
    ['a margin floor of zero', { margin_floor_pct: '0' }, { margin_floor_pct: 0 }],
    ['the largest margin floor', { margin_floor_pct: '1000' }, { margin_floor_pct: 1000 }],
    ['no category', { product_category: '' }, { product_category: '' }],
    ['a category that is not on the list', { product_category: 'Snowboards' }, { product_category: 'Snowboards' }],
    [
      'a category of 100 characters',
      { product_category: 'c'.repeat(100) },
      { product_category: 'c'.repeat(100) },
    ],
    ['a product id of one character', { product_id: 'p' }, { product_id: 'p' }],
    [
      'a product id of 255 characters',
      { product_id: 'p'.repeat(255) },
      { product_id: 'p'.repeat(255) },
    ],
  ])('accepts %s', (_label, fields, expected) => {
    const { errors, config } = validateAutonomousInputs(form(fields));

    expect(errors).toEqual({});
    expect(config).toMatchObject(expected);
  });

  it.each([
    ['an empty product id', { product_id: '' }, 'product_id', 'Enter a product ID.'],
    ['a blank product id', { product_id: '   ' }, 'product_id', 'Enter a product ID.'],
    [
      'a product id of 256 characters',
      { product_id: 'p'.repeat(256) },
      'product_id',
      'The product ID must be at most 255 characters.',
    ],
    ['an empty price', { current_price: '' }, 'current_price', 'Enter the current price as a number.'],
    ['a price that is not a number', { current_price: 'abc' }, 'current_price', 'Enter the current price as a number.'],
    ['a price of zero', { current_price: '0' }, 'current_price', 'The current price must be greater than 0.'],
    ['a negative price', { current_price: '-5' }, 'current_price', 'The current price must be greater than 0.'],
    [
      'a price that rounds to zero',
      { current_price: '1e-400' },
      'current_price',
      'The current price must be greater than 0.',
    ],
    [
      'a price above a billion',
      { current_price: '1000000000.01' },
      'current_price',
      'The current price must be at most 1,000,000,000.',
    ],
    [
      'a price too large for a float',
      { current_price: '1e999' },
      'current_price',
      'The current price must be at most 1,000,000,000.',
    ],
    ['an empty cost', { cost_basis: '' }, 'cost_basis', 'Enter the cost basis as a number.'],
    ['a negative cost', { cost_basis: '-0.01' }, 'cost_basis', 'The cost basis must be 0 or more.'],
    [
      'a cost above a billion',
      { cost_basis: '1000000001' },
      'cost_basis',
      'The cost basis must be at most 1,000,000,000.',
    ],
    ['an empty margin floor', { margin_floor_pct: '' }, 'margin_floor_pct', 'Enter the margin floor as a number.'],
    [
      'a negative margin floor',
      { margin_floor_pct: '-1' },
      'margin_floor_pct',
      'The margin floor must be 0 or more.',
    ],
    [
      'a margin floor above 1000 percent',
      { margin_floor_pct: '1000.5' },
      'margin_floor_pct',
      'The margin floor must be at most 1,000%.',
    ],
    [
      'a category of 101 characters',
      { product_category: 'c'.repeat(101) },
      'product_category',
      'The category must be at most 100 characters.',
    ],
  ])('refuses %s', (_label, fields, field, message) => {
    const { errors, config } = validateAutonomousInputs(form(fields));

    expect(errors).toEqual({ [field]: message });
    expect(config).toBeNull();
  });

  it('never runs on a 0 that stands for an empty field', () => {
    // parseFloat('') || 0 was 0: the cost and the margin floor then passed the backend's limits.
    const emptied = validateAutonomousInputs(form({ cost_basis: '', margin_floor_pct: '' }));

    expect(emptied.config).toBeNull();
    expect(Object.keys(emptied.errors)).toEqual(['cost_basis', 'margin_floor_pct']);
  });

  it('reports every invalid field at once', () => {
    const { errors, config } = validateAutonomousInputs({
      product_id: '',
      current_price: '0',
      product_category: 'c'.repeat(101),
      cost_basis: '-1',
      margin_floor_pct: '1001',
    });

    expect(errors).toEqual({
      product_id: 'Enter a product ID.',
      current_price: 'The current price must be greater than 0.',
      product_category: 'The category must be at most 100 characters.',
      cost_basis: 'The cost basis must be 0 or more.',
      margin_floor_pct: 'The margin floor must be at most 1,000%.',
    });
    expect(config).toBeNull();
  });

  it('runs with the product id without the spaces around it', () => {
    const { errors, config } = validateAutonomousInputs(form({ product_id: '  prod-42 ' }));

    expect(errors).toEqual({});
    expect(config?.product_id).toBe('prod-42');
  });

  it('counts the characters of a product id and of a category as the backend does, not UTF-16 units', () => {
    // Python counts '🧦' as one character; its JavaScript length is 2.
    expect(validateAutonomousInputs(form({ product_id: '🧦'.repeat(255) })).errors).toEqual({});
    expect(validateAutonomousInputs(form({ product_id: '🧦'.repeat(256) })).errors).toEqual({
      product_id: 'The product ID must be at most 255 characters.',
    });
    expect(validateAutonomousInputs(form({ product_category: '🧦'.repeat(100) })).errors).toEqual({});
    expect(validateAutonomousInputs(form({ product_category: '🧦'.repeat(101) })).errors).toEqual({
      product_category: 'The category must be at most 100 characters.',
    });
  });

  it('leaves the category as chosen', () => {
    expect(validateAutonomousInputs(form({ product_category: 'home_goods' })).config?.product_category).toBe(
      'home_goods'
    );
  });
});

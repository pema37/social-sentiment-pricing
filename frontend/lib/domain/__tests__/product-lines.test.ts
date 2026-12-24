// frontend/lib/domain/__tests__/product-lines.test.ts
//
// BUG-624: the public audit page read "Classic T-Shirt, 29,99" as 29 with the SKU "99", "Sofa,
// 1,299.00" as 1, and left out a line with "$29.99".
// Review of BUG-624: a SKU of digits ("12345", an EAN) or with up to three letters before its digits
// ("ABC123") was taken for the price, and a line the server refuses (a price over 100,000,000, a name
// over 500 characters, a SKU over 100, more than 1000 lines) made it refuse the whole audit.

import { describe, it, expect } from 'vitest';
import { readProductLines } from '../product-lines';

describe('readProductLines', () => {
  it.each([
    // Name, price, SKU, as the page asks for them
    ['Shirt, 29.99, 12345', { name: 'Shirt', price: 29.99, sku: '12345' }],
    ['Shirt,29.99,12345', { name: 'Shirt', price: 29.99, sku: '12345' }],
    ['Shirt, 29,99, ABC123', { name: 'Shirt', price: 29.99, sku: 'ABC123' }],
    ['Shirt, 29.99, ABC123', { name: 'Shirt', price: 29.99, sku: 'ABC123' }],
    ['Shirt; 29,99; 4006381333931', { name: 'Shirt', price: 29.99, sku: '4006381333931' }],
    ['Shirt\t29.99\t12345', { name: 'Shirt', price: 29.99, sku: '12345' }],
    ['Shirt, 29.99, SKU 12', { name: 'Shirt', price: 29.99, sku: 'SKU 12' }],
    ['Shirt, 29.99, 100.200', { name: 'Shirt', price: 29.99, sku: '100.200' }],
    ['Sofa, 1,299.00, 12345', { name: 'Sofa', price: 1299, sku: '12345' }],
    ['Running Shoes, 89, 120', { name: 'Running Shoes', price: 89, sku: '120' }],
    // A name with commas
    ['Sofa, grey, 1,299', { name: 'Sofa, grey', price: 1299 }],
    ['Sofa, grey, 1,299.00, SKU1', { name: 'Sofa, grey', price: 1299, sku: 'SKU1' }],
    ['Sofa, grey, 899, 12345', { name: 'Sofa, grey', price: 899, sku: '12345' }],
    ['Shoes, EU 42, 89.00', { name: 'Shoes, EU 42', price: 89 }],
    ['T-Shirt, M, 29.99', { name: 'T-Shirt, M', price: 29.99 }],
    // As before
    ['Classic T-Shirt, 29.99', { name: 'Classic T-Shirt', price: 29.99 }],
    ['Classic T-Shirt, 29,99', { name: 'Classic T-Shirt', price: 29.99 }],
    ['Classic T-Shirt, $29.99', { name: 'Classic T-Shirt', price: 29.99 }],
    ['Sofa, 1,299.00', { name: 'Sofa', price: 1299 }],
    ['Sofa; 1.299,00 €', { name: 'Sofa', price: 1299 }],
    ['Sofa\t1 299,00 kr\tS-1', { name: 'Sofa', price: 1299, sku: 'S-1' }],
    ['Galaxy S24,899.99', { name: 'Galaxy S24', price: 899.99 }],
    ['Nike Air Max 90,120', { name: 'Nike Air Max 90', price: 120 }],
    ['Running Shoes, 89.00, RS-1', { name: 'Running Shoes', price: 89, sku: 'RS-1' }],
    ['Running Shoes, 89,00, RS-1', { name: 'Running Shoes', price: 89, sku: 'RS-1' }],
    ['Sofa, grey, 3-seater, 899', { name: 'Sofa, grey, 3-seater', price: 899 }],
    ['Sofa,,99', { name: 'Sofa', price: 99 }],
    ['  Lamp ,  19.99  ', { name: 'Lamp', price: 19.99 }],
  ])('%j', (line, product) => {
    expect(readProductLines(line)).toEqual({ products: [product], notes: [] });
  });

  it('reads each line, whatever its line end, and leaves out a line without a name and a price', () => {
    expect(
      readProductLines('Product Name, Price\r\nClassic T-Shirt, 29.99\rFree gift, 0\n\n, 5\nWireless Earbuds, 49.95\nJust a note')
    ).toEqual({
      products: [
        { name: 'Classic T-Shirt', price: 29.99 },
        { name: 'Wireless Earbuds', price: 49.95 },
      ],
      notes: [],
    });
  });

  it('leaves out, and names, a line the audit cannot take', () => {
    const name501 = 'n'.repeat(501);
    const { products, notes } = readProductLines(
      [
        'Product Name, Price',
        'Shirt, 29.99',
        'Shirt, 4006381333931',
        `${name501}, 9.99`,
        `${'n'.repeat(500)}, 9.99`,
        `Lamp, 19.99, ${'s'.repeat(101)}`,
        `Lamp, 19.99, ${'s'.repeat(100)}`,
        'Sofa, 100000000',
        `${'x'.repeat(1501)}, 1`,
      ].join('\n')
    );
    expect(products).toEqual([
      { name: 'Shirt', price: 29.99 },
      { name: 'n'.repeat(500), price: 9.99 },
      { name: 'Lamp', price: 19.99, sku: 's'.repeat(100) },
      { name: 'Sofa', price: 100000000 },
    ]);
    expect(notes).toEqual([
      'Left out: line 3, a price over 100,000,000; line 4, a name longer than 500 characters; line 6, a SKU longer than 100 characters; line 9, longer than 1500 characters.',
    ]);
  });

  it('counts the characters of a name as the server does, not its UTF-16 units', () => {
    const name = '😀'.repeat(500);
    expect(readProductLines(`${name}, 9.99`).products).toEqual([{ name, price: 9.99 }]);
  });

  it('names at most five lines it leaves out', () => {
    const lines = Array.from({ length: 8 }, (_, i) => `Item ${i}, 999999999`);
    expect(readProductLines(lines.join('\n')).notes).toEqual([
      'Left out: line 1, a price over 100,000,000; line 2, a price over 100,000,000; line 3, a price over 100,000,000; line 4, a price over 100,000,000; line 5, a price over 100,000,000; and 3 more lines.',
    ]);
  });

  it('takes the first 1000 products and says so', () => {
    const lines = Array.from({ length: 1003 }, (_, i) => `Product ${i}, 9.99`);
    const { products, notes } = readProductLines(['Product Name, Price', ...lines].join('\n'));
    expect(products).toHaveLength(1000);
    expect(products.at(-1)).toEqual({ name: 'Product 999', price: 9.99 });
    expect(notes).toEqual(['An audit takes 1000 products at most: the lines after line 1001 are left out.']);
    expect(readProductLines(`${lines.slice(0, 1000).join('\n')}\n\n  \n`).notes).toEqual([]);
  });

  it('reads a long paste in little time', () => {
    const started = performance.now();
    expect(readProductLines(','.repeat(1500)).products).toEqual([]);
    expect(readProductLines(`${'a,'.repeat(749)}x`).products).toEqual([]);
    expect(readProductLines(`${'1,'.repeat(749)}x`).products).toEqual([]);
    expect(readProductLines(Array.from({ length: 5000 }, (_, i) => `Product ${i}, ${i + 1}.99`).join('\n')).products).toHaveLength(1000);
    expect(performance.now() - started).toBeLessThan(3000);
  });
});

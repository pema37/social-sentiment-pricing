// frontend/lib/domain/__tests__/product-csv.test.ts
//
// BUG-624 and BUG-627: what the product import reads from a merchant's file. The Shopify files have
// the columns of help.shopify.com/en/manual/products/import-export/using-csv, the older names and
// the current ones; the WooCommerce file is what class-wc-product-csv-exporter.php writes.

import { afterEach, describe, it, expect, vi } from 'vitest';
import { MAX_PRODUCTS, decodeCsv, parseCsv, readProductFile } from '../product-csv';

const csv = (...lines: string[]) => lines.join('\n');
const only = (text: string) => {
  const file = readProductFile(text);
  expect(file.errors).toEqual([]);
  expect(file.products).toHaveLength(1);
  return file.products[0];
};

describe('a Shopify export', () => {
  const OLDER = csv(
    'Handle,Title,Body (HTML),Vendor,Product Category,Type,Tags,Published,Option1 Name,Option1 Value,Variant SKU,Variant Inventory Qty,Variant Price,Variant Compare At Price,Image Src,Status',
    'tee,Classic Tee,"<p>Soft, ""heavy"" cotton.</p>\n<ul>\n<li>Made in Portugal</li>\n</ul>",Acme,Apparel & Accessories > Clothing,T-Shirts,"summer, cotton",true,Size,S,TEE-S,4,1299.00,1499.00,https://cdn.shopify.com/tee.jpg?v=1,active',
    'tee,,,,,,,,,M,TEE-M,0,1399.00,,,',
    'tee,,,,,,,,,,,,,,https://cdn.shopify.com/tee-back.jpg?v=1,',
    'mug,Mug,,Acme,Home & Garden,,,true,Title,Default Title,MUG-1,-2,9.50,,,active'
  );
  const CURRENT = csv(
    'Title,URL handle,Description,Vendor,Product category,Type,Status,SKU,Option1 name,Option1 value,Price,Price / International,Compare-at price,Inventory quantity,Product image URL',
    'Classic Tee,tee,Soft,Acme,Apparel & Accessories > Clothing,T-Shirts,Active,TEE-S,Size,S,29.99,,34.99,4,https://cdn.shopify.com/tee.jpg',
    ',tee,,,,,,TEE-M,,M,31.99,,,0,'
  );

  it('gives each product once, with its first variant (older column names)', () => {
    const file = readProductFile(OLDER);
    expect(file.errors).toEqual([]);
    expect(file.products).toEqual([
      {
        name: 'Classic Tee',
        sku: 'TEE-S',
        base_price: 1299,
        description: '<p>Soft, "heavy" cotton.</p>\n<ul>\n<li>Made in Portugal</li>\n</ul>',
        category: 'T-Shirts',
        image_url: 'https://cdn.shopify.com/tee.jpg?v=1',
      },
      { name: 'Mug', sku: 'MUG-1', base_price: 9.5, description: undefined, category: 'Home & Garden', image_url: undefined },
    ]);
    expect(file.notes).toEqual([
      '2 rows hold further variants or images. A product is imported once, with the price and SKU of its first variant.',
    ]);
    expect(file.ignoredColumns).toContain('Variant Compare At Price');
    expect(file.ignoredColumns).toContain('Variant Inventory Qty');
    expect(file.ignoredColumns).not.toContain('Variant Price');
  });

  it('gives each product once, with its first variant (current column names)', () => {
    const file = readProductFile(CURRENT);
    expect(file.errors).toEqual([]);
    expect(file.products).toEqual([
      {
        name: 'Classic Tee',
        sku: 'TEE-S',
        base_price: 29.99,
        description: 'Soft',
        category: 'T-Shirts',
        image_url: 'https://cdn.shopify.com/tee.jpg',
      },
    ]);
    expect(file.notes).toEqual([expect.stringMatching(/^1 row holds further variants or images\./)]);
  });
});

describe('a WooCommerce export', () => {
  const HEADER =
    'ID,Type,SKU,"GTIN, UPC, EAN, or ISBN",Name,Published,"Short description",Description,"In stock?",Stock,"Sale price","Regular price",Categories,Images';

  it('of a store with a decimal comma gives its prices, not 100 times as much', () => {
    const file = readProductFile(
      csv(
        `﻿${HEADER}`,
        '12,simple,HOODIE-1,,Hoodie,1,Warm,"Line one.\\nLine two.",1,5,"24,99","29,99","Clothing > Hoodies, Clothing","https://shop.example/a.jpg, https://shop.example/b.jpg"',
        '13,"simple, virtual",GIFT-1,,"Gift card",1,"Any occasion",,1,,,"1299,00",,'
      )
    );
    expect(file.errors).toEqual([]);
    expect(file.products).toEqual([
      {
        name: 'Hoodie',
        sku: 'HOODIE-1',
        base_price: 29.99,
        description: 'Line one.\nLine two.',
        category: 'Clothing > Hoodies',
        image_url: 'https://shop.example/a.jpg',
      },
      // "Type" is WooCommerce's kind of product: it was imported as the category "simple"
      { name: 'Gift card', sku: 'GIFT-1', base_price: 1299, description: 'Any occasion', category: undefined, image_url: undefined },
    ]);
    expect(file.ignoredColumns).toContain('Type');
    expect(file.ignoredColumns).toContain('Sale price');
  });

  it('keeps a comma inside a category', () => {
    expect(only(csv(HEADER, '1,simple,,,Rake,1,,,1,,,10,"Home\\, Garden, Tools",')).category).toBe('Home, Garden');
  });

  // It was cut at the comma: "https://shop.example/w_9\" (BUG-675).
  it('keeps a comma inside the address of a picture', () => {
    const images = 'https://shop.example/w_9\\,h_9/a.jpg, https://shop.example/b.jpg';
    expect(only(csv(HEADER, `1,simple,,,Rake,1,,,1,,,10,,"${images}"`)).image_url).toBe('https://shop.example/w_9,h_9/a.jpg');
  });

  it('names a variable product, whose price is in its variations', () => {
    const file = readProductFile(
      csv(HEADER, '1,variable,,,Hoodie,1,,,1,,,,Clothing,', '2,variation,H-B,,"Hoodie - Blue",1,,,1,,,"45",Clothing,')
    );
    expect(file.errors).toEqual(['Row 2: No price for "Hoodie"']);
    expect(file.products.map(({ name, base_price }) => [name, base_price])).toEqual([['Hoodie - Blue', 45]]);
  });
});

describe("a merchant's own list", () => {
  it.each([
    ['separated by ";"', 'name;price;sku\nSofa;1.299,00;S-1'],
    ['separated by tabs', 'name\tprice\tsku\nSofa\t1.299,00\tS-1'],
    ['with quoted cells', 'name,price,sku\n"Sofa","1.299,00","S-1"'],
    ['with Windows line ends', 'name;price;sku\r\nSofa;1.299,00 €;S-1\r\n'],
    ['with old Mac line ends', 'name;price;sku\rSofa;1.299,00;S-1\r'],
    ['with spaces around its cells', ' Name , Price , SKU \n Sofa , "1,299.00" , S-1 '],
  ])('%s', (_label, text) => {
    expect(only(text)).toMatchObject({ name: 'Sofa', base_price: 1299, sku: 'S-1' });
  });

  it('keeps a quotation mark inside a cell', () => {
    expect(only('name,price\n5" pipe,4.50').name).toBe('5" pipe');
    expect(only('name,price\n"5"" pipe",4.50').name).toBe('5" pipe');
  });

  it.each([
    ['1,299', 1299],
    ['29,9', 29.9],
    ['$1,299.99', 1299.99],
    ['1 299,00 kr', 1299],
  ])('reads the price %j as %d', (text, price) => {
    expect(only(`name,price\nSofa,"${text}"`).base_price).toBe(price);
  });

  it('says which row is left out and why, with the row number of a spreadsheet', () => {
    const file = readProductFile(
      csv(
        'name,price,sku',
        'Chair,49.99,C-1',
        '',
        'Sofa,call us,S-1',
        'Lamp,1.299,L-1',
        'Table,,T-1',
        'Free gift,0,F-1',
        ',12.00,X-1',
        'Rug,-5,R-1',
        `${'x'.repeat(256)},5,Y-1`,
        `Desk,5,${'1'.repeat(101)}`,
        'Villa,250000000,V-1'
      )
    );
    expect(file.products.map((product) => product.name)).toEqual(['Chair']);
    expect(file.errors).toEqual([
      'Row 4: Invalid price "call us" for "Sofa"',
      'Row 5: The price "1.299" of "Lamp" can be read in two ways. Write it with two decimals, or without the point',
      'Row 6: No price for "Table"',
      'Row 7: Invalid price "0" for "Free gift"',
      'Row 8: Missing product name',
      'Row 9: Invalid price "-5" for "Rug"',
      `Row 10: The name "${'x'.repeat(40)}..." is longer than 255 characters`,
      'Row 11: The SKU of "Desk" is longer than 100 characters',
      'Row 12: Invalid price "250000000" for "Villa"',
    ]);
  });

  // Counted as the server counts, in bytes of its answer: an emoji is four (BUG-675).
  it.each([
    ['letters', 'x', 1],
    ['emoji', '\u{1F600}', 4],
  ])('leaves out a row whose description or image address is too long to store, in %s', (_what, character, size) => {
    const description = character.repeat(100_000 / size);
    const address = character.repeat(8_000 / size);
    const file = readProductFile(
      csv('name,price,description,image_url', `Sofa,5,${description},${address}`, `Lamp,5,${description}x,`, `Rug,5,,${address}x`)
    );
    expect(file.products).toMatchObject([{ name: 'Sofa', description, image_url: address }]);
    expect(file.errors).toEqual([
      'Row 3: The description of "Lamp" can have at most 100,000 characters. Accented letters, other alphabets, emoji, quotation marks and line breaks count as more than one.',
      'Row 4: The image address of "Rug" can have at most 8,000 characters. Use a link to one picture, not the picture itself.',
    ]);
  });

  it('keeps the last part of a category too long to store', () => {
    const path = `${'Home & Garden > '.repeat(8)}Kitchen Utensil Sets`;
    expect(path.length).toBeGreaterThan(100);
    expect(only(`name,price,category\nWhisk,5,${path}`).category).toBe('Kitchen Utensil Sets');
  });

  it.each([
    ['sku,price\nS-1,5', 'name'],
    ['name,sku\nSofa,S-1', 'price'],
    ['Artikelnummer;Name;"Regulärer Preis"\nS-1;Sofa;29,99', 'price'],
    ['', 'name'],
  ])('%j: says which column is missing instead of an error for each row', (text, missing) => {
    const file = readProductFile(text);
    expect(file.products).toEqual([]);
    expect(file.errors).toEqual([]);
    expect(file.notes).toEqual([
      `The file has no "${missing}" column. Rename the one that holds your products' ${missing}s to "${missing}" and choose the file again.`,
    ]);
  });

  it('leaves out what follows a quotation mark that is never closed, and says so', () => {
    const file = readProductFile('name,price\nChair,49.99\n"Sofa,99.99\nLamp,19.99');
    expect(file.products.map((product) => product.name)).toEqual(['Chair']);
    expect(file.notes).toEqual(['A quotation mark (") in row 3 is never closed: that row and what follows it are left out.']);
  });

  it('takes as many products as one import does, and says how many are left', () => {
    const rows = Array.from({ length: MAX_PRODUCTS + 5 }, (_, i) => `Product ${i},5`);
    const file = readProductFile(csv('name,price', ...rows));
    expect(file.products).toHaveLength(MAX_PRODUCTS);
    expect(file.products.at(-1)?.name).toBe('Product 999');
    expect(file.notes).toEqual([
      'An import takes 1000 products at most. The last 5 of this file are left out: import them from a second file.',
    ]);
  });
});

describe('the cost of a product', () => {
  const costs = (text: string) => readProductFile(text).products.map((product) => product.cost);

  it.each(['cost', 'Cost per item', 'Cost price', 'Unit cost', 'Cost of goods'])('is read from the column "%s"', (header) => {
    const file = readProductFile(csv(`Name;Price;${header}`, 'Chair;49,99;"12,50 €"', 'Lamp;19,99;'));
    expect(file.products.map((product) => product.cost)).toEqual([12.5, undefined]);
    expect([file.errors, file.notes, file.ignoredColumns]).toEqual([[], [], []]);
  });

  it('is that of the first variant, as the price is', () => {
    expect(costs(csv('Handle,Title,Variant Price,Cost per item', 'tee,Tee,29.99,11.00', 'tee,,31.99,12.00'))).toEqual([11]);
  });

  it('can be 0, which is none', () => {
    expect(costs(csv('name,price,cost', 'Chair,49.99,0.00'))).toEqual([0]);
  });

  it.each(['n/a', '-5.00', '1.299', '100000000'])('of "%s" is left out and named, not the product', (cost) => {
    const file = readProductFile(csv('name,price,cost', 'Chair,49.99,20.00', `Lamp,19.99,${cost}`));
    expect(file.products).toMatchObject([{ name: 'Chair', cost: 20 }, { name: 'Lamp', base_price: 19.99 }]);
    expect(file.products[1].cost).toBeUndefined();
    expect(file.errors).toEqual([]);
    expect(file.notes).toEqual([
      'The cost in row 3 cannot be read. The product is imported without a cost: you can enter it afterwards.',
    ]);
  });

  it('names the first rows of many that cannot be read', () => {
    const rows = Array.from({ length: 7 }, (_, index) => `Product ${index},9.99,?`);
    expect(readProductFile(csv('name,price,cost', ...rows)).notes).toEqual([
      'The cost in rows 2, 3, 4, 5, 6 and 2 more cannot be read. The products are imported without a cost: you can enter it afterwards.',
    ]);
  });
});

describe('parseCsv', () => {
  it('reads a line break inside quotes as part of the cell', () => {
    expect(parseCsv('a,b\n"one\ntwo",2').records).toEqual([
      ['a', 'b'],
      ['one\ntwo', '2'],
    ]);
  });

  it('does not take the commas of a quoted name for separators', () => {
    expect(parseCsv('"GTIN, UPC, EAN, or ISBN";Name\n1;2').records).toEqual([
      ['GTIN, UPC, EAN, or ISBN', 'Name'],
      ['1', '2'],
    ]);
  });
});

describe('decodeCsv', () => {
  afterEach(() => vi.restoreAllMocks());

  it('reads UTF-8, with or without a byte order mark', () => {
    const bytes = new TextEncoder().encode('﻿name;price\nGröße;29,99 €');
    expect(decodeCsv(bytes.buffer as ArrayBuffer)).toBe('name;price\nGröße;29,99 €');
  });

  it("reads Excel's Windows-1252", () => {
    const bytes = Uint8Array.from('name;price\nGröße;29,99 \u0080', (char) => char.charCodeAt(0));
    expect(decodeCsv(bytes.buffer as ArrayBuffer)).toBe('name;price\nGröße;29,99 €');
  });

  // Every byte from 0x80 to 0x9F, as Python's codec cp1252 reads them; it refuses the five "?".
  const AT_0X80 = '€?‚ƒ„…†‡ˆ‰Š‹Œ?Ž??‘’“”•–—˜™š›œ?žŸ';

  it.each([
    ["this Node's own decoder", undefined],
    ['a decoder that reads Windows-1252 as Latin-1, as Node 20.20 does', 'latin1'],
  ])('reads every character of Windows-1252 with %s', (_label, wrongly) => {
    if (wrongly) {
      const own = TextDecoder.prototype.decode;
      vi.spyOn(TextDecoder.prototype, 'decode').mockImplementation(function (this: TextDecoder, bytes) {
        if (this.encoding !== 'windows-1252') return own.call(this, bytes);
        return String.fromCharCode(...new Uint8Array(bytes as ArrayBuffer));
      });
    }

    const text = decodeCsv(Uint8Array.from({ length: 128 }, (_, index) => 0x80 + index).buffer as ArrayBuffer);

    expect(text).toHaveLength(128);
    Array.from(AT_0X80).forEach((character, index) => {
      expect(text[index]).toBe(character === '?' ? String.fromCharCode(0x80 + index) : character);
    });
    expect(text.slice(32)).toBe(String.fromCharCode(...Array.from({ length: 96 }, (_, index) => 0xa0 + index)));
  });
});

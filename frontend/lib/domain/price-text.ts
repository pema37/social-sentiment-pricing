// frontend/lib/domain/price-text.ts
//
// Reads a price as a person or a store's export writes it: "$1,234.56", "29,99 €", "1.299,00 €",
// "1 299,00 kr", "CHF 1'299.00". The rules are those of backend/services/price_text.py.
//
// Which separator is the decimal one:
//   - of two kinds, the last: "1,299.00", "1.299,00", "1 299,00";
//   - never one that comes twice: "1.299.000";
//   - a single "," or ".", unless it can stand between thousands (one to three digits before it,
//     not starting with 0, and exactly three after): "29,99" has decimals, "1,299" and "1.299" are 1299.

// A number with more digits is not a price.
const MAX_DIGITS = 32;

const SIGN = '[$€£¥₹₩₽₺₫₴₪฿₱₦₡₲₸]?';
// A currency beside the number: its sign, up to three letters, or both ("US $29.90", "S/ 29.90").
const CURRENCY = `(?:(?:\\p{L}{1,3}\\.?|euros?|dollars?|S/\\.?)\\s?)?${SIGN}`;
// What stands between thousands besides "." and ",": spaces, among them the no-break ones, and "'".
const MARKS = " \\u00a0\\u2009\\u202f'\\u2019";
const NUMBER = `\\d{1,3}(?:[${MARKS}]\\d{3})+(?:[.,]\\d+)?|\\d+(?:[.,]\\d+)*`;
const PRICE = new RegExp(`^${CURRENCY}\\s?(${NUMBER})\\s?${SIGN}\\s?${CURRENCY}$`, 'iu');
// Digits, or groups of three with one kind of mark between them; with "," also as in India ("1,29,999").
const WHOLE = new RegExp(`^(?:\\d+|\\d{1,3}(?:([.${MARKS}])\\d{3})(?:\\1\\d{3})*|\\d{1,3}(?:,\\d{2,3})*,\\d{3})$`, 'u');

/** The price in a text that holds nothing else but its currency, or null. */
export function readPrice(text: string): number | null {
  const number = PRICE.exec(text.trim())?.[1];
  if (number === undefined || number.replace(/\D/g, '').length > MAX_DIGITS) return null;

  const separators = number.replace(/\d/g, '');
  const last = separators.slice(-1);
  let whole = number;
  let decimals = '0';
  if ((last === '.' || last === ',') && separators.indexOf(last) === separators.length - 1) {
    const at = number.lastIndexOf(last);
    const betweenThousands =
      separators.length === 1 && at <= 3 && number[0] !== '0' && number.length - at === 4;
    if (!betweenThousands) {
      whole = number.slice(0, at);
      decimals = number.slice(at + 1);
    }
  }
  return WHOLE.test(whole) ? Number(`${whole.replace(/\D/g, '')}.${decimals}`) : null;
}

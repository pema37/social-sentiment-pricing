// frontend/lib/domain/field-limits.ts
//
// How long the texts of a product and of a pricing rule can be. The API counts the bytes a text takes in
// its answers, JSON in UTF-8 (backend/core/text_limits.py, BUG-675). The forms and the CSV import count
// the same, and say what is too long before they send it.

/** A product's description. */
export const MAX_DESCRIPTION = 100_000;
/** The address of its picture. */
export const MAX_IMAGE_URL = 8_000;

const SOME_COUNT_MORE =
  'Accented letters, other alphabets, emoji, quotation marks and line breaks count as more than one.';
/** An address is that long when it holds the picture itself ("data:image/png;base64,..."), or many addresses. */
export const ONE_LINK = 'Use a link to one picture, not the picture itself.';

const encoder = new TextEncoder();

/** Whether the texts take more than `limit` bytes together, without the quotation marks around them. */
export function takesMoreThan(limit: number, texts: string[]): boolean {
  const sum = (size: (text: string) => number) => texts.reduce((total, text) => total + size(text), 0);
  // A character takes one byte at least: texts far over the limit are known by their length.
  return sum((text) => text.length) > limit || sum((text) => encoder.encode(JSON.stringify(text)).length - 2) > limit;
}

/** What to tell the merchant, who counts characters. `what` is like "The description". */
export function tooLong(what: string, limit: number, advice = SOME_COUNT_MORE): string {
  return `${what} can have at most ${limit.toLocaleString('en-US')} characters. ${advice}`;
}

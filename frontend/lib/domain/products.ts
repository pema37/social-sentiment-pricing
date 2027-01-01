// frontend/lib/domain/products.ts
// Domain layer: Transforms between form data and API shapes
// Single place to fix when API changes - components don't know API details

import { z } from 'zod';
import type {
  Product,
  CreateProductRequest,
  ProductPlatformFilter,
  UpdateProductRequest,
} from '@/types/product';
import { MAX_DESCRIPTION, MAX_IMAGE_URL, ONE_LINK, takesMoreThan, tooLong } from './field-limits';


// ============================================
// ZOD SCHEMAS
// ============================================

/**
 * Required number from 0 to 1 (BUG-1122). An emptied field shows 0.1, the default that the form
 * names; without a number the API would keep the stored one, or give a new product 0.2.
 */
const requiredMultiplier = z.string().refine((val) => {
  const num = Number(normalizeDecimal(val));
  return num >= 0 && num <= 1;
}, { message: 'Enter a number from 0 to 1' });

/** The largest price the API stores (backend/schemas/product.py: MAX_PRICE). */
const MAX_PRICE = 99_999_999.99;

const notTooLarge = (val: string) => !(parseFloat(val) > MAX_PRICE);
const TOO_LARGE = { message: 'Must be at most 99,999,999.99' };

/**
 * Required positive decimal
 */
const requiredPositiveDecimal = z.string()
  .min(1, 'Required')
  .refine((val) => {
    let cleaned = val.trim();
    if (cleaned.startsWith('.')) cleaned = '0' + cleaned;
    const num = parseFloat(cleaned);
    return !isNaN(num) && num > 0;
  }, { message: 'Must be a positive number' })
  .refine(notTooLarge, TOO_LARGE);

/**
 * Optional decimal, 0 or more (empty allowed)
 */
const optionalPositiveDecimal = z.string().refine((val) => {
  if (val === '') return true;
  let cleaned = val.trim();
  if (cleaned.startsWith('.')) cleaned = '0' + cleaned;
  const num = parseFloat(cleaned);
  return !isNaN(num) && num >= 0;
}, { message: 'Must be a positive number' }).refine(notTooLarge, TOO_LARGE);

/**
 * Optional price limit: the API takes no limit of 0
 */
const optionalPriceLimit = optionalPositiveDecimal.refine((val) => parseFloat(val) !== 0, {
  message: 'Must be more than 0, or left empty',
});

/** What the API takes of keywords (backend/schemas/product.py). */
const MAX_KEYWORD_LENGTH = 255;
const MAX_KEYWORDS = 1_000;
const MAX_ALL_KEYWORDS = 50_000;

const keywordList = z.array(z.string())
  // Python counts an emoji as one character, .length as two.
  .refine((keywords) => keywords.every((keyword) => Array.from(keyword).length <= MAX_KEYWORD_LENGTH), {
    message: `A keyword can have at most ${MAX_KEYWORD_LENGTH} characters. Separate keywords with commas.`,
  })
  .refine((keywords) => keywords.length <= MAX_KEYWORDS, { message: 'A product can have at most 1,000 keywords.' })
  .refine((keywords) => !takesMoreThan(MAX_ALL_KEYWORDS, keywords), {
    message: tooLong('All keywords together', MAX_ALL_KEYWORDS),
  });

/**
 * Form data schema - validates the raw form input
 */
export const productFormSchema = z.object({
  name: z.string().trim().min(1, 'Product name is required'),
  sku: z.string(),
  description: z.string().refine((text) => !takesMoreThan(MAX_DESCRIPTION, [text.trim()]), {
    message: tooLong('The description', MAX_DESCRIPTION),
  }),
  category: z.string(),
  image_url: z.string().refine((url) => !takesMoreThan(MAX_IMAGE_URL, [url.trim()]), {
    message: tooLong('The image URL', MAX_IMAGE_URL, ONE_LINK),
  }),
  is_active: z.boolean(),
  base_price: requiredPositiveDecimal,
  cost: optionalPositiveDecimal,
  min_price: optionalPriceLimit,
  max_price: optionalPriceLimit,
  sentiment_multiplier: requiredMultiplier,
  auto_pricing_enabled: z.boolean(),
  keywords: keywordList,
}).superRefine((data, ctx) => {
  // Each path has both fields, first the one the message stands under: an edit that changes either is
  // checked (validateProductForm).

  // Validate min_price < max_price if both provided
  if (data.min_price && data.max_price) {
    const min = parseFloat(data.min_price);
    const max = parseFloat(data.max_price);
    if (!isNaN(min) && !isNaN(max) && min >= max) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Min price must be less than max price',
        path: ['min_price', 'max_price'],
      });
    }
  }
  
  // Validate base_price is within min/max range
  if (data.base_price) {
    const base = parseFloat(data.base_price);
    if (data.min_price) {
      const min = parseFloat(data.min_price);
      if (!isNaN(base) && !isNaN(min) && base < min) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: 'Base price cannot be below min price',
          path: ['base_price', 'min_price'],
        });
      }
    }
    if (data.max_price) {
      const max = parseFloat(data.max_price);
      if (!isNaN(base) && !isNaN(max) && base > max) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: 'Base price cannot exceed max price',
          path: ['base_price', 'max_price'],
        });
      }
    }
  }
});

// ============================================
// TYPES
// ============================================

/** Infer form data type from schema */
export type ProductFormData = z.input<typeof productFormSchema>;

export type ProductFormErrors = Partial<Record<keyof ProductFormData, string>>;

// ============================================
// DECIMAL HANDLING UTILITIES
// ============================================

/**
 * Normalize a string to a valid decimal string for the API
 */
export function normalizeDecimal(value: string | number | undefined | null): string | undefined {
  if (value === undefined || value === null || value === '') {
    return undefined;
  }

  if (typeof value === 'number') {
    if (isNaN(value)) return undefined;
    return value.toString();
  }

  let cleaned = value.toString().trim();
  if (cleaned.startsWith('.')) cleaned = '0' + cleaned;
  if (cleaned.startsWith('-.')) cleaned = '-0' + cleaned.substring(1);
  if (cleaned === '' || cleaned === '-') return undefined;

  const num = parseFloat(cleaned);
  return isNaN(num) ? undefined : cleaned;
}

/**
 * Convert API decimal (string | null) to form string
 */
export function decimalToFormString(value: string | number | null | undefined): string {
  if (value === null || value === undefined) return '';
  return value.toString();
}

// ============================================
// TRANSFORMATIONS: API → Form
// ============================================

/** Default form data for new products */
export const DEFAULT_PRODUCT_FORM: ProductFormData = {
  name: '',
  sku: '',
  description: '',
  category: '',
  image_url: '',
  is_active: true,
  base_price: '',
  cost: '',
  min_price: '',
  max_price: '',
  sentiment_multiplier: '0.1',
  auto_pricing_enabled: false,
  keywords: [],
};

/**
 * Transform API Product response to form data
 */
export function productToFormData(product: Partial<Product>): ProductFormData {
  return {
    name: product.name ?? '',
    sku: product.sku ?? '',
    description: product.description ?? '',
    category: product.category ?? '',
    image_url: product.image_url ?? '',
    is_active: product.is_active ?? true,
    base_price: decimalToFormString(product.base_price),
    cost: decimalToFormString(product.cost),
    min_price: decimalToFormString(product.min_price),
    max_price: decimalToFormString(product.max_price),
    sentiment_multiplier: decimalToFormString(product.sentiment_multiplier) || '0.1',
    auto_pricing_enabled: product.auto_pricing_enabled ?? false,
    keywords: product.keywords ?? [],
  };
}

// ============================================
// TRANSFORMATIONS: Form → API
// ============================================

/**
 * Transform form data to CreateProductRequest
 */
export function formDataToCreateRequest(form: ProductFormData): CreateProductRequest {
  const payload: CreateProductRequest = {
    name: form.name.trim(),
    base_price: normalizeDecimal(form.base_price) ?? '0',
    is_active: form.is_active,
    auto_pricing_enabled: form.auto_pricing_enabled,
    keywords: form.keywords,
  };

  // Optional fields - only include if provided
  if (form.sku.trim()) payload.sku = form.sku.trim();
  if (form.description.trim()) payload.description = form.description.trim();
  if (form.category.trim()) payload.category = form.category.trim();
  if (form.image_url.trim()) payload.image_url = form.image_url.trim();
  
  const cost = normalizeDecimal(form.cost);
  if (cost !== undefined) payload.cost = cost;
  
  const minPrice = normalizeDecimal(form.min_price);
  if (minPrice !== undefined) payload.min_price = minPrice;
  
  const maxPrice = normalizeDecimal(form.max_price);
  if (maxPrice !== undefined) payload.max_price = maxPrice;
  
  const multiplier = normalizeDecimal(form.sentiment_multiplier);
  if (multiplier !== undefined) payload.sentiment_multiplier = multiplier;

  return payload;
}

/**
 * Transform form data to UpdateProductRequest
 */
export function formDataToUpdateRequest(form: ProductFormData): UpdateProductRequest {
  return {
    name: form.name.trim(),
    sku: form.sku.trim() || null,
    description: form.description.trim() || null,
    category: form.category.trim() || null,
    image_url: form.image_url.trim() || null,
    is_active: form.is_active,
    base_price: normalizeDecimal(form.base_price) ?? null,
    cost: normalizeDecimal(form.cost) ?? null,
    min_price: normalizeDecimal(form.min_price) ?? null,
    max_price: normalizeDecimal(form.max_price) ?? null,
    sentiment_multiplier: normalizeDecimal(form.sentiment_multiplier),
    auto_pricing_enabled: form.auto_pricing_enabled,
    keywords: form.keywords,
  };
}

// ============================================
// VALIDATION
// ============================================

/**
 * Validate form data using Zod schema
 * Returns errors object compatible with form state. Of an edit only the errors of the `changed` fields.
 */
export function validateProductForm(form: ProductFormData, changed?: (keyof ProductFormData)[]): ProductFormErrors {
  const result = productFormSchema.safeParse(form);
  
  if (result.success) {
    return {};
  }

  const errors: ProductFormErrors = {};
  for (const issue of result.error.issues) {
    if (changed && !issue.path.some((field) => changed.includes(field as keyof ProductFormData))) continue;
    const path = issue.path[0] as keyof ProductFormData;
    if (path && !errors[path]) {
      errors[path] = issue.message;
    }
  }
  
  return errors;
}

/**
 * Validate and transform for create - one step
 */
export function validateAndCreate(form: ProductFormData): 
  | { success: true; data: CreateProductRequest }
  | { success: false; errors: ProductFormErrors } {
  
  const validation = productFormSchema.safeParse(form);
  
  if (!validation.success) {
    const errors: ProductFormErrors = {};
    for (const issue of validation.error.issues) {
      const path = issue.path[0] as keyof ProductFormData;
      if (path && !errors[path]) {
        errors[path] = issue.message;
      }
    }
    return { success: false, errors };
  }
  
  return { success: true, data: formDataToCreateRequest(form) };
}

/**
 * Validate and transform for update - one step. Only what differs from the form as the product filled it
 * (`opened`) is checked and sent: a text stored before the API had a limit for it stays as it is, and does
 * not keep the merchant from changing the price (BUG-675).
 *
 * sentBefore: the fields that earlier saves of the form sent. A save that failed can be stored (its answer
 * was lost), so they are sent again, also where the merchant put back what was loaded.
 */
export function validateAndUpdate(form: ProductFormData, opened: ProductFormData, sentBefore: string[] = []):
  | { success: true; data: UpdateProductRequest }
  | { success: false; errors: ProductFormErrors } {

  const changed = (Object.keys(form) as (keyof ProductFormData)[]).filter(
    (field) => sentBefore.includes(field) || JSON.stringify(form[field]) !== JSON.stringify(opened[field])
  );

  const errors = validateProductForm(form, changed);
  if (Object.keys(errors).length > 0) {
    return { success: false, errors };
  }

  const request = formDataToUpdateRequest(form);
  return { success: true, data: Object.fromEntries(changed.map((field) => [field, request[field]])) as UpdateProductRequest };
}

// ============================================
// PRODUCTS LIST
// ============================================

/** What the products list says when it is empty: what to change, or how to begin. */
export function productsEmptyMessage(search: string, platform: ProductPlatformFilter | 'all'): string {
  if (search) {
    return platform === 'all' ? 'Try a different search term' : 'Try a different search term or platform';
  }
  switch (platform) {
    case 'all':
      return 'Add your first product to get started';
    case 'unlinked':
      return 'You have no unlinked products';
    case 'shopify':
      return 'You have no products linked to a Shopify store';
    case 'woocommerce':
      return 'You have no products linked to a WooCommerce store';
  }
}

// Product domain types
// AUTO-SYNCED with backend via openapi-typescript
// Last synced: 2026-01-08
// Source: components["schemas"]["ProductCreate"], ProductRead, ProductUpdate

import type { IntegrationStatus } from './integration';

// ============================================
// PRODUCT TYPES - Matches backend exactly
// ============================================

/**
 * Product response from GET endpoints
 * Matches: components["schemas"]["ProductRead"]
 */
export interface Product {
  id: string;
  user_id: string;
  name: string;
  sku?: string;
  description?: string;
  category?: string;
  image_url?: string;
  is_active: boolean;
  base_price: number;
  current_price: number;
  /** Of its prices, ISO 4217; null while none of your stores has said it. */
  currency?: string | null;
  cost?: number;
  min_price?: number;
  max_price?: number;
  sentiment_multiplier: number;
  auto_pricing_enabled: boolean;
  keywords: string[];
  created_at: string;
  updated_at: string;
  // FIX BUG-005: Platform connection badges
  // The product's store links, as every answer with a product tells them (a new product has none).
  // Whether the store owns the price: priceComesFromStore (lib/domain/product-store-link.ts).
  platforms_linked?: Array<{
    platform: string;
    store_url?: string;
    external_price?: number;
    sync_enabled: boolean;
    // The store's state. A store the merchant disconnected keeps its links, sync_enabled included.
    integration_status?: IntegrationStatus | null;
  }>;
}

/**
 * Create product request
 * Matches: components["schemas"]["ProductCreate"]
 * 
 * Note: Decimal fields accept number | string for flexibility
 * Backend Pydantic will coerce to Decimal
 */
export interface CreateProductRequest {
  name: string;
  sku?: string | null;
  description?: string | null;
  base_price: number | string;  // Required - accepts both
  category?: string | null;
  image_url?: string | null;
  is_active?: boolean;          // Default: true
  cost?: number | string | null;
  min_price?: number | string | null;
  max_price?: number | string | null;
  sentiment_multiplier?: number | string; // Default: 0.2
  auto_pricing_enabled?: boolean;         // Default: false
  keywords?: string[];                    // Default: []
}

/**
 * Update product request
 * Matches: components["schemas"]["ProductUpdate"]
 * All fields optional for PATCH semantics
 */
export interface UpdateProductRequest {
  name?: string | null;
  sku?: string | null;
  description?: string | null;
  base_price?: number | string | null;
  current_price?: number | string | null;
  category?: string | null;
  image_url?: string | null;
  is_active?: boolean | null;
  cost?: number | string | null;
  min_price?: number | string | null;
  max_price?: number | string | null;
  sentiment_multiplier?: number | string | null;
  auto_pricing_enabled?: boolean | null;
  keywords?: string[] | null;
}

// ============================================
// PAGINATED RESPONSE
// ============================================

/**
 * Paginated products response
 * Matches: components["schemas"]["PaginatedResponse_ProductRead_"]
 */

export interface PaginatedProducts {
  items: Product[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

/**
 * A store platform the list can be narrowed to: products with a link to a store of it, whatever
 * the store's state. 'unlinked': products linked to no store, or to disconnected ones only.
 */
export type ProductPlatformFilter = 'shopify' | 'woocommerce' | 'unlinked';

/** What the list can be ordered by. */
export type ProductSortField = 'name' | 'category' | 'base_price' | 'current_price' | 'status';

/** The parameters of GET /api/v1/products. They hold for the whole list, not for one page of it. */
export type ProductListParams = {
  page?: number;
  page_size?: number;
  search?: string;
  platform?: ProductPlatformFilter;
  /** The newest products first without it. */
  sort_by?: ProductSortField;
  sort_order?: 'asc' | 'desc';
};

// ============================================
// PRICE SUGGESTION
// ============================================

/**
 * The pricing engine's price suggestion: GET /products/{id}/price-suggestion.
 * With use_ai=true (not the default) the backend puts a model's explanation in `reasoning`
 * and sets factors.ai_powered.
 */
export interface PriceSuggestion {
  product_id: string;
  current_price: number;
  suggested_price: number;
  change_percent: number;
  reasoning: string;
  confidence: number;
  factors: {
    /** What the price comes from. */
    data_source?: 'sentiment_and_competitor' | 'competitor_only' | 'sentiment_only' | 'none';
    /** Said when there is neither sentiment nor a competitor's price. */
    warning?: string;
    sentiment_score: number | null;
    /** The average of the linked competitors' prices, as text ("19.99"); missing without one. */
    competitor_avg_price?: number | string | null;
    mention_volume?: number;
    trend?: string;
    ai_key_factors?: string[];
    ai_powered?: boolean;
  };
}

// ============================================
// PRICE HISTORY
// ============================================

/**
 * One change of a product's price: GET /products/{id}/price-history sends a list of these,
 * newest first (backend api/v1/routes/products.py PriceHistoryEntry).
 * Matches: components["schemas"]["PriceHistoryEntry"]. Decimals arrive as text ("29.99").
 * Until 2026-12-21 this type named `price` and `source`, which the route has never sent.
 */
export interface PriceHistoryEntry {
  id: string;
  product_id: string;
  old_price: string;
  new_price: string;
  change_percent: string;
  /** Why the price changed: backend ChangeReason, e.g. "manual", "recommendation_applied", "sync". */
  change_reason: string;
  /** The recommendation whose price this is, if any. */
  recommendation_id: string | null;
  revenue_before: string | null;
  revenue_after: string | null;
  revenue_impact: string | null;
  created_at: string;
}

// ============================================
// PRODUCT SUMMARY (Dashboard)
// ============================================

/**
 * Product summary for dashboard cards
 * Matches: components["schemas"]["ProductSummary"]
 */
export interface ProductSummary {
  id: string;
  name: string;
  sku?: string | null;
  current_price: string;
  base_price: string;
  /** Of its prices, ISO 4217; null while none of your stores has said it. */
  currency?: string | null;
  price_change_percent: number;
  sentiment_score?: number | null;
  mention_count_24h: number;        // Default: 0
  has_pending_recommendation: boolean; // Default: false
  auto_pricing_enabled: boolean;    // Default: false
}



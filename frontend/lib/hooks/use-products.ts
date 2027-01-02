'use client';

// lib/hooks/use-products.ts

import { useState } from 'react';
import { keepPreviousData, useQueries, useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { productsApi } from '@/lib/api';
import { allPages } from '@/lib/api/all-pages';
import { toast } from '@/lib/hooks/use-toast';
import { alertKeys, integrationKeys, pricingKeys, productKeys, trendAnalysisKeys } from '@/lib/api/query-keys';
import { formatCurrency } from '@/lib/utils';
import type { 
  Product,
  CreateProductRequest, 
  UpdateProductRequest,
  PaginatedProducts,
  ProductListParams,
} from '@/types';
import type { ImportProductRow, ImportProductsResponse } from '@/lib/api/products';
import type { TrendAnalysisResponse } from '@/types/trend-analysis';

// Re-export types for convenience
export type { Product, CreateProductRequest, UpdateProductRequest, PaginatedProducts };

// Legacy type aliases for backwards compatibility
export type ProductCreate = CreateProductRequest;
export type ProductUpdate = UpdateProductRequest;

// Re-export keys for backwards compatibility (other files may import from here)
export { productKeys };

// ─────────────────────────────────────────────────────────────────────────────
// Queries
// ─────────────────────────────────────────────────────────────────────────────

// Get paginated products, or with 'all' every one, by name: what a select or a map of names needs.
// With keepPrevious, the answer for the parameters before stays (isPlaceholderData) until the one
// for new parameters is there.
export function useProducts(params?: ProductListParams | 'all', { keepPrevious = false } = {}) {
  return useQuery({
    queryKey: productKeys.list(params),
    queryFn: () =>
      params === 'all'
        ? allPages((page) => productsApi.getAll({ ...page, sort_by: 'name', sort_order: 'asc' }))
        : productsApi.getAll(params),
    staleTime: 30 * 1000,
    placeholderData: keepPrevious ? keepPreviousData : undefined,
    retry: 2,
    retryDelay: (attemptIndex) => Math.min(1000 * 2 ** attemptIndex, 5000),
  });
}

// Get single product
export function useProduct(id: string | null) {
  return useQuery({
    queryKey: productKeys.detail(id || ''),
    queryFn: () => productsApi.getById(id!),
    enabled: !!id,
    staleTime: 30 * 1000,
  });
}

/**
 * A product, for the form that edits it.
 *
 * The form takes its values once, and a save sends what differs from them (BUG-675). So it opens with
 * the product as it is now, never with the copy that another screen has left in the cache: that one can
 * show auto-pricing off when it has been switched on in the list since, and a save would leave it on.
 *
 * Once it is open, a reload that fails leaves it so, and none starts by itself (staleTime): the form
 * would not take it. Without a connection it opens when that is back (isOffline).
 */
export function useProductToEdit(id: string) {
  const { data, dataUpdatedAt, error, fetchStatus, refetch } = useQuery({
    queryKey: productKeys.detail(id),
    queryFn: () => productsApi.getById(id),
    refetchOnMount: 'always',
    staleTime: Infinity,
  });
  const [copyFrom] = useState(dataUpdatedAt); // 0 when there is no copy
  const product = dataUpdatedAt === copyFrom ? undefined : data;

  return {
    product,
    isLoading: !product && fetchStatus !== 'idle',
    isOffline: !product && fetchStatus === 'paused',
    error,
    refetch,
  };
}

/** What a screen that only has a product's id shows for it. */
export interface ProductLabel {
  /** Undefined while it loads, and when it cannot be loaded. */
  name: string | undefined;
  sku: string | null | undefined;
  /** Its Auto-Pricing switch. */
  autoPricing: boolean | undefined;
  isLoading: boolean;
}

/**
 * The names of the products `ids`, by id: one request each (the API has no lookup by several ids),
 * in the cache useProduct reads.
 */
export function useProductLabels(ids: readonly string[]): Record<string, ProductLabel> {
  const unique = [...new Set(ids)];
  const products = useQueries({
    queries: unique.map((id) => ({
      queryKey: productKeys.detail(id),
      queryFn: () => productsApi.getById(id),
      staleTime: 5 * 60 * 1000,
    })),
  });
  return Object.fromEntries(
    products.map(({ data, isLoading }, index) => [
      unique[index],
      { name: data?.name, sku: data?.sku, autoPricing: data?.auto_pricing_enabled, isLoading },
    ])
  );
}

// Get the pricing engine's price suggestion for a product.
// Review B3 / C7 (2026-12-21): without AI by default, as on the backend. With useAi the route
// makes a model call and replaces the engine's reasoning (which cites the competitor prices)
// with the model's text; only a caller that asks for the AI explanation passes true.
export function usePriceSuggestion(id: string | null, useAi: boolean = false) {
  return useQuery({
    queryKey: [...productKeys.priceSuggestion(id || ''), useAi],
    queryFn: () => productsApi.getSuggestion(id!, useAi),
    enabled: !!id,
    staleTime: 5 * 60 * 1000,
  });
}

// Get price history for a product
export function usePriceHistory(id: string | null, params?: { days?: number; limit?: number }) {
  return useQuery({
    queryKey: productKeys.priceHistory(id || '', params),
    queryFn: () => productsApi.getPriceHistory(id!, params),
    enabled: !!id,
    staleTime: 60 * 1000,
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// Mutations
// ─────────────────────────────────────────────────────────────────────────────

// Create product
export function useCreateProduct() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: CreateProductRequest) => productsApi.create(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: productKeys.all });
      toast.success({ title: 'Product created', message: 'Product has been created successfully' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to create product', message: error.message });
    },
  });
}

// Update product
export function useUpdateProduct() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: UpdateProductRequest }) =>
      productsApi.update(id, data),
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: productKeys.detail(variables.id) });
      // The edit form changes what the price suggestion is worked out from (base, min and max
      // price, sentiment multiplier), and the suggestion is cached for 5 minutes: without this
      // the product page could still offer a price outside the new limits.
      queryClient.invalidateQueries({ queryKey: productKeys.priceSuggestion(variables.id) });
      queryClient.invalidateQueries({ queryKey: productKeys.lists() });
      toast.success({ title: 'Product updated', message: 'Product details have been saved' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to update product', message: error.message });
    },
  });
}

// Delete product
export function useDeleteProduct() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) => productsApi.delete(id),
    
    onMutate: async (deletedId: string) => {
      await queryClient.cancelQueries({ queryKey: productKeys.all });
      
      const previousData = queryClient.getQueriesData({ queryKey: productKeys.all });
      
      queryClient.setQueriesData(
        { queryKey: productKeys.all },
        (old: PaginatedProducts | Product[] | undefined) => {
          if (!old) return old;
          
          if ('items' in old && Array.isArray(old.items)) {
            return {
              ...old,
              items: old.items.filter((p: Product) => p.id !== deletedId),
              total: Math.max(0, old.total - 1),
            };
          }
          
          if (Array.isArray(old)) {
            return old.filter((p: Product) => p.id !== deletedId);
          }
          
          return old;
        }
      );
      
      queryClient.removeQueries({ queryKey: productKeys.detail(deletedId) });
      
      return { previousData };
    },
    
    onSuccess: (_answer, deletedId: string) => {
      toast.success({ title: 'Product deleted', message: 'Product has been removed' });
      // Gone with it: its links, its recommendations, and the rules that applied to nothing else.
      queryClient.invalidateQueries({ queryKey: integrationKeys.allLinkedProducts() });
      queryClient.invalidateQueries({ queryKey: pricingKeys.all });
      // Alerts for chosen products lose it, and one for nothing else is switched off.
      queryClient.invalidateQueries({ queryKey: alertKeys.configurations() });
      // The last trend analysis is kept and never read again (useLastTrendAnalysis): its price for the product goes.
      queryClient.setQueriesData<TrendAnalysisResponse>({ queryKey: trendAnalysisKeys.lastAnalyses() }, (kept) =>
        kept && { ...kept, opportunities: kept.opportunities.filter((found) => found.product_id !== deletedId) }
      );
      
      setTimeout(() => {
        queryClient.invalidateQueries({ 
          queryKey: productKeys.all,
          refetchType: 'active',
        });
      }, 500);
    },
    
    onError: (error: Error, deletedId: string, context) => {
      if (context?.previousData) {
        context.previousData.forEach(([queryKey, data]) => {
          queryClient.setQueryData(queryKey, data);
        });
      }
      toast.error({ title: 'Failed to delete product', message: error.message });
    },
  });
}

// Toggle auto-pricing for a product
export function useToggleAutoPricing() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      productsApi.update(id, { auto_pricing_enabled: enabled }),
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: productKeys.detail(variables.id) });
      queryClient.invalidateQueries({ queryKey: productKeys.lists() });
      toast.success({
        title: variables.enabled ? 'Auto-pricing enabled' : 'Auto-pricing disabled',
        message: `Auto-pricing has been ${variables.enabled ? 'enabled' : 'disabled'} for this product`,
      });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to update auto-pricing', message: error.message });
    },
  });
}

// Apply price suggestion
export function useApplyPriceSuggestion() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, price }: { id: string; price: number; currency: string | null | undefined }) => {
      if (price == null || isNaN(price)) {
        return Promise.reject(new Error('Invalid price value'));
      }
      return productsApi.update(id, { current_price: price });
    },
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: productKeys.detail(variables.id) });
      queryClient.invalidateQueries({ queryKey: productKeys.priceSuggestion(variables.id) });
      queryClient.invalidateQueries({ queryKey: productKeys.lists() });
      // FIXED (2026-12-11, audit-v-1): the applied price is a new row of the price history.
      // By prefix: productKeys.priceHistory(id) ends in `undefined` (no params), which does not
      // match the Price History card's key (params { limit: 10 }).
      queryClient.invalidateQueries({ queryKey: productKeys.priceHistoryAll(variables.id) });
      toast.success({ 
        title: 'Price updated', 
        message: `Price has been updated to ${formatCurrency(variables.price, variables.currency)}`,
      });
    },
    // The backend's message (lib/api/client.ts), e.g. the 409 for a product whose price comes
    // from its store: "This product's price comes from your store. Change the price in your
    // store; ...".
    onError: (error: Error) => {
      toast.error({ title: 'Failed to apply price', message: error.message });
    },
  });
}

// Bulk update auto-pricing
export function useBulkUpdatePricing() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ productIds, enabled }: { productIds: string[]; enabled: boolean }) =>
      productsApi.bulkUpdatePricing(productIds, enabled),
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: productKeys.all });
      toast.success({
        title: 'Bulk update complete',
        message: `Auto-pricing ${variables.enabled ? 'enabled' : 'disabled'} for ${variables.productIds.length} products`,
      });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to update products', message: error.message });
    },
  });
}

// Import products from CSV
export function useImportProducts() {
  const queryClient = useQueryClient();

  return useMutation<ImportProductsResponse, Error, { products: ImportProductRow[] }>({
    mutationFn: (data) => productsApi.import(data),
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: productKeys.all });
      
      if (result.failed > 0) {
        toast.warning({
          title: 'Import completed with errors',
          message: `${result.created} products imported, ${result.failed} failed`,
        });
      } else {
        toast.success({
          title: 'Import successful',
          message: `${result.created} products have been imported`,
        });
      }
    },
    onError: (error: Error) => {
      toast.error({ title: 'Import failed', message: error.message });
    },
  });
}



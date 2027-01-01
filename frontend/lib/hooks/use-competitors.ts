'use client';

// Competitor hooks
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { competitorsApi } from '@/lib/api';
import { allPages } from '@/lib/api/all-pages';
import { toast } from '@/lib/hooks/use-toast';
import { competitorKeys, productKeys } from '@/lib/api/query-keys';
import type { 
  CreateCompetitorRequest, 
  UpdateCompetitorRequest,
  CreateCompetitorProductRequest,
  UpdateCompetitorProductRequest,
} from '@/types';

// Re-export keys for backwards compatibility
export { competitorKeys };

// ============== Competitor Hooks ==============

// Get paginated competitors
// Every competitor with 'all' (BUG-658), else one page of them.
export function useCompetitors(params?: { page?: number; page_size?: number; is_active?: boolean } | 'all') {
  return useQuery({
    queryKey: competitorKeys.list(params),
    queryFn: () => (params === 'all' ? allPages((page) => competitorsApi.getAll(page)) : competitorsApi.getAll(params)),
    staleTime: 30 * 1000,
  });
}

// Get single competitor
export function useCompetitor(id: string | null) {
  return useQuery({
    queryKey: competitorKeys.detail(id || ''),
    queryFn: () => competitorsApi.getById(id!),
    enabled: !!id,
    staleTime: 30 * 1000,
  });
}

// Create competitor
export function useCreateCompetitor() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: CreateCompetitorRequest) => competitorsApi.create(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: competitorKeys.all });
      toast.success({ title: 'Competitor added', message: 'Competitor has been added successfully' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to add competitor', message: error.message });
    },
  });
}

// Update competitor
export function useUpdateCompetitor() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: UpdateCompetitorRequest }) =>
      competitorsApi.update(id, data),
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: competitorKeys.detail(variables.id) });
      queryClient.invalidateQueries({ queryKey: competitorKeys.lists() });
      toast.success({ title: 'Competitor updated', message: 'Competitor details have been updated' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to update competitor', message: error.message });
    },
  });
}

// Delete competitor
export function useDeleteCompetitor() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) => competitorsApi.delete(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: competitorKeys.all });
      queryClient.invalidateQueries({ queryKey: productKeys.all }); // price suggestions use its price
      toast.success({ title: 'Competitor deleted', message: 'Competitor has been removed' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to delete competitor', message: error.message });
    },
  });
}

// ============== Competitor Product Hooks ==============

// Get competitor products: all that match, the page that lists them has no pages (BUG-658).
export function useCompetitorProducts(params?: { 
  product_id?: string; 
  competitor_id?: string; 
  is_active?: boolean;
}) {
  return useQuery({
    queryKey: [...competitorKeys.products(params?.competitor_id), params] as const,
    queryFn: () => allPages((page) => competitorsApi.getProducts({ ...params, ...page })),
    staleTime: 30 * 1000,
    refetchOnMount: 'always', // It holds the prices of your own products, which change on other pages.
  });
}

// Get single competitor product with details
export function useCompetitorProduct(id: string | null) {
  return useQuery({
    queryKey: [...competitorKeys.all, 'product', id] as const,
    queryFn: () => competitorsApi.getProduct(id!),
    enabled: !!id,
    staleTime: 30 * 1000,
  });
}

// Create competitor product link
export function useCreateCompetitorProduct() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: CreateCompetitorProductRequest) => competitorsApi.createProduct(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: competitorKeys.all });
      queryClient.invalidateQueries({ queryKey: productKeys.all });
      toast.success({ title: 'Product linked', message: 'Competitor product has been linked' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to link product', message: error.message });
    },
  });
}

// Update competitor product
export function useUpdateCompetitorProduct() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: UpdateCompetitorProductRequest }) =>
      competitorsApi.updateProduct(id, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: competitorKeys.all });
      queryClient.invalidateQueries({ queryKey: productKeys.all }); // price suggestions use its price
      toast.success({ title: 'Product updated', message: 'Competitor product has been updated' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to update product', message: error.message });
    },
  });
}

// Delete competitor product
export function useDeleteCompetitorProduct() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) => competitorsApi.deleteProduct(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: competitorKeys.all });
      queryClient.invalidateQueries({ queryKey: productKeys.all }); // price suggestions use its price
      toast.success({ title: 'Product unlinked', message: 'Competitor product has been removed' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to unlink product', message: error.message });
    },
  });
}

// ============== Price History & Scraping Hooks ==============

// Get price history
export function useCompetitorPriceHistory(
  competitorProductId: string | null,
  params?: { days?: number }
) {
  return useQuery({
    queryKey: [...competitorKeys.all, 'price-history', competitorProductId, params] as const,
    queryFn: () => competitorsApi.getPriceHistory(competitorProductId!, params),
    enabled: !!competitorProductId,
    staleTime: 60 * 1000,
  });
}

// Trigger price scrape
export function useScrapeCompetitorPrice() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (competitorProductId: string) => competitorsApi.scrapePrice(competitorProductId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: competitorKeys.all });
      queryClient.invalidateQueries({ queryKey: productKeys.all }); // price suggestions use its price
      toast.success({ title: 'Price updated', message: 'Latest competitor price has been fetched' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to fetch price', message: error.message });
    },
  });
}

// ============== Analysis Hooks ==============

// Get price comparison for a product
export function usePriceComparison(productId: string | null) {
  return useQuery({
    queryKey: competitorKeys.analysis(productId || ''),
    queryFn: () => competitorsApi.comparePrices(productId!),
    enabled: !!productId,
    staleTime: 60 * 1000,
  });
}




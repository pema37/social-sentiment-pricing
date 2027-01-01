'use client';

// Pricing hooks
import { useCallback, useEffect, useState } from 'react';
import { hashKey, useQuery, useMutation, useQueryClient, type QueryClient, type QueryKey } from '@tanstack/react-query';
import { pricingApi } from '@/lib/api';
import { allPages } from '@/lib/api/all-pages';
import { ApprovalError } from '@/lib/api/pricing';
import { toast } from '@/lib/hooks/use-toast';
import { pricingKeys, productKeys } from '@/lib/api/query-keys';
import { pageIndexDecision } from '@/lib/domain/pagination';
import type {
  PricingRule,
  CreatePricingRuleRequest,
  UpdatePricingRuleRequest,
  PriceRecommendation,
  PaginatedRecommendations,
  RecommendationStatus,
  ApproveRecommendationRequest,
  RejectRecommendationRequest,
  PricingSettings,
  UpdatePricingSettingsRequest,
  PricingRecommendationStats,
} from '@/types';

// Re-export types for convenience
export type {
  PricingRule,
  PriceRecommendation,
  PricingSettings,
  PricingRecommendationStats,
  CreatePricingRuleRequest,
  UpdatePricingRuleRequest,
};

// Re-export keys for backwards compatibility
export { pricingKeys };

// ============================================
// PRICING RULES HOOKS
// ============================================

/** Get all pricing rules that match: the page that lists them has no pages (BUG-658) */
export function usePricingRules(params?: { rule_type?: string; is_active?: boolean }) {
  return useQuery({
    queryKey: pricingKeys.rulesList(params),
    queryFn: () => allPages((page) => pricingApi.getRules({ ...params, ...page })),
    staleTime: 30 * 1000,
  });
}

/**
 * Get single pricing rule, for the form that edits or copies it.
 *
 * The form takes its values once, and a save sends what differs from them. So every visit loads the
 * rule anew (gcTime). FIXED (2026-12-24): a visit started from the copy of the one before, and saving
 * a new name switched a rule on again that had been switched off in the list since.
 *
 * While the form is open, the rule is not loaded again by itself (staleTime): the form would not take it.
 */
export function usePricingRule(id: string | null) {
  return useQuery({
    queryKey: pricingKeys.ruleDetail(id || ''),
    queryFn: () => pricingApi.getRuleById(id!),
    enabled: !!id,
    gcTime: 0,
    staleTime: Infinity,
  });
}

/** Create pricing rule */
export function useCreatePricingRule() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: CreatePricingRuleRequest) => pricingApi.createRule(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: pricingKeys.rules() });
      toast.success({ title: 'Rule created', message: 'Pricing rule has been created successfully' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to create rule', message: error.message });
    },
  });
}

/**
 * What the server answered to a change of `saved`, in every loaded query under `queryKey` that has
 * it, alone or in a list. For the time until they are loaded again, which can fail: a page then went
 * on showing Approve and Reject beside "The new price has been applied to your store".
 */
function showSaved<Item extends { id: string }>(queryClient: QueryClient, queryKey: QueryKey, saved: Item | undefined) {
  if (!saved?.id) return;
  const isIt = (item: unknown) => (item as Item | null)?.id === saved.id;
  queryClient.setQueriesData({ queryKey }, (loaded: unknown) => {
    if (isIt(loaded)) return saved;
    const items = (loaded as { items?: unknown } | null | undefined)?.items;
    if (!Array.isArray(items) || !items.some(isIt)) return loaded;
    return { ...(loaded as object), items: items.map((item) => (isIt(item) ? saved : item)) };
  });
}

/**
 * After a change of a rule: a page that has it loaded gets the saved one, and what is loaded of the
 * rules is loaded again. Not setQueryData: with no such page it would leave a copy behind, from which
 * the next visit would start (usePricingRule).
 */
function ruleSaved(queryClient: QueryClient, rule: PricingRule) {
  showSaved(queryClient, pricingKeys.rules(), rule);
  queryClient.invalidateQueries({ queryKey: pricingKeys.rules() });
}

/** Update pricing rule */
export function useUpdatePricingRule() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: UpdatePricingRuleRequest }) =>
      pricingApi.updateRule(id, data),
    onSuccess: (rule) => {
      ruleSaved(queryClient, rule);
      toast.success({ title: 'Rule updated', message: 'Pricing rule has been updated successfully' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to update rule', message: error.message });
    },
  });
}

/** Delete pricing rule */
export function useDeletePricingRule() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) => pricingApi.deleteRule(id),
    onSuccess: (_, id) => {
      queryClient.removeQueries({ queryKey: pricingKeys.ruleDetail(id) });
      queryClient.invalidateQueries({ queryKey: pricingKeys.rules() });
      // Its recommendations stay, and no longer name it.
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendations() });
      toast.success({ title: 'Rule deleted', message: 'Pricing rule has been deleted' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to delete rule', message: error.message });
    },
  });
}

/** Toggle pricing rule active status */
export function useTogglePricingRule() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, isActive }: { id: string; isActive: boolean }) =>
      pricingApi.updateRule(id, { is_active: isActive }),
    onSuccess: (rule, variables) => {
      ruleSaved(queryClient, rule);
      toast.success({ 
        title: variables.isActive ? 'Rule activated' : 'Rule deactivated',
        message: `Pricing rule has been ${variables.isActive ? 'activated' : 'deactivated'}`,
      });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to update rule', message: error.message });
    },
  });
}

// ============================================
// RECOMMENDATION HOOKS
// ============================================

type RecommendationsParams = { page?: number; page_size?: number; status?: string; product_id?: string };

function useRecommendationsQuery(params?: RecommendationsParams) {
  return useQuery({
    queryKey: pricingKeys.recommendationsList(params),
    queryFn: () => pricingApi.getRecommendations(params),
    staleTime: 30 * 1000,
  });
}

/**
 * Get paginated recommendations.
 *
 * Its refetch also asks again for the other recommendation queries on screen: the pricing page
 * refetches this one on Refresh and after Generate, and the review queue it shows has a query of
 * its own (useRecommendationQueue).
 */
export function useRecommendations(params?: RecommendationsParams) {
  const queryClient = useQueryClient();
  const query = useRecommendationsQuery(params);
  const { refetch: refetchThis } = query;
  const thisHash = hashKey(pricingKeys.recommendationsList(params));

  const refetch: typeof refetchThis = useCallback(
    (options) => {
      void queryClient.invalidateQueries({
        queryKey: pricingKeys.recommendations(),
        predicate: (other) => other.queryHash !== thisHash,
      });
      return refetchThis(options);
    },
    [queryClient, refetchThis, thisHash]
  );

  return { ...query, refetch };
}

/** The review queue: one page of the recommendations with the status of the tab shown. */
export interface RecommendationQueue {
  /** The answer for the page shown (`total` counts every page); undefined while it loads. */
  data: PaginatedRecommendations | undefined;
  /** The page shown, from 1 as in the API. */
  page: number;
  pageSize: number;
  setPage: (page: number) => void;
  error: Error | null;
  retry: () => void;
}

/**
 * The recommendations with `status`, newest first, as the API filters, counts and pages them.
 *
 * Review F3 (2026-12-23): the queue filtered the newest 50 of any status in the browser, so a
 * pending recommendation behind 50 newer ones never showed.
 *
 * Deciding the last recommendations of the last page empties it: the page then goes to the new
 * last one, on a fresh answer only, as in the alerts inbox (useAlertsPage says why).
 */
export function useRecommendationQueue(status: RecommendationStatus | 'all', pageSize = 20): RecommendationQueue {
  const queryClient = useQueryClient();
  const [shown, setShown] = useState({ status, page: 1 });
  // A tab starts at its first page, also one the merchant comes back to.
  if (shown.status !== status) setShown({ status, page: 1 });
  const page = shown.status === status ? shown.page : 1;

  const { data, error, isError, isFetching, isFetchedAfterMount, refetch } = useRecommendationsQuery({
    status: status === 'all' ? undefined : status,
    page,
    page_size: pageSize,
  });

  const answerIsFresh = isFetchedAfterMount && !isError;
  const decision = data ? pageIndexDecision(page - 1, data.total_pages, answerIsFresh) : null;
  if (decision?.action === 'move') {
    setShown({ status, page: decision.page + 1 });
  }

  const mustConfirm = decision?.action === 'confirm';
  useEffect(() => {
    if (mustConfirm && !isFetching && !isError) {
      void refetch();
    }
  }, [mustConfirm, isFetching, isError, refetch]);

  return {
    data: mustConfirm ? undefined : data,
    page,
    pageSize,
    setPage: (next) => setShown({ status, page: next }),
    error,
    // The page's other recommendation queries too: what failed this one has mostly failed them.
    retry: () => void queryClient.invalidateQueries({ queryKey: pricingKeys.recommendations() }),
  };
}

/** Get single recommendation */
export function useRecommendation(id: string | null) {
  return useQuery({
    queryKey: pricingKeys.recommendationDetail(id || ''),
    queryFn: () => pricingApi.getRecommendationById(id!),
    enabled: !!id,
    staleTime: 30 * 1000,
  });
}

/** Get pricing recommendation statistics */
export function usePricingRecommendationStats() {
  return useQuery({
    queryKey: pricingKeys.recommendationStats(),
    queryFn: () => pricingApi.getRecommendationStats(),
    staleTime: 60 * 1000,
  });
}

/**
 * After a failed approve, reject or apply: when the server refused it, the recommendation may not
 * be pending any more (applied elsewhere, expired), so ask where it stands. Without such an
 * answer (the backend cannot be reached) nothing says that it changed, and asking would fail too.
 */
function refreshAfterRefusal(queryClient: QueryClient, error: Error) {
  if (error instanceof ApprovalError) {
    queryClient.invalidateQueries({ queryKey: pricingKeys.recommendations() });
  }
}

/**
 * Approve recommendation
 * 
 * BUG FIX #2: Added invalidation for product queries since approval
 * now triggers price push to e-commerce platform in the backend.
 * This ensures the product detail page shows the updated price.
 */
export function useApproveRecommendation() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data?: ApproveRecommendationRequest }) =>
      pricingApi.approveRecommendation(id, data),
    onSuccess: (response, variables) => {
      showSaved(queryClient, pricingKeys.recommendations(), response);
      // Invalidate recommendation queries
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendationDetail(variables.id) });
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendations() });
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendationStats() });
      
      // Invalidate specific product queries since price may have changed
      if (response?.product_id) {
        queryClient.invalidateQueries({ queryKey: productKeys.detail(response.product_id) });
        // BUG-540: every history query of the product, whatever its params (the Price History
        // card asks for { limit: 10 }); productKeys.priceHistory(id) matched none of them.
        queryClient.invalidateQueries({ queryKey: productKeys.priceHistoryAll(response.product_id) });
        // The price suggestion is worked out from the current price, and is cached for 5 minutes.
        queryClient.invalidateQueries({ queryKey: productKeys.priceSuggestion(response.product_id) });
        queryClient.invalidateQueries({ queryKey: productKeys.lists() });
      }
      
      // Check if price was actually applied (status = 'applied')
      const wasApplied = response?.status === 'applied';
      
      toast.success({ 
        title: wasApplied ? 'Price updated!' : 'Recommendation approved', 
        message: wasApplied 
          ? 'The new price has been applied to your store' 
          : 'You can now apply this price change'
      });
    },
    onError: (error: Error) => {
      refreshAfterRefusal(queryClient, error);
      toast.error({ title: 'Failed to approve', message: error.message });
    },
  });
}

/** Reject recommendation */
export function useRejectRecommendation() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: RejectRecommendationRequest }) =>
      pricingApi.rejectRecommendation(id, data),
    onSuccess: (response, variables) => {
      showSaved(queryClient, pricingKeys.recommendations(), response);
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendationDetail(variables.id) });
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendations() });
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendationStats() });
      toast.success({ title: 'Recommendation rejected', message: 'The recommendation has been rejected' });
    },
    onError: (error: Error) => {
      refreshAfterRefusal(queryClient, error);
      toast.error({ title: 'Failed to reject', message: error.message });
    },
  });
}

/**
 * Apply approved recommendation to store
 * 
 * This is a separate step from approval - use when approval doesn't
 * automatically push to the store.
 */
export function useApplyRecommendation() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) => pricingApi.applyRecommendation(id),
    onSuccess: (response, id) => {
      showSaved(queryClient, pricingKeys.recommendations(), response);
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendationDetail(id) });
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendations() });
      queryClient.invalidateQueries({ queryKey: pricingKeys.recommendationStats() });
      
      // Invalidate all product queries since prices changed
      queryClient.invalidateQueries({ queryKey: productKeys.all });
      
      // If we have the product_id from response, invalidate that specific product
      if (response?.product_id) {
        queryClient.invalidateQueries({ queryKey: productKeys.detail(response.product_id) });
        queryClient.invalidateQueries({ queryKey: productKeys.priceHistoryAll(response.product_id) });
      }
      
      toast.success({ title: 'Price updated!', message: 'The new price has been applied to your store' });
    },
    onError: (error: Error) => {
      refreshAfterRefusal(queryClient, error);
      toast.error({ title: 'Failed to apply price', message: error.message });
    },
  });
}

// ============================================
// SETTINGS HOOKS
// ============================================

/** Get pricing settings */
export function usePricingSettings() {
  return useQuery({
    queryKey: pricingKeys.settings(),
    queryFn: () => pricingApi.getSettings(),
    staleTime: 5 * 60 * 1000,
  });
}

/** Update pricing settings */
export function useUpdatePricingSettings() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: UpdatePricingSettingsRequest) => pricingApi.updateSettings(data),
    onSuccess: async (saved) => {
      // At once, and nothing that was read before it later: the page sends what differs from these. Compared
      // with older ones, a setting that was changed back was not sent, and the page said "Settings saved".
      await queryClient.cancelQueries({ queryKey: pricingKeys.settings() });
      queryClient.setQueryData(pricingKeys.settings(), saved);
      queryClient.invalidateQueries({ queryKey: productKeys.all }); // price suggestions keep the minimum margin
      toast.success({ title: 'Settings saved', message: 'Your pricing settings have been updated' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to save settings', message: error.message });
    },
  });
}





'use client';

// frontend/lib/hooks/use-shopify-billing.ts

/**
 * Shopify Billing Hooks
 *
 * React Query hooks for Shopify-native billing.
 * Mirrors the pattern in use-payments.ts but calls
 * the Shopify billing endpoints instead of MNEE.
 */

import { useQuery, useMutation, useQueryClient, type QueryClient } from '@tanstack/react-query';
import {
  getShopifyPlans,
  getShopifyBillingStatus,
  createShopifySubscription,
  changeShopifyPlan,
  cancelShopifySubscription,
  redirectToShopifyBilling,
} from '@/lib/api/shopify-billing';
import { parseApiError } from '@/lib/api/errors';
import { toast } from '@/lib/hooks/use-toast';
import type {
  ShopifyPlansListResponse,
  ShopifyBillingStatusResponse,
  ShopifySubscribeRequest,
  ShopifySubscribeResponse,
  ShopifyPlanChangeRequest,
  ShopifyCancelRequest,
  ShopifyCancelResponse,
} from '@/types/payment';

// =============================================================================
// Query Keys
// =============================================================================

export const shopifyBillingKeys = {
  all: ['shopify-billing'] as const,
  plans: () => [...shopifyBillingKeys.all, 'plans'] as const,
  status: (shop?: string) => [...shopifyBillingKeys.all, 'status', shop] as const,
};

// =============================================================================
// Query Hooks
// =============================================================================

/**
 * Fetch available Shopify billing plans.
 * Plans rarely change — long cache time.
 */
export function useShopifyPlans() {
  return useQuery<ShopifyPlansListResponse>({
    queryKey: shopifyBillingKeys.plans(),
    queryFn: () => getShopifyPlans(),
    staleTime: 1000 * 60 * 10, // 10 minutes
  });
}

/**
 * Whether to ask for the billing status again after a failure: never after a 4xx answer (the
 * backend's 400 asks to reconnect the store, BUG-507, and asking again gives the same answer),
 * up to 2 times after anything else (a 5xx, no answer), as the app's default rule does.
 */
export function retryBillingStatus(failureCount: number, error: unknown): boolean {
  const { status } = parseApiError(error);
  if (typeof status === 'number' && status >= 400 && status < 500) return false;
  return failureCount < 2;
}

/** Why the billing status could not be read: the API's text, and whether to offer a reconnect. */
export interface ShopifyBillingStatusProblem {
  message: string;
  /** The API answered 400: the store's connection cannot be used, so the way out is a reconnect. */
  needsReconnect: boolean;
}

/**
 * The problem a billing status query's error says, or null without an error (R9-F, BUG-507
 * follow-up). GET /shopify/billing/status answers 400 with a fixed text asking to reconnect the
 * store when its stored token cannot be used or its integration is in ERROR; the page ignored it
 * and showed the plans as for a store without a subscription.
 */
export function billingStatusProblem(error: unknown): ShopifyBillingStatusProblem | null {
  if (!error) return null;
  const { message, status } = parseApiError(error);
  return { message, needsReconnect: status === 400 };
}

/**
 * Whether the store's subscription is unknown: the status query failed and nothing was read
 * before (R9-F review follow-up). The page then must not offer the plans as to a store without a
 * subscription (a free trial, "Start Free Trial", a new subscription): it may already pay for one.
 */
export function billingStatusUnknown(error: unknown, status: ShopifyBillingStatusResponse | undefined): boolean {
  return Boolean(error) && status === undefined;
}

/**
 * Fetch current Shopify billing status.
 * Queries Shopify's activeSubscriptions for authoritative status.
 * A 4xx answer is not asked again (retryBillingStatus); billingStatusProblem says what it means.
 */
export function useShopifyBillingStatus(shopDomain?: string) {
  return useQuery<ShopifyBillingStatusResponse>({
    queryKey: shopifyBillingKeys.status(shopDomain),
    queryFn: () => getShopifyBillingStatus(shopDomain),
    staleTime: 1000 * 30, // 30 seconds
    refetchOnMount: 'always',
    refetchOnWindowFocus: true,
    retry: retryBillingStatus,
  });
}

// =============================================================================
// Mutation Hooks
// =============================================================================

/**
 * Sends the merchant to Shopify's page that approves the charge. Says so when the address is not
 * one of a store's Shopify admin (redirectToShopifyBilling opens nothing then): the page showed
 * nothing at all, and the plan stayed as it was (fixed 2026-12-23).
 */
function openChargeApproval(confirmationUrl: string): void {
  if (redirectToShopifyBilling(confirmationUrl)) return;
  toast.error({
    title: 'Could not open Shopify billing',
    message: 'Your plan has not changed. Please try again, or contact support if this keeps happening.',
  });
}

/**
 * Reads the status again after a change of the plan, also after one the API refused: another store
 * may pay for the plan by now, and the page went on offering every plan (BUG-980). A hook returns
 * the promise from onSettled, so the change is pending until the new status is there: the page
 * showed what the change came to next to the old status, which said the opposite.
 */
function rereadBilling(queryClient: QueryClient): Promise<void> {
  return queryClient.invalidateQueries({ queryKey: shopifyBillingKeys.all });
}

/**
 * Create a Shopify subscription.
 * On success, redirects merchant to Shopify's billing approval page.
 */
export function useShopifySubscribe() {
  const queryClient = useQueryClient();

  return useMutation<ShopifySubscribeResponse, Error, ShopifySubscribeRequest>({
    mutationFn: (data) => createShopifySubscription(data),
    onSuccess: (result) => {
      if (result.success && result.confirmation_url) {
        // Redirect merchant to Shopify to approve the charge
        openChargeApproval(result.confirmation_url);
      }
    },
    onSettled: () => rereadBilling(queryClient),
    // settings/billing shows nothing when it fails: the app-wide toast says why (R8-F1).
    meta: { toastErrors: true },
  });
}

/**
 * Change Shopify plan (upgrade/downgrade).
 * On success, redirects merchant to approve the new charge.
 */
export function useShopifyChangePlan() {
  const queryClient = useQueryClient();

  return useMutation<ShopifySubscribeResponse, Error, ShopifyPlanChangeRequest>({
    mutationFn: (data) => changeShopifyPlan(data),
    onSuccess: (result) => {
      if (result.success && result.confirmation_url) {
        openChargeApproval(result.confirmation_url);
      }
    },
    onSettled: () => rereadBilling(queryClient),
    // settings/billing shows nothing when it fails: the app-wide toast says why (R8-F1).
    meta: { toastErrors: true },
  });
}

/**
 * Cancel the active Shopify subscription.
 */
export function useShopifyCancelSubscription() {
  const queryClient = useQueryClient();

  return useMutation<ShopifyCancelResponse, Error, ShopifyCancelRequest | undefined>({
    mutationFn: (data) => cancelShopifySubscription(data),
    onSettled: () => rereadBilling(queryClient),
    // settings/billing shows nothing when it fails: the app-wide toast says why (R8-F1).
    meta: { toastErrors: true },
  });
}



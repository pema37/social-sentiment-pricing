'use client';

// frontend/lib/hooks/use-product-sync.ts
// Hooks for product synchronization with e-commerce stores

import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { api } from '@/lib/api/client';
import { getErrorMessage, isAuthError } from '@/lib/api/errors';
import { createProductLink } from '@/lib/api/integrations';
import { toast } from 'sonner';
import { integrationKeys, productKeys } from '@/lib/api/query-keys';
import type { IntegrationStatus } from '@/types/integration';

// backend/api/v1/routes/product_sync.py: router prefix "/products", mounted under "/api/v1".
// The client puts the endpoint right after the API host, so the prefix belongs here.
const PRODUCTS_API = '/api/v1/products';

// ─────────────────────────────────────────────────────────────────────────────
// Types (snake_case - matches raw API response, no transformation in client)
// ─────────────────────────────────────────────────────────────────────────────

/**
 * What a link is to its store: 'active' (sync_enabled), or 'not_found': disabled because the
 * store did not have the product (a full sync did not see it, or the store reported it deleted).
 */
export type SyncLinkStatus = 'active' | 'not_found';

/** A link as GET /sync-status sends it: unset values arrive as null, not as missing keys. */
export interface SyncLink {
  link_id: string;
  integration_id: string;
  platform: string;
  store_url: string;
  /** The store's connection. A store that is not active keeps its links. Absent from older backends. */
  integration_status?: IntegrationStatus;
  external_product_id: string;
  external_variant_id?: string | null;
  /** False for a link the store no longer has: no price goes through it. */
  sync_enabled: boolean;
  /** Same as sync_enabled, named. Absent from backends older than BUG-473. */
  status?: SyncLinkStatus;
  last_synced_at?: string | null;
  external_price?: number | null;
  /** Of external_price, ISO 4217; null while the store has not said it. */
  currency?: string | null;
}

/**
 * An active store the product can be pushed to: it has no enabled link for the product. A store
 * whose links are all not_found is one: the push relinks the product the store still has, or
 * creates it again when the store says it is gone.
 */
export interface AvailableIntegration {
  integration_id: string;
  platform: string;
  store_url: string;
}

/** A store item the merchant unlinked from the product, and nothing is linked to since (BUG-575). */
export interface UnlinkedItem {
  integration_id: string;
  platform: string;
  store_url: string;
  external_product_id: string;
  external_variant_id?: string | null;
}

export interface SyncStatus {
  product_id: string;
  product_name: string;
  /** Any link, not_found ones included. */
  has_links: boolean;
  /** At least one active link. Absent from backends older than BUG-473. */
  has_active_links?: boolean;
  links: SyncLink[];
  available_integrations: AvailableIntegration[];
  /** Of active stores. A sync leaves these items alone. Absent from backends older than BUG-575. */
  unlinked_items?: UnlinkedItem[];
}

/** What a successful push did: linked already, relinked, created, or created again in place of a gone product. */
export type SyncAction = 'already_linked' | 'relinked' | 'created' | 'replaced';

export interface SyncResultItem {
  integration_id: string;
  platform: string;
  store_url: string;
  success: boolean;
  external_product_id?: string;
  link_id?: string;
  action?: SyncAction;
  error?: string;
  error_code?: string;
}

export interface SyncResult {
  product_id: string;
  product_name: string;
  results?: SyncResultItem[];
  synced?: boolean;
  reason?: string;
}

export interface BulkSyncDetail {
  product_id: string;
  product_name: string;
  integration_id: string;
  platform: string;
  success: boolean;
  external_product_id?: string;
  action?: SyncAction;
  error?: string;
  error_code?: string;
}

/** POST /sync/bulk after pushing: counted per product and store. */
export interface BulkSyncSummary {
  /** Never sent with this answer: its absence tells it from the other two. */
  success?: undefined;
  total_products: number;
  total_integrations: number;
  /** Now linked by this call: created in the store, or relinked to the product it still has. */
  pushed: number;
  /** How many of `pushed` were relinks. */
  relinked: number;
  /** Already linked: nothing to do. */
  skipped: number;
  failed: number;
  details: BulkSyncDetail[];
}

/** POST /sync/bulk when no product needed a push. */
export interface BulkSyncNothingToPush {
  success: true;
  message: string;
  pushed: 0;
}

/**
 * POST /sync/bulk when the user has no store to push to: HTTP 200 without counters.
 * (An unknown or inactive integration_id is refused with a 404 or a 400 instead.)
 */
export interface BulkSyncNoStore {
  success: false;
  error: string;
}

export type BulkSyncResult = BulkSyncSummary | BulkSyncNothingToPush | BulkSyncNoStore;

export interface BulkSyncParams {
  /** The products to push. Leave out to push every product a store has no enabled link for. */
  productIds?: string[];
  /** The store to push to. Leave out to push to every active store. */
  integrationId?: string;
}

export interface LinkProductParams {
  productId: string;
  integrationId: string;
  externalProductId: string;
  externalVariantId?: string;
}

/**
 * POST /{id}/link: an error instead when no link was made. The store is asked for the item first: 404
 * when it does not have it, 503 when it gives no answer, 400 when it is not connected.
 */
export interface LinkProductResult {
  product_id: string;
  product_name: string;
  integration_id: string;
  platform: string;
  success: true;
  link_id: string;
  message: string;
}

/**
 * DELETE /{id}/link/{integration_id}?link_id= deletes one link: a product has one per variant
 * to a store, and the card lists each of them, an active one next to a not-found one included.
 */
export interface UnlinkProductParams {
  productId: string;
  integrationId: string;
  /**
   * The link to delete (SyncLink.link_id). Without it the backend deletes the product's only
   * link to the store, and refuses with a 409 when it has several (BUG-473): it used to delete
   * whichever it found first, which could be the active one.
   */
  linkId: string;
}

/** DELETE /{id}/link/{integration_id}?link_id= */
export interface UnlinkProductResult {
  success: true;
  message: string;
  product_id: string;
  integration_id: string;
  /** The link deleted. Absent from backends older than BUG-473. */
  link_id?: string;
}

interface ApiErrorData {
  detail?: string;
  message?: string;
}

interface ApiError {
  response?: {
    data?: ApiErrorData;
  };
  message?: string;
}

// ─────────────────────────────────────────────────────────────────────────────
// Hooks
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Hook to get sync status for a product
 */
export function useProductSyncStatus(productId: string) {
  return useQuery({
    queryKey: productKeys.syncStatusDetail(productId),
    queryFn: async (): Promise<SyncStatus> => {
      return api.get<SyncStatus>(`${PRODUCTS_API}/${productId}/sync-status`);
    },
    enabled: !!productId,
  });
}

/**
 * Hook to sync a product to e-commerce store(s)
 */
export function useSyncProduct() {
  const queryClient = useQueryClient();
  
  return useMutation({
    mutationFn: async ({ 
      productId, 
      integrationId 
    }: { 
      productId: string; 
      integrationId?: string;
    }): Promise<SyncResult> => {
      return api.post<SyncResult>(`${PRODUCTS_API}/${productId}/sync`, {
        integration_id: integrationId || null
      });
    },
    // After a refusal too: the store may have been paused, or the product linked, meanwhile.
    onSettled: (answer, _error, { productId, integrationId }) => {
      const stores = answer?.results?.map((store) => store.integration_id) ?? (integrationId ? [integrationId] : []);
      void refreshLinksOf(queryClient, productId, stores);
    },
  });
}

export interface SyncToStoresParams {
  productId: string;
  /** The stores to push the product to, in this order: one POST /{id}/sync each, naming it. */
  stores: AvailableIntegration[];
}

/**
 * Hook to push a product to each of the stores named, one request per store
 * (POST /{id}/sync with its integration_id), one after the other.
 *
 * The answer gathers every store's result, as POST /{id}/sync without integration_id would
 * give them, so that the same feedback applies. A store whose request is refused (a 404 for a
 * store no longer active, a 5xx) is a failed result with the backend's message, and the next
 * store is still pushed to; a 401 (the session is gone) stops the pushes and rejects. The sync
 * status and the product are read again afterwards, whatever happened: some stores may have
 * been pushed to before one failed.
 *
 * BUG-473 follow-up: ProductStoreSync's "Sync to All Stores" pushes with this to the stores the
 * product has no link to. POST /{id}/sync without integration_id pushes to every store, so
 * also to a store where the product was not found, where it relinks it or creates it again
 * without the warning that store's own row carries.
 */
export function useSyncProductToStores() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async ({ productId, stores }: SyncToStoresParams): Promise<SyncResult> => {
      const results: SyncResultItem[] = [];
      let productName = '';
      for (const store of stores) {
        try {
          const answer = await api.post<SyncResult>(`${PRODUCTS_API}/${productId}/sync`, {
            integration_id: store.integration_id,
          });
          productName = answer.product_name || productName;
          results.push(...(answer.results ?? []));
        } catch (error) {
          if (isAuthError(error)) {
            throw error;
          }
          results.push({
            integration_id: store.integration_id,
            platform: store.platform,
            store_url: store.store_url,
            success: false,
            error: getErrorMessage(error),
          });
        }
      }
      return { product_id: productId, product_name: productName, results };
    },
    onSettled: (_data, _error, { productId, stores }) => {
      void refreshLinksOf(queryClient, productId, stores.map((store) => store.integration_id));
    },
  });
}

/**
 * Hook to sync a product with automatic toast notifications
 */
export function useSyncProductWithToast() {
  const mutation = useSyncProduct();
  
  const syncWithToast = async (productId: string, integrationId?: string) => {
    try {
      const result = await mutation.mutateAsync({ productId, integrationId });
      
      if (result.results) {
        const successCount = result.results.filter(r => r.success).length;
        const failCount = result.results.filter(r => !r.success).length;
        
        if (successCount > 0 && failCount === 0) {
          toast.success(`Product synced to ${successCount} store(s)`, {
            description: result.results
              .filter(r => r.success)
              .map(r => r.store_url.replace(/^https?:\/\//, '').split('/')[0])
              .join(', ')
          });
        } else if (successCount > 0 && failCount > 0) {
          toast.warning('Partially synced', {
            description: `${successCount} succeeded, ${failCount} failed`
          });
        } else {
          const firstError = result.results.find(r => !r.success);
          toast.error('Sync failed', {
            description: firstError?.error || 'Unknown error'
          });
        }
      } else if (result.synced === false) {
        if (result.reason === 'no_active_integrations') {
          toast.info('No stores connected', {
            description: 'Connect a WooCommerce or Shopify store first'
          });
        } else {
          toast.info('Nothing to sync');
        }
      }
      
      return result;
    } catch (error) {
      const apiError = error as ApiError;
      toast.error('Sync failed', {
        description: apiError.response?.data?.detail || apiError.message || 'Unknown error'
      });
      throw error;
    }
  };
  
  return {
    ...mutation,
    syncWithToast,
  };
}

/**
 * Reads again what shows a product's links: its card, its page (they decide whether its price can be
 * applied here, BUG-527), the product list and the links of `stores`. Resolves when the card has been
 * read: a hook that returns this keeps its buttons off for so long. A second click on the old row would
 * end in an error.
 */
function refreshLinksOf(queryClient: QueryClient, productId: string, stores: string[]): Promise<void> {
  const cardIsRead = queryClient.invalidateQueries({ queryKey: productKeys.syncStatusDetail(productId) });
  for (const queryKey of [
    productKeys.detail(productId),
    productKeys.lists(),
    ...stores.map((store) => integrationKeys.linkedProducts(store)),
  ]) {
    void queryClient.invalidateQueries({ queryKey });
  }
  return cardIsRead;
}

/**
 * Hook to manually link a product to an e-commerce product
 */
export function useLinkProduct() {
  const queryClient = useQueryClient();
  
  return useMutation({
    mutationFn: async (params: LinkProductParams): Promise<LinkProductResult> => {
      return api.post<LinkProductResult>(`${PRODUCTS_API}/${params.productId}/link`, {
        integration_id: params.integrationId,
        external_product_id: params.externalProductId,
        external_variant_id: params.externalVariantId,
      });
    },
    onSuccess: (_, { productId, integrationId }) => {
      toast.success('Product linked successfully');
      return refreshLinksOf(queryClient, productId, [integrationId]);
    },
    onError: (error: ApiError) => {
      toast.error('Failed to link product', {
        description: error.response?.data?.detail || error.message || 'Unknown error'
      });
    },
  });
}

/**
 * Hook to unlink a product from an e-commerce store: the one link linkId names
 */
export function useUnlinkProduct() {
  const queryClient = useQueryClient();
  
  return useMutation({
    mutationFn: async ({ productId, integrationId, linkId }: UnlinkProductParams): Promise<UnlinkProductResult> => {
      return api.delete<UnlinkProductResult>(
        `${PRODUCTS_API}/${productId}/link/${integrationId}?link_id=${encodeURIComponent(linkId)}`
      );
    },
    onSuccess: () => {
      // Not "Product unlinked": another variant's link can still be there.
      toast.success('Link removed');
    },
    onError: (error: ApiError) => {
      toast.error('Failed to unlink product', {
        description: error.response?.data?.detail || error.message || 'Unknown error'
      });
    },
    // After a refusal too: the link may be gone already.
    onSettled: (_data, _error, { productId, integrationId }) =>
      refreshLinksOf(queryClient, productId, [integrationId]),
  });
}

export interface LinkItemAgainParams {
  productId: string;
  item: UnlinkedItem;
}

/**
 * Hook to link a store item the merchant unlinked to the product again (BUG-575).
 *
 * POST /integrations/{id}/links only makes a new link. useLinkProduct's route may turn a link the
 * product has to that store into this one. The new link has the item's price in the store (BUG-674):
 * without one, and with last_price_pull_at null, when the store could not be asked.
 */
export function useLinkItemAgain() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ productId, item }: LinkItemAgainParams) =>
      createProductLink(item.integration_id, {
        product_id: productId,
        external_product_id: item.external_product_id,
        external_variant_id: item.external_variant_id,
      }),
    onSuccess: (link) => {
      toast.success('Product linked again', {
        // The text its row has then (ProductStoreSync)
        description: link.last_price_pull_at
          ? undefined
          : 'Its price in the store is not known yet: sync the store before you apply a new one'
      });
    },
    onError: (error: ApiError) => {
      toast.error('Failed to link product', {
        description: error.response?.data?.detail || error.message || 'Unknown error'
      });
    },
    // After a refusal too: the item may have been linked meanwhile.
    onSettled: (_data, _error, { productId, item }) => refreshLinksOf(queryClient, productId, [item.integration_id]),
  });
}

function isEmptySelection(params?: BulkSyncParams): boolean {
  return params?.productIds?.length === 0;
}

const NOTHING_SELECTED: BulkSyncNothingToPush = { success: true, message: 'No products selected', pushed: 0 };

/**
 * Hook to bulk sync products
 */
export function useBulkSyncProducts() {
  const queryClient = useQueryClient();
  
  return useMutation({
    mutationFn: async (params?: BulkSyncParams): Promise<BulkSyncResult> => {
      // The backend reads an empty product_ids like a missing one: every product a store
      // has no enabled link for. An empty selection syncs nothing, so it is never sent.
      if (isEmptySelection(params)) {
        return NOTHING_SELECTED;
      }
      return api.post<BulkSyncResult>(`${PRODUCTS_API}/sync/bulk`, {
        product_ids: params?.productIds ?? null,
        integration_id: params?.integrationId || null,
      });
    },
    onSuccess: (data, params) => {
      if (!isEmptySelection(params)) {
        // Invalidate all product queries
        queryClient.invalidateQueries({ queryKey: productKeys.all });
        queryClient.invalidateQueries({ queryKey: productKeys.syncStatus() });
      }

      if (data.success === false) {
        toast.info('No stores connected', {
          description: 'Connect a WooCommerce or Shopify store first'
        });
      } else if (data.success === true) {
        toast.info('No products to sync');
      } else if (data.pushed > 0) {
        toast.success(`Synced ${data.pushed} products`, {
          description: data.failed > 0 ? `${data.failed} failed` : undefined
        });
      } else if (data.failed > 0) {
        toast.error(`${data.failed} products failed to sync`);
      } else {
        toast.info('No products to sync');
      }
    },
    onError: (error: ApiError) => {
      toast.error('Bulk sync failed', {
        description: error.response?.data?.detail || error.message || 'Unknown error'
      });
    },
  });
}

/**
 * Hook to auto-sync product after creation
 * Call this after successfully creating a product
 */
export function useAutoSyncAfterCreate() {
  const { syncWithToast } = useSyncProductWithToast();
  
  const autoSync = async (productId: string, showToast: boolean = true) => {
    try {
      const result = await syncWithToast(productId);
      return result;
    } catch (error) {
      // Don't throw - auto-sync failure shouldn't block product creation
      console.error('Auto-sync failed:', error);
      if (showToast) {
        toast.warning('Product created, but sync failed', {
          description: 'You can manually sync from the product page'
        });
      }
      return null;
    }
  };
  
  return { autoSync };
}




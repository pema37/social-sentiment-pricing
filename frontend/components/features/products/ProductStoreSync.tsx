'use client';

// frontend/components/features/products/ProductStoreSync.tsx
// Component for syncing products to e-commerce stores (WooCommerce/Shopify)
import { useId, useState } from 'react';
import { 
  Store, 
  Link2, 
  Unlink, 
  RefreshCw, 
  Check, 
  AlertCircle,
  ExternalLink,
  ChevronDown,
  ChevronUp
} from 'lucide-react';
import { Card } from '@/components/ui/Card';
import { Button } from '@/components/ui/Button';
import {
  useLinkItemAgain,
  useProductSyncStatus,
  useSyncProduct,
  useSyncProductToStores,
  useUnlinkProduct,
  type AvailableIntegration,
  type SyncLink,
  type SyncResult,
} from '@/lib/hooks/use-product-sync';
import { toast } from 'sonner';
import Link from 'next/link';
import { formatLocaleDate } from '@/lib/domain/dates';

// ─────────────────────────────────────────────────────────────────────────────
// Types (API types and calls live in lib/hooks/use-product-sync.ts)
// ─────────────────────────────────────────────────────────────────────────────

interface ProductStoreSyncProps {
  productId: string;
}

// ─────────────────────────────────────────────────────────────────────────────
// Sync feedback
// ─────────────────────────────────────────────────────────────────────────────

function notifySyncResult(data: SyncResult) {
  if (data.results) {
    const successCount = data.results.filter(r => r.success).length;
    const failCount = data.results.filter(r => !r.success).length;

    if (successCount > 0 && failCount === 0) {
      toast.success(`Product synced to ${successCount} store(s)`);
    } else if (successCount > 0 && failCount > 0) {
      toast.warning(`Synced to ${successCount} stores, ${failCount} failed`);
    } else if (failCount > 0) {
      const firstError = data.results.find(r => !r.success);
      toast.error(firstError?.error || 'Sync failed');
    }
  } else if (data.synced === false) {
    toast.info(data.reason === 'no_active_integrations'
      ? 'No active store connections. Connect a store first.'
      : 'Nothing to sync');
  }
}

function notifySyncError(error: Error) {
  // The client's ApiError carries the backend's detail as its message.
  toast.error(error.message || 'Failed to sync product');
}

// ─────────────────────────────────────────────────────────────────────────────
// Helper Components
// ─────────────────────────────────────────────────────────────────────────────

function PlatformBadge({ platform }: { platform: string }) {
  const colors: Record<string, string> = {
    woocommerce: 'bg-purple-100 text-purple-700 border-purple-200',
    shopify: 'bg-green-100 text-green-700 border-green-200',
  };
  
  return (
    <span className={`inline-flex items-center px-2 py-0.5 text-xs font-medium rounded border ${colors[platform] || 'bg-gray-100 text-gray-700 border-gray-200'}`}>
      {platform === 'woocommerce' ? 'WooCommerce' : 'Shopify'}
    </span>
  );
}

function storeHost(storeUrl: string): string {
  return storeUrl.replace(/^https?:\/\//, '').split('/')[0];
}

/**
 * What a link links, as its row shows it: a product has one link per variant to a store, so
 * several rows can name one store, and each row's Unlink deletes only its own link.
 */
function linkName(link: Pick<SyncLink, 'external_product_id' | 'external_variant_id'>): string {
  return link.external_variant_id
    ? `variant ${link.external_variant_id}`
    : `product ${link.external_product_id}`;
}

/**
 * What a not-found link's row says. In a store that has an active link to the product next to
 * it, the store still has the product: only this link's variant (or this link) is missing there.
 */
function notFoundText(link: SyncLink, storeStillLinked: boolean): string {
  if (!storeStillLinked) {
    return 'Not found in store';
  }
  return link.external_variant_id
    ? 'Variant not found in store; the store still has the product'
    : 'Not found in store; the store still has the product through another link';
}

// An empty value is a link that never synced. One that does not parse prints "Date unknown",
// never "Invalid Date" (BUG-505); a readable one prints as before.
function formatDate(dateString?: string | null): string {
  if (!dateString) return 'Never';
  return formatLocaleDate(dateString, 'Date unknown', 'en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit'
  });
}

/**
 * The link rows that carry a push: the first not-found link of each store the backend offers
 * to push to (available_integrations). A product the store lost leaves one not-found link per
 * variant, and a push goes to the store, not to one link: the backend asks the store about all
 * of them, relinks what it still has, and creates the product again only if it is gone.
 */
function pushRowIds(links: SyncLink[], availableStores: AvailableIntegration[]): Set<string> {
  const offered = new Set(availableStores.map((store) => store.integration_id));
  const firstNotFound = new Map<string, string>();
  for (const link of links) {
    if (!link.sync_enabled && offered.has(link.integration_id) && !firstNotFound.has(link.integration_id)) {
      firstNotFound.set(link.integration_id, link.link_id);
    }
  }
  return new Set(firstNotFound.values());
}

// ─────────────────────────────────────────────────────────────────────────────
// Main Component
// ─────────────────────────────────────────────────────────────────────────────

export function ProductStoreSync({ productId }: ProductStoreSyncProps) {
  const [isExpanded, setIsExpanded] = useState(true);
  // Unique per card: the ids a push button's description points to.
  const idPrefix = useId();
  
  // Fetch sync status
  const { 
    data: status, 
    isLoading, 
    error,
    refetch 
  } = useProductSyncStatus(productId);
  
  // The hooks refresh the status afterwards; the unlink hook also reports its own outcome.
  const syncMutation = useSyncProduct();
  const syncAllMutation = useSyncProductToStores();
  const unlinkMutation = useUnlinkProduct();
  const linkAgainMutation = useLinkItemAgain();
  const isSyncing = syncMutation.isPending || syncAllMutation.isPending;

  const syncTo = (integrationId: string) =>
    syncMutation.mutate(
      { productId, integrationId },
      { onSuccess: notifySyncResult, onError: notifySyncError }
    );

  const syncToEach = (stores: AvailableIntegration[]) =>
    syncAllMutation.mutate(
      { productId, stores },
      { onSuccess: notifySyncResult, onError: notifySyncError }
    );
  
  // Loading state
  if (isLoading) {
    return (
      <Card className="p-4">
        <div className="flex items-center gap-2 text-gray-500">
          <RefreshCw className="h-4 w-4 animate-spin" />
          <span>Loading sync status...</span>
        </div>
      </Card>
    );
  }
  
  // Error state
  if (error) {
    return (
      <Card className="p-4">
        <div className="flex items-center gap-2 text-red-600">
          <AlertCircle className="h-4 w-4" />
          <span>Failed to load sync status</span>
          <Button variant="ghost" size="sm" onClick={() => refetch()}>
            Retry
          </Button>
        </div>
      </Card>
    );
  }
  
  const links = status?.links ?? [];
  const availableStores = status?.available_integrations ?? [];
  // A disabled link no longer links the product: the store did not have it at the last look.
  const linkedStoreIds = new Set(links.filter((link) => link.sync_enabled).map((link) => link.integration_id));
  const linkedStoreCount = linkedStoreIds.size;
  // Each store is counted once (BUG-473 follow-up): "not found in" a store only when none of
  // the product's links to it is active. A store with an active link next to a not-found one
  // still has the product, and is counted as linked, with the variants it is missing.
  const notFoundLinks = links.filter((link) => !link.sync_enabled);
  const notFoundStoreCount = new Set(
    notFoundLinks.filter((link) => !linkedStoreIds.has(link.integration_id)).map((link) => link.integration_id)
  ).size;
  const missingLinks = notFoundLinks.filter((link) => linkedStoreIds.has(link.integration_id));
  const missingStoreCount = new Set(missingLinks.map((link) => link.integration_id)).size;
  const missingWhat = missingLinks.every((link) => link.external_variant_id) ? 'variants' : 'links';
  const pushRows = pushRowIds(links, availableStores);
  // A store the product has a link to gets its push on that link's row, not in a second row.
  const storesWithoutLink = availableStores.filter(
    (store) => !links.some((link) => link.integration_id === store.integration_id)
  );
  // The store items the merchant unlinked (BUG-575). A push to their store does not link them
  // again: it creates the product there a second time.
  const unlinkedItems = status?.unlinked_items ?? [];
  const unlinkedFrom = new Set(unlinkedItems.map((item) => item.integration_id));
  const storesToSync = storesWithoutLink.filter((store) => !unlinkedFrom.has(store.integration_id));
  // The stores offered whose links all were not found: their push relinks the product or
  // creates it again, so it is left to their row, where it is described. "Sync to All Stores"
  // leaves these out, and the stores the merchant unlinked the product from, and says so.
  const notFoundStoresLeftOut = availableStores.length - storesWithoutLink.length;
  const unlinkedStoresLeftOut = storesWithoutLink.length - storesToSync.length;
  const leftOutNotes = [
    ...(notFoundStoresLeftOut > 0
      ? [`Leaves out the ${notFoundStoresLeftOut} store(s) where the product was not found: use Sync on their row.`]
      : []),
    ...(unlinkedStoresLeftOut > 0
      ? [`Leaves out the ${unlinkedStoresLeftOut} store(s) you unlinked the product from.`]
      : []),
  ];
  const totalIntegrations = links.length + availableStores.length;
  const statusIdOf = (link: SyncLink) => `${idPrefix}-link-${link.link_id}-status`;
  const syncAllNoteId = `${idPrefix}-sync-all-note`;
  
  return (
    <Card className="overflow-hidden">
      {/* Header */}
      <div 
        className="flex items-center justify-between p-4 cursor-pointer hover:bg-gray-50 transition-colors"
        onClick={() => setIsExpanded(!isExpanded)}
      >
        <div className="flex items-center gap-3">
          <Store className="h-5 w-5 text-blue-500" />
          <div>
            <h3 className="font-semibold text-gray-900">Store Sync</h3>
            <p className="text-sm text-gray-500">
              {linkedStoreCount > 0
                ? `Linked to ${linkedStoreCount} store(s)`
                : 'Not linked to any stores'}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {notFoundStoreCount > 0 && (
            <span className="flex items-center gap-1 text-sm text-amber-700">
              <AlertCircle className="h-4 w-4" />
              {`Not found in ${notFoundStoreCount} store(s)`}
            </span>
          )}
          {missingStoreCount > 0 && (
            <span className="flex items-center gap-1 text-sm text-amber-700">
              <AlertCircle className="h-4 w-4" />
              {`Some ${missingWhat} not found in ${missingStoreCount} store(s)`}
            </span>
          )}
          {notFoundLinks.length === 0 && linkedStoreCount > 0 && (
            <span className="flex items-center gap-1 text-sm text-green-600">
              <Check className="h-4 w-4" />
              Synced
            </span>
          )}
          {isExpanded ? (
            <ChevronUp className="h-5 w-5 text-gray-400" />
          ) : (
            <ChevronDown className="h-5 w-5 text-gray-400" />
          )}
        </div>
      </div>
      
      {/* Content */}
      {isExpanded && (
        <div className="border-t border-gray-100 p-4 space-y-4">
          {/* Existing Links */}
          {links.length > 0 && (
            <div className="space-y-3">
              <h4 className="text-sm font-medium text-gray-700">Connected Stores</h4>
              {links.map((link) => (
                <div 
                  key={link.link_id}
                  className={`flex items-center justify-between p-3 rounded-lg ${
                    link.sync_enabled ? 'bg-gray-50' : 'bg-amber-50 border border-amber-100'
                  }`}
                >
                  <div className="flex items-center gap-3">
                    {link.sync_enabled ? (
                      <Link2 className="h-4 w-4 text-green-500" />
                    ) : (
                      <AlertCircle className="h-4 w-4 text-amber-500" />
                    )}
                    <div>
                      <div className="flex items-center gap-2">
                        <PlatformBadge platform={link.platform} />
                        <span className="text-sm font-medium text-gray-900">
                          {storeHost(link.store_url)}
                        </span>
                      </div>
                      {!link.sync_enabled && (
                        <p id={statusIdOf(link)} className="text-xs font-medium text-amber-700 mt-1">
                          {notFoundText(link, linkedStoreIds.has(link.integration_id))}
                        </p>
                      )}
                      <div className="text-xs text-gray-500 mt-1">
                        {`ID: ${link.external_product_id} • `}
                        {link.external_variant_id && `Variant: ${link.external_variant_id} • `}
                        {`Last sync: ${formatDate(link.last_synced_at)}`}
                        {link.external_price != null && ` • Price: $${link.external_price.toFixed(2)}`}
                      </div>
                      {pushRows.has(link.link_id) && (
                        <p className="text-xs text-amber-700 mt-1">
                          Click &quot;Sync&quot; to relink this product, or to create it again if the store no longer has it
                        </p>
                      )}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    {pushRows.has(link.link_id) && (
                      <Button
                        variant="primary"
                        size="sm"
                        onClick={(e) => {
                          e.stopPropagation();
                          syncTo(link.integration_id);
                        }}
                        isLoading={isSyncing}
                        aria-label={`Sync to ${storeHost(link.store_url)}`}
                        aria-describedby={statusIdOf(link)}
                      >
                        <RefreshCw className="h-4 w-4 mr-1" />
                        Sync
                      </Button>
                    )}
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={(e) => {
                        e.stopPropagation();
                        // This row's link only: the store can have an active one next to it.
                        unlinkMutation.mutate({ productId, integrationId: link.integration_id, linkId: link.link_id });
                      }}
                      isLoading={unlinkMutation.isPending}
                      className="text-red-600 hover:text-red-700 hover:bg-red-50"
                      aria-label={`Unlink ${linkName(link)} from ${storeHost(link.store_url)}`}
                      aria-describedby={link.sync_enabled ? undefined : statusIdOf(link)}
                    >
                      <Unlink className="h-4 w-4" />
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}
          
          {/* Store items the merchant unlinked */}
          {unlinkedItems.length > 0 && (
            <div className="space-y-3">
              <h4 className="text-sm font-medium text-gray-700">Unlinked by You</h4>
              {unlinkedItems.map((item) => (
                <div
                  key={`${item.integration_id}/${item.external_product_id}/${item.external_variant_id ?? ''}`}
                  className="flex items-center justify-between p-3 bg-gray-50 rounded-lg border border-gray-200"
                >
                  <div className="flex items-center gap-3">
                    <Unlink className="h-4 w-4 text-gray-400" />
                    <div>
                      <div className="flex items-center gap-2">
                        <PlatformBadge platform={item.platform} />
                        <span className="text-sm font-medium text-gray-900">
                          {storeHost(item.store_url)}
                        </span>
                      </div>
                      <div className="text-xs text-gray-500 mt-1">
                        {`ID: ${item.external_product_id}`}
                        {item.external_variant_id && ` • Variant: ${item.external_variant_id}`}
                        {' • Store syncs leave it unlinked'}
                      </div>
                    </div>
                  </div>
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={(e) => {
                      e.stopPropagation();
                      linkAgainMutation.mutate({ productId, item });
                    }}
                    isLoading={linkAgainMutation.isPending}
                    aria-label={`Link again: ${linkName(item)} in ${storeHost(item.store_url)}`}
                  >
                    <Link2 className="h-4 w-4 mr-1" />
                    Link again
                  </Button>
                </div>
              ))}
            </div>
          )}

          {/* Available Integrations without any link to the product (a not-found link carries its own push) */}
          {storesWithoutLink.length > 0 && (
            <div className="space-y-3">
              <h4 className="text-sm font-medium text-gray-700">Available Stores</h4>
              {storesWithoutLink.map((integration) => (
                <div 
                  key={integration.integration_id}
                  className="flex items-center justify-between p-3 bg-blue-50 rounded-lg border border-blue-100"
                >
                  <div className="flex items-center gap-3">
                    <Store className="h-4 w-4 text-blue-500" />
                    <div>
                      <div className="flex items-center gap-2">
                        <PlatformBadge platform={integration.platform} />
                        <span className="text-sm font-medium text-gray-900">
                          {storeHost(integration.store_url)}
                        </span>
                      </div>
                      <p className="text-xs text-blue-600 mt-1">
                        {unlinkedFrom.has(integration.integration_id)
                          ? '"Sync" creates a second product in the store. For the one you unlinked, use "Link again".'
                          : 'Click "Sync" to create this product in the store'}
                      </p>
                    </div>
                  </div>
                  <Button
                    variant="primary"
                    size="sm"
                    onClick={(e) => {
                      e.stopPropagation();
                      syncTo(integration.integration_id);
                    }}
                    isLoading={isSyncing}
                    aria-label={`Sync to ${storeHost(integration.store_url)}`}
                  >
                    <RefreshCw className="h-4 w-4 mr-1" />
                    Sync
                  </Button>
                </div>
              ))}
            </div>
          )}
          
          {/* No integrations at all */}
          {totalIntegrations === 0 && (
            <div className="text-center py-6">
              <Store className="h-10 w-10 text-gray-300 mx-auto mb-3" />
              <p className="text-gray-500 mb-3">No store connections available</p>
              <Link href="/integrations">
                <Button variant="secondary" size="sm">
                  <ExternalLink className="h-4 w-4 mr-1" />
                  Connect a Store
                </Button>
              </Link>
            </div>
          )}
          
          {/*
            Sync All Button (when the product is linked to a store, and there are stores without
            any link to push it to): one push per store without a link. A store where the product
            was not found is left out (BUG-473 follow-up): a push there relinks the product or
            creates it again, and that is said on the store's own row, next to its own Sync. So is
            a store the merchant unlinked the product from (BUG-575).
          */}
          {linkedStoreCount > 0 && storesToSync.length > 0 && (
            <div className="pt-3 border-t border-gray-100">
              <Button
                variant="secondary"
                className="w-full"
                onClick={() => syncToEach(storesToSync)}
                isLoading={isSyncing}
                aria-describedby={leftOutNotes.length > 0 ? syncAllNoteId : undefined}
              >
                <RefreshCw className="h-4 w-4 mr-2" />
                Sync to All Stores
              </Button>
              {leftOutNotes.length > 0 && (
                <p id={syncAllNoteId} className="text-xs text-gray-500 mt-2">
                  {leftOutNotes.join(' ')}
                </p>
              )}
            </div>
          )}
        </div>
      )}
    </Card>
  );
}

export default ProductStoreSync;





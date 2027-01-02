'use client';

// frontend/components/features/products/ProductStoreSync.tsx
// Component for syncing products to e-commerce stores (WooCommerce/Shopify)
import { useEffect, useId, useRef, useState } from 'react';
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
  type UnlinkedItem,
} from '@/lib/hooks/use-product-sync';
import { toast } from 'sonner';
import Link from 'next/link';
import { formatLocaleDate } from '@/lib/domain/dates';
import { formatCurrency } from '@/lib/utils';
import type { IntegrationStatus } from '@/types/integration';

// ─────────────────────────────────────────────────────────────────────────────
// Types (API types and calls live in lib/hooks/use-product-sync.ts)
// ─────────────────────────────────────────────────────────────────────────────

interface ProductStoreSyncProps {
  productId: string;
  /**
   * Offer to push the product to the stores it has no link to, or that lost it: both can create it
   * there. Off: whether a page should put a new item into a merchant's live store is the owner's decision.
   */
  offersCreation?: boolean;
}

/** A product has a link per variant. Past this many rows, the rest is shown on request. */
const LINKS_SHOWN = 10;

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

function itemKey(item: UnlinkedItem): string {
  return `${item.integration_id}/${item.external_product_id}/${item.external_variant_id ?? ''}`;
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

/** What the row of a link says when its store is not active: the link stays then, but nothing uses it. */
const STORE_NOT_ACTIVE: Record<Exclude<IntegrationStatus, 'active'>, string> = {
  error: 'The connection to this store has a problem: check the store under Integrations',
  paused: 'Store paused: no price goes to it',
  disconnected: 'Store disconnected: nothing is synced with it',
};

/** What is wrong with a link, if anything. */
function linkWarning(link: SyncLink, storeStillLinked: boolean): string {
  const state = link.integration_status ?? 'active';
  return [
    ...(link.sync_enabled ? [] : [notFoundText(link, storeStillLinked)]),
    ...(state === 'active' ? [] : [STORE_NOT_ACTIVE[state]]),
  ].join('. ');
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
 * The link rows that say what can be done for a product the store lost, with a push where one is
 * offered: the first not-found link of each store the backend offers to push to
 * (available_integrations). Such a product leaves one not-found link per variant, and a push goes to
 * the store, not to one link: the backend asks the store about all of them, relinks what it still
 * has, and creates the product again only if it is gone.
 */
function lostRowIds(links: SyncLink[], availableStores: AvailableIntegration[]): Set<string> {
  const offered = new Set(availableStores.map((store) => store.integration_id));
  const firstNotFound = new Map<string, string>();
  for (const link of links) {
    if (!link.sync_enabled && offered.has(link.integration_id) && !firstNotFound.has(link.integration_id)) {
      firstNotFound.set(link.integration_id, link.link_id);
    }
  }
  return new Set(firstNotFound.values());
}

/** For a product the store lost. Not for one another store has: "Fix Now" leaves that alone. */
const ADDED_ANEW =
  ' If you added the product there anew, unlink it here, then use "Fix Now" under Integrations.';

// ─────────────────────────────────────────────────────────────────────────────
// Main Component
// ─────────────────────────────────────────────────────────────────────────────

export function ProductStoreSync({ productId, offersCreation = false }: ProductStoreSyncProps) {
  const [isExpanded, setIsExpanded] = useState(true);
  const [showsAllLinks, setShowsAllLinks] = useState(false);
  // "Show all" goes away with its click: the first link it adds takes the focus.
  const firstAddedRow = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (showsAllLinks) firstAddedRow.current?.focus();
  }, [showsAllLinks]);
  // Unique per card: the ids a push button's description points to.
  const idPrefix = useId();
  
  // Fetch sync status
  const { 
    data: status, 
    isPending, // not isLoading, which is false while the first read waits for the connection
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
  if (isPending) {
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
  const enabledLinks = links.filter((link) => link.sync_enabled);
  const linkedStoreIds = new Set(enabledLinks.map((link) => link.integration_id));
  const linkedStoreCount = linkedStoreIds.size;
  // A store the merchant paused or disconnected keeps its links, and so does one that refuses its credentials.
  const idleLinks = enabledLinks.filter((link) => (link.integration_status ?? 'active') !== 'active');
  const idleStoreCount = new Set(idleLinks.map((link) => link.integration_id)).size;
  // Linked by hand ("Link again") while the store could not be asked: its price is not known until a sync.
  const isUnread = (link: SyncLink) => link.sync_enabled && !link.last_synced_at;
  // "Fix Now" leaves a product alone that is linked to another store, a disconnected one too.
  const isInAnotherStore = enabledLinks.length > 0; // for a store the product is not linked to
  const isHeldByOldStore = isInAnotherStore && enabledLinks.every((link) => link.integration_status === 'disconnected');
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
  // The links to look at come first when some are left out.
  const orderedLinks =
    links.length <= LINKS_SHOWN
      ? links
      : Array.from(new Set([...notFoundLinks, ...idleLinks, ...links.filter(isUnread), ...enabledLinks]));
  const linkRows = (showsAllLinks ? orderedLinks : orderedLinks.slice(0, LINKS_SHOWN)).map((link) => ({
    link,
    warning: linkWarning(link, linkedStoreIds.has(link.integration_id)),
  }));
  const lostRows = lostRowIds(links, availableStores);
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
          {idleStoreCount > 0 && (
            <span className="flex items-center gap-1 text-sm text-amber-700">
              <AlertCircle className="h-4 w-4" />
              {`${idleStoreCount} store(s) not active`}
            </span>
          )}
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
          {notFoundLinks.length === 0 && idleStoreCount === 0 && linkedStoreCount > 0 && !links.some(isUnread) && (
            <span className="flex items-center gap-1 text-sm text-green-600">
              <Check className="h-4 w-4" />
              Synced
            </span>
          )}
          {/* For the keyboard. Its click is the header's, which the mouse can use as a whole. */}
          <button type="button" aria-label="Store details" aria-expanded={isExpanded}>
            {isExpanded ? (
              <ChevronUp className="h-5 w-5 text-gray-400" />
            ) : (
              <ChevronDown className="h-5 w-5 text-gray-400" />
            )}
          </button>
        </div>
      </div>
      
      {/* Content */}
      {isExpanded && (
        <div className="border-t border-gray-100 p-4 space-y-4">
          {/* Existing Links */}
          {links.length > 0 && (
            <div className="space-y-3">
              <h4 className="text-sm font-medium text-gray-700">Linked Stores</h4>
              {linkRows.map(({ link, warning }, index) => (
                <div 
                  key={link.link_id}
                  ref={index === LINKS_SHOWN ? firstAddedRow : undefined}
                  tabIndex={index === LINKS_SHOWN ? -1 : undefined}
                  className={`flex items-center justify-between p-3 rounded-lg ${
                    warning ? 'bg-amber-50 border border-amber-100' : 'bg-gray-50'
                  }`}
                >
                  <div className="flex items-center gap-3">
                    {warning ? (
                      <AlertCircle className="h-4 w-4 text-amber-500" />
                    ) : (
                      <Link2 className="h-4 w-4 text-green-500" />
                    )}
                    <div>
                      <div className="flex items-center gap-2">
                        <PlatformBadge platform={link.platform} />
                        <span className="text-sm font-medium text-gray-900">
                          {storeHost(link.store_url)}
                        </span>
                      </div>
                      {warning && (
                        <p id={statusIdOf(link)} className="text-xs font-medium text-amber-700 mt-1">
                          {warning}
                        </p>
                      )}
                      <div className="text-xs text-gray-500 mt-1">
                        {`ID: ${link.external_product_id} • `}
                        {link.external_variant_id && `Variant: ${link.external_variant_id} • `}
                        {`Last sync: ${formatDate(link.last_synced_at)}`}
                        {link.external_price != null && ` • Price: ${formatCurrency(link.external_price, link.currency)}`}
                      </div>
                      {lostRows.has(link.link_id) && (
                        <p className="text-xs text-amber-700 mt-1">
                          {offersCreation
                            ? 'Click "Sync" to relink this product, or to create it again if the store no longer has it'
                            : `If the store gets this item back, its next sync links it.${isInAnotherStore ? '' : ADDED_ANEW}`}
                        </p>
                      )}
                      {isUnread(link) && !warning && (
                        <p className="text-xs text-amber-700 mt-1">
                          Its price in the store is not known yet: sync the store before you apply a new one
                        </p>
                      )}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    {offersCreation && lostRows.has(link.link_id) && (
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
                      isLoading={unlinkMutation.isPending && unlinkMutation.variables.linkId === link.link_id}
                      disabled={unlinkMutation.isPending}
                      className="text-red-600 hover:text-red-700 hover:bg-red-50"
                      aria-label={`Unlink ${linkName(link)} from ${storeHost(link.store_url)}`}
                      aria-describedby={warning ? statusIdOf(link) : undefined}
                    >
                      <Unlink className="h-4 w-4" />
                    </Button>
                  </div>
                </div>
              ))}
              {linkRows.length < links.length && (
                <Button variant="ghost" size="sm" onClick={() => setShowsAllLinks(true)}>
                  {`Show all ${links.length} links`}
                </Button>
              )}
            </div>
          )}
          
          {/* Store items the merchant unlinked */}
          {unlinkedItems.length > 0 && (
            <div className="space-y-3">
              <h4 className="text-sm font-medium text-gray-700">Unlinked by You</h4>
              {unlinkedItems.map((item) => (
                <div
                  key={itemKey(item)}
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
                    isLoading={linkAgainMutation.isPending && itemKey(linkAgainMutation.variables.item) === itemKey(item)}
                    disabled={linkAgainMutation.isPending}
                    aria-label={`Link again: ${linkName(item)} in ${storeHost(item.store_url)}`}
                  >
                    <Link2 className="h-4 w-4 mr-1" />
                    Link again
                  </Button>
                </div>
              ))}
            </div>
          )}

          {!offersCreation && storesToSync.length > 0 && (
            <p className="text-sm text-gray-600">
              {`Not linked to ${storesToSync.map((store) => storeHost(store.store_url)).join(', ')}.`}
              {/* The diagnostic offers "Fix Now" for a product without any link. */}
              {links.length === 0 && (
                <>
                  {' If the store has this product under the same SKU, run the diagnostic under '}
                  <Link href="/integrations" className="text-blue-600 hover:underline">
                    Integrations
                  </Link>
                  {' and use "Fix Now" to link it.'}
                </>
              )}
              {isHeldByOldStore && (
                <>
                  {' "Fix Now" can link it once you unlink the disconnected store here, or delete that store under '}
                  <Link href="/integrations" className="text-blue-600 hover:underline">
                    Integrations
                  </Link>
                  .
                </>
              )}
            </p>
          )}

          {/* Available Integrations without any link to the product (a not-found link carries its own push) */}
          {offersCreation && storesWithoutLink.length > 0 && (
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
          
          {/* No link, and no active store */}
          {totalIntegrations === 0 && (
            <div className="text-center py-6">
              <Store className="h-10 w-10 text-gray-300 mx-auto mb-3" />
              {/* One that is paused or has a problem is not told of here. */}
              <p className="text-gray-500 mb-3">No active store</p>
              <Link href="/integrations">
                <Button variant="secondary" size="sm">
                  <ExternalLink className="h-4 w-4 mr-1" />
                  Open Integrations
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
          {offersCreation && linkedStoreCount > 0 && storesToSync.length > 0 && (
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





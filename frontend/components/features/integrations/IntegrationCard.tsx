'use client';

/**
 * IntegrationCard
 * 
 * Displays a single integration with status, sync info, and actions.
 * 
 * FIXED (2025-01-19): 
 * - Shows "Delete" button for disconnected integrations (David's feedback)
 * - Both disconnect and delete use the same API (DELETE endpoint)
 * 
 * FIXED (2026-01-27):
 * - Bug #1: Never-ending sync UI
 * - Root cause: When polling stopped, UI fell back to stale `integration.sync_status` prop
 * - Fix: Track last known values in state, update only when poll returns fresh data
 * 
 * NOTE: ESLint disable comments are used for setState-in-effect because these are
 * valid patterns - we're syncing component state with external query data (React Query).
 * This is the recommended pattern per React docs for "synchronizing with external systems".
 */

import { useState, useEffect, useCallback, useMemo } from 'react';
import Image from 'next/image';
import { Trash2 } from 'lucide-react';
import { Integration } from '@/types/integration';
import {
  useDisconnectIntegration,
  useTriggerSync,
  useSyncStatus,
  useInitOAuth,
  useProductLinks,
} from '@/lib/hooks/use-integrations';
import { useShopifyEmbedded } from '@/lib/context/shopify-embedded';
import { embeddedSessionMessage } from '@/lib/domain/embedded-session';
import { getPlatformConfig, UNKNOWN_PLATFORM_NAME } from '@/lib/domain/integrations';
import { integrationErrorText, missingProductCount } from '@/lib/domain/integration-errors';
import { getErrorMessage } from '@/lib/api/errors';
import { Button } from '@/components/ui';
import { formatCurrency, formatRelativeTime } from '@/lib/utils';
import { parseTimestamp } from '@/lib/domain/dates';
import { UnlinkMissingProducts } from './UnlinkMissingProducts';
import { WooCommerceConnectModal } from './WooCommerceConnectModal';

// Type for the cached sync data we want to persist
interface CachedSyncData {
  sync_status: string;
  products_synced: number;
  last_sync_at: string | null;
}

interface IntegrationCardProps {
  integration: Integration;
}

export function IntegrationCard({ integration }: IntegrationCardProps) {
  const [showConfirm, setShowConfirm] = useState(false);
  const [showWooModal, setShowWooModal] = useState(false);
  const [pollEnabled, setPollEnabled] = useState(false);
  const [syncTimedOut, setSyncTimedOut] = useState(false);

  // Cache the last known sync data to prevent UI from reverting to stale props
  const [cachedSyncData, setCachedSyncData] = useState<CachedSyncData | null>(null);

  // null for a platform without a PLATFORM_CONFIGS entry: the header then shows a generic icon
  // and name instead of crashing on config.logo and taking the whole list down (BUG-476).
  const config = getPlatformConfig(integration.platform);
  const disconnect = useDisconnectIntegration();
  const triggerSync = useTriggerSync();
  const initOAuth = useInitOAuth();

  // Poll when integration prop says syncing OR when user clicked sync button
  const shouldPoll = integration.sync_status === 'syncing' || pollEnabled;

  const handleSyncTimeout = useCallback(() => {
    setSyncTimedOut(true);
    setPollEnabled(false);
  }, []);

  const { data: syncStatus } = useSyncStatus(
    integration.id,
    { polling: shouldPoll, onTimeout: handleSyncTimeout }
  );

  // Update cached data when we get fresh poll results
  // This is a valid use of setState in effect - syncing with external query data
  useEffect(() => {
    if (syncStatus?.sync_status) {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- Valid: syncing state with external query data
      setCachedSyncData({
        sync_status: syncStatus.sync_status,
        products_synced: syncStatus.products_synced ?? 0,
        last_sync_at: syncStatus.last_sync_at ?? null,
      });
    }
  }, [syncStatus?.sync_status, syncStatus?.products_synced, syncStatus?.last_sync_at]);

  // Reset poll flag when sync completes
  // This is a valid use of setState in effect - responding to external state change
  useEffect(() => {
    if (syncStatus?.sync_status && syncStatus.sync_status !== 'syncing') {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- Valid: stopping poll when external sync completes
      setPollEnabled(false);
    }
  }, [syncStatus?.sync_status]);

  // Derive current status with fallback chain:
  // 1. Fresh polled data (if available)
  // 2. Cached data from previous polls
  // 3. Prop fallback (initial render only)
  const currentSyncStatus = syncStatus?.sync_status 
    ?? cachedSyncData?.sync_status 
    ?? integration.sync_status;
  const isSyncing = currentSyncStatus === 'syncing';
  
  // Display values with same fallback chain
  const displayProductsSynced = syncStatus?.products_synced 
    ?? cachedSyncData?.products_synced 
    ?? integration.products_synced 
    ?? 0;
  const displayLastSyncAt = syncStatus?.last_sync_at 
    ?? cachedSyncData?.last_sync_at 
    ?? integration.last_sync_at;

  // Fetch linked products for price range summary
  const { data: productLinksData } = useProductLinks(integration.id);
  // Read the optional chain once so the memo is keyed on a plain local (the
  // links array) that React Compiler can match against its inferred deps.
  const links = productLinksData?.links;
  const priceRange = useMemo(() => {
    if (!links?.length) return null;
    const prices = links
      .map((l) => l.external_price)
      .filter((p): p is number => p !== null && p > 0);
    if (prices.length === 0) return null;
    return { min: Math.min(...prices), max: Math.max(...prices), count: prices.length };
  }, [links]);

  // Check if this is a disconnected/invalid integration
  const isDisconnected = integration.status === 'disconnected';

  // The stored error as a merchant reads it: a code becomes a sentence, other text that is
  // not one of the backend's merchant sentences becomes a generic one (R8-F1).
  const errorText = integrationErrorText(integration.error_message);
  const missingProducts = missingProductCount(integration.error_message);

  // Reconnect (BUG-493, BUG-503): an OAuth platform (Shopify) starts its OAuth again; an API-key
  // platform (WooCommerce) asks for new keys in WooCommerceConnectModal, which stores them on
  // this integration. /oauth/init refuses WooCommerce (BUG-621).
  //
  // Inside the Shopify admin, the store the app is open in is connected by the embedded sign-in
  // (as the Reconnect banner does it): Shopify then sends the merchant back into the admin.
  // /oauth/init ends on the integrations page outside it, where they are not signed in.
  const { isEmbedded, session: embedded } = useShopifyEmbedded();
  const isTheAdminsStore = isEmbedded && embedded.session?.integrationId === integration.id;
  const { connectStore, install } = embedded;
  const handleReconnect = useCallback(() => {
    if (config?.authType === 'api_key') {
      setShowWooModal(true);
      return;
    }
    if (isTheAdminsStore) {
      connectStore();
      return;
    }
    initOAuth.mutate({
      platform: integration.platform,
      store_url: integration.store_url,
    });
  }, [config?.authType, isTheAdminsStore, connectStore, initOAuth, integration.platform, integration.store_url]);

  // Beside another active store of the platform, the page does not offer the platform (platformsToConnect):
  // a disconnected one could only be deleted. Not Shopify's inside its admin, for the reason given there.
  const canConnectAgain = isDisconnected && config !== null && !(isEmbedded && integration.platform === 'shopify');

  const isReconnecting = isTheAdminsStore ? install.phase === 'starting' : initOAuth.isPending;
  let reconnectError: string | null = null;
  if (isTheAdminsStore) {
    if (install.phase === 'failed') reconnectError = embeddedSessionMessage(install.failure ?? 'error');
  } else if (initOAuth.isError) {
    reconnectError = getErrorMessage(initOAuth.error);
  }

  const startSync = useCallback((confirmMissing?: number) => {
    setSyncTimedOut(false);
    setPollEnabled(true);
    triggerSync.mutate({ integrationId: integration.id, syncType: 'full', confirmMissing });
  }, [triggerSync, integration.id]);

  // Both disconnect and delete use the same API endpoint.
  // Uses mutateAsync so setShowConfirm(false) runs deterministically after
  // the mutation settles — per-call onSuccess callbacks in React Query v5
  // are ephemeral and may not fire if the component re-renders mid-flight
  // (which happens because the hook's onSuccess invalidates the full list).
  const handleRemove = useCallback(async () => {
    try {
      await disconnect.mutateAsync(integration.id);
      setShowConfirm(false);
    } catch {
      // React Query sets disconnect.isError + disconnect.error automatically.
      // No additional handling needed here.
    }
  }, [disconnect, integration.id]);

  const statusColors: Record<string, string> = {
    active: 'bg-green-100 text-green-800',
    error: 'bg-red-100 text-red-800',
    paused: 'bg-yellow-100 text-yellow-800',
    disconnected: 'bg-gray-100 text-gray-800',
  };

  return (
    <article className="rounded-lg border border-gray-200 bg-white p-5 shadow-sm">
      {/* Header */}
      <div className="flex items-start justify-between">
        <div className="flex items-center gap-3">
          {config ? (
            <Image
              src={config.logo}
              alt={config.name}
              width={32}
              height={32}
              className="h-8 w-8 object-contain"
            />
          ) : (
            <UnknownPlatformIcon />
          )}
          <div>
            <h3 className="font-medium text-gray-900">
              {integration.store_name || integration.store_url}
            </h3>
            <p className="text-sm text-gray-500">{config?.name ?? UNKNOWN_PLATFORM_NAME}</p>
          </div>
        </div>
        <span
          className={`inline-flex rounded-full px-2 py-1 text-xs font-medium ${statusColors[integration.status] ?? 'bg-gray-100 text-gray-800'}`}
        >
          {integration.status}
        </span>
      </div>

      {/* Stats */}
      <div className="mt-4 grid grid-cols-3 gap-4 border-t border-gray-100 pt-4">
        <div>
          <p className="text-sm text-gray-500">Products Synced</p>
          <p className="text-lg font-semibold text-gray-900">
            {isSyncing ? (
              <span className="flex items-center gap-2">
                <span className="inline-block h-4 w-4 animate-spin rounded-full border-2 border-gray-300 border-t-blue-600" />
                <span className="text-sm text-gray-500">Syncing...</span>
              </span>
            ) : (
              displayProductsSynced
            )}
          </p>
        </div>
        <div>
          <p className="text-sm text-gray-500">Price Range</p>
          <p className="text-sm font-medium text-gray-900">
            {priceRange ? (
              priceRange.min === priceRange.max
                ? formatCurrency(priceRange.min, integration.currency)
                : `${formatCurrency(priceRange.min, integration.currency)} – ${formatCurrency(priceRange.max, integration.currency)}`
            ) : (
              <span className="text-gray-400">—</span>
            )}
          </p>
        </div>
        <div>
          <p className="text-sm text-gray-500">Last Sync</p>
          <p className="text-sm font-medium text-gray-900">
            {isSyncing ? (
              <span className="text-blue-600">In progress...</span>
            ) : !displayLastSyncAt ? (
              'Never'
            ) : parseTimestamp(displayLastSyncAt) ? (
              formatRelativeTime(displayLastSyncAt)
            ) : (
              // An unreadable last_sync_at (BUG-505): never "Invalid date" or a 1970 date.
              'Date unknown'
            )}
          </p>
        </div>
      </div>

      {/* Sync timeout warning */}
      {syncTimedOut && (
        <div className="mt-3 rounded-md bg-amber-50 p-3 space-y-2">
          <p className="text-xs text-amber-800">
            Sync timed out. The operation may still be running in the background.
          </p>
          <button
            onClick={() => {
              setSyncTimedOut(false);
              startSync();
            }}
            className="text-xs font-semibold text-amber-800 underline hover:no-underline"
          >
            Retry sync
          </button>
        </div>
      )}

      {/* Error message */}
      {errorText && (
        <div className="mt-3 rounded-md bg-red-50 p-3 space-y-2">
          <p className="text-xs text-red-700">{errorText}</p>
          {missingProducts !== null && integration.status === 'active' && !isSyncing && (
            <UnlinkMissingProducts
              count={missingProducts}
              disabled={triggerSync.isPending}
              onConfirm={() => startSync(missingProducts)}
            />
          )}
          {/* Reconnect only a platform the app knows (BUG-493): the OAuth init takes shopify or
              woocommerce, so for another platform the click got a 422. */}
          {integration.status === 'error' && config && (
            <button
              onClick={handleReconnect}
              disabled={isReconnecting}
              className="text-xs font-semibold text-red-700 underline hover:no-underline disabled:opacity-50"
            >
              {isReconnecting ? `Redirecting to ${config.name}…` : '↻ Reconnect this store'}
            </button>
          )}
          {/* A failed reconnect says why, here (BUG-493). useInitOAuth does not ask for the
              app-wide mutation toast (meta toastErrors), so the failure is not shown twice. */}
          {reconnectError && (
            <p role="alert" className="text-xs text-red-700">
              Could not reconnect this store: {reconnectError}
            </p>
          )}
        </div>
      )}

      {/* Without the block above, which says it itself */}
      {canConnectAgain && reconnectError && !errorText && (
        <p role="alert" className="mt-3 text-xs text-red-700">
          Could not connect this store: {reconnectError}
        </p>
      )}

      {/* Neither Disconnect nor Delete ends the charge of a store that pays for the plan (BUG-986). */}
      {showConfirm && integration.platform === 'shopify' && (
        <p className="mt-4 text-xs text-gray-600">
          If you pay for ActualPrice in this store, Shopify goes on billing it until you uninstall ActualPrice there.
        </p>
      )}

      {/* Actions */}
      <div className="mt-4 flex gap-2">
        {/* Sync button - only for active integrations */}
        {integration.status === 'active' && (
          <Button
            variant="secondary"
            size="sm"
            onClick={() => startSync()}
            disabled={isSyncing || triggerSync.isPending}
          >
            {isSyncing ? 'Syncing...' : 'Sync Now'}
          </Button>
        )}
        
        {canConnectAgain && !showConfirm && (
          <Button variant="secondary" size="sm" onClick={handleReconnect} disabled={isReconnecting}>
            {isReconnecting ? `Redirecting to ${config.name}…` : 'Connect again'}
          </Button>
        )}

        {/* Disconnect/Delete button */}
        {!showConfirm ? (
          <Button
            variant={isDisconnected ? 'danger' : 'ghost'}
            size="sm"
            onClick={() => setShowConfirm(true)}
          >
            {isDisconnected ? (
              <>
                <Trash2 className="w-4 h-4 mr-1" />
                Delete
              </>
            ) : (
              'Disconnect'
            )}
          </Button>
        ) : (
          <div className="flex gap-2">
            <Button
              variant="danger"
              size="sm"
              onClick={handleRemove}
              disabled={disconnect.isPending}
            >
              {disconnect.isPending ? 'Removing...' : 'Confirm'}
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setShowConfirm(false)}
            >
              Cancel
            </Button>
          </div>
        )}
      </div>

      {showWooModal && (
        <WooCommerceConnectModal
          onClose={() => setShowWooModal(false)}
          initialStoreUrl={integration.store_url}
          initialStoreName={integration.store_name}
        />
      )}
    </article>
  );
}

/** Generic store icon in the 32px logo slot, for a platform without a logo in PLATFORM_CONFIGS. */
function UnknownPlatformIcon() {
  return (
    <svg
      role="img"
      aria-label={UNKNOWN_PLATFORM_NAME}
      className="h-8 w-8 rounded-md bg-gray-100 p-1.5 text-gray-400"
      fill="none"
      viewBox="0 0 24 24"
      stroke="currentColor"
      strokeWidth={2}
    >
      <path strokeLinecap="round" strokeLinejoin="round" d="M16 11V7a4 4 0 00-8 0v4M5 9h14l1 12H4L5 9z" />
    </svg>
  );
}



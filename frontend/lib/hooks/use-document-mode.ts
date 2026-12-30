'use client';

import { useSyncExternalStore } from 'react';
import { documentMode, type DocumentMode } from '@/lib/domain/embedded';

/**
 * Nothing to subscribe to: a document is framed or top-level for its whole life, and the mobile
 * web view has its user agent and `MobileWebView` before any script of the page runs (App Bridge,
 * the page's first script, reads them only once, as it loads).
 */
function subscribeToNothing(): () => void {
  return () => {};
}

function clientDocumentMode(): DocumentMode {
  return documentMode(window);
}

function serverDocumentMode(): DocumentMode {
  return 'unknown';
}

/**
 * Whether this document is the app inside Shopify ('embedded') or not ('standalone'): 'unknown' on the
 * server and in the first render of a hydration, so that both render the same. For pages outside the
 * dashboard; inside it, useShopifyEmbedded().mode is the same.
 */
export function useDocumentMode(): DocumentMode {
  return useSyncExternalStore(subscribeToNothing, clientDocumentMode, serverDocumentMode);
}

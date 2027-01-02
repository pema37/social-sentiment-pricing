"use client";

import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { AlertCircle, CheckCircle, AlertTriangle, RefreshCw, ChevronDown, ChevronUp } from "lucide-react";
import { api } from "@/lib/api/client";
import { getErrorMessage } from "@/lib/api/errors";
import { integrationKeys } from "@/lib/api/query-keys";
import { formatCurrency } from "@/lib/utils";

// Types for diagnostic response
interface IntegrationSummary {
  id: string;
  platform: string;
  store_url: string;
  status: string;
  is_active: boolean;
  last_sync_at: string | null;
}

interface PlatformLink {
  platform: string;
  integration_id: string;
  integration_status: string;
  sync_enabled: boolean;
  external_product_id: string;
  external_price: number | null;
  currency?: string | null;
  last_price_push_at: string | null;
  would_push: boolean;
}

interface ProductMapping {
  product_name: string;
  sku: string | null;
  current_price: number | null;
  currency?: string | null;
  platforms_linked: PlatformLink[];
  total_platforms: number;
  active_push_targets: number;
}

interface Issue {
  type: string;
  severity: "HIGH" | "MEDIUM" | "LOW";
  message: string;
  product_id?: string;
  integration_id?: string;
  suggestion: string;
}

/** A store with items its syncs leave out, because the merchant unlinked them or deleted their product here. */
interface LeftOutItems {
  integration_id: string;
  store_url: string;
  count: number;
}

interface DiagnosticResponse {
  user_id: string;
  summary: {
    total_integrations: number;
    active_integrations: number;
    total_products: number;
    total_links: number;
    issues_found: number;
  };
  integrations: IntegrationSummary[];
  products: Record<string, ProductMapping>;
  issues: Issue[];
  left_out?: LeftOutItems[];
}

/** Capitalize platform name */
function displayPlatform(platform: string): string {
  const names: Record<string, string> = {
    shopify: "Shopify",
    woocommerce: "WooCommerce",
  };
  return names[platform] || platform.charAt(0).toUpperCase() + platform.slice(1);
}

function storeHost(storeUrl: string): string {
  return storeUrl.replace(/^https?:\/\//, "").split("/")[0];
}

// POST /api/v1/product-sync/sync/bulk (backend/api/v1/routes/product_sync.py): a full sync of
// one store, queued in the sync worker, that relinks its products: it links the items of the
// store to the merchant's products with the same SKU, products the merchant unlinked included, and
// a Shopify item without a SKU to the product an earlier sync made for it (BUG-573). All variants
// of an item go to one product. An item whose product the merchant deleted is imported again (BUG-657).
const STORE_SYNC_ENDPOINT = "/api/v1/product-sync/sync/bulk";

/** What that sync links and what it can leave unlinked, said before it is started. */
const WHAT_THE_SYNC_LINKS =
  "The sync links the items of the store to your products with the same SKU, including products you unlinked, " +
  "and a Shopify item without a SKU to the product an earlier sync made for it. " +
  "A product can stay unlinked when no item of the store has its SKU, or when its SKU is on another variant " +
  "of an item that is already linked. Products you deleted here are imported again if the store has them.";

/** Said when the relink is offered on one product's issue: it is the whole store's. */
const WHOLE_STORE = "Fix Now relinks every item of the store, not only this product.";

/**
 * Said once the sync is queued (R8-G): it runs in the background, so a diagnostic run now would
 * show the same count. The store's card (IntegrationCard) follows a sync while it is "syncing".
 */
const SYNC_RUNNING =
  "The sync is running: its progress shows on the store's card under Connected Stores. " +
  "Run the diagnostic again when it has finished to see the new count.";

/** What POST /product-sync/sync/bulk answers when the store's sync is queued. */
interface StoreSyncQueued {
  queued: boolean;
  integration_id: string;
  platform: string;
  sync_log_id: string;
  message: string;
}

/** A store "Fix Now" can sync: its id (none: the backend's choice), and its button's label. */
interface SyncTarget {
  integrationId?: string;
  label: string;
}

/**
 * The store(s) the BULK_PRODUCTS_UNLINKED fix syncs (BUG-489): the store the issue names; else
 * each active store, one button each, as the backend syncs one store per request and refuses
 * to choose among several; else none named, and the backend says why it has no store to sync.
 */
function syncTargetsOf(issue: Issue, integrations: IntegrationSummary[]): SyncTarget[] {
  if (issue.integration_id) {
    return [{ integrationId: issue.integration_id, label: "Fix Now" }];
  }
  const active = integrations.filter((integration) => integration.is_active);
  if (active.length === 0) {
    return [{ label: "Fix Now" }];
  }
  if (active.length === 1) {
    return [{ integrationId: active[0].id, label: "Fix Now" }];
  }
  // "Fix Now for <store>": the name the diagnostic's advice gives the relink (BUG-502).
  return active.map((integration) => ({
    integrationId: integration.id,
    label: `Fix Now for ${storeHost(integration.store_url)}`,
  }));
}

/**
 * The one issue the relink is offered on (BUG-502): BULK_PRODUCTS_UNLINKED, which the backend
 * raises from 10 products without a store link; else the first PRODUCT_NOT_LINKED, while the
 * merchant has a store. Once only: those issues count the same products, and one relink of a
 * store links all of them it can. -1: none.
 */
function relinkIssueIndex(issues: Issue[], integrations: IntegrationSummary[]): number {
  const bulk = issues.findIndex((issue) => issue.type === "BULK_PRODUCTS_UNLINKED");
  if (bulk !== -1) {
    return bulk;
  }
  if (integrations.length === 0) {
    return -1;
  }
  return issues.findIndex((issue) => issue.type === "PRODUCT_NOT_LINKED");
}

/**
 * Queues the sync of one store and says how it went: the backend's own text when it refuses
 * (a sync of the store already running, several stores and none chosen, no active store, the
 * queue unavailable). Once queued, it says the sync is still running, and has the stores and their
 * sync states read again: the store's card and the page follow the sync from then on.
 */
function StoreSyncButton({ target }: { target: SyncTarget }) {
  const queryClient = useQueryClient();
  const syncMutation = useMutation({
    mutationFn: () =>
      api.post<StoreSyncQueued>(
        STORE_SYNC_ENDPOINT,
        target.integrationId ? { integration_id: target.integrationId } : undefined
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: integrationKeys.lists() });
      queryClient.invalidateQueries({ queryKey: integrationKeys.allSyncStatus() });
    },
  });

  return (
    <div className="flex flex-wrap items-center">
      <button
        onClick={() => syncMutation.mutate()}
        disabled={syncMutation.isPending}
        className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 hover:bg-blue-700 rounded-md disabled:opacity-50 disabled:cursor-not-allowed"
      >
        {syncMutation.isPending ? "Queueing sync..." : target.label}
      </button>
      {syncMutation.isSuccess && (
        <span className="ml-2 text-xs text-green-600">Sync queued ✓</span>
      )}
      {syncMutation.isSuccess && (
        <p role="status" className="mt-1 w-full text-xs">
          {SYNC_RUNNING}
        </p>
      )}
      {syncMutation.isError && (
        <span role="alert" className="ml-2 text-xs text-red-600">
          {getErrorMessage(syncMutation.error)}
        </span>
      )}
    </div>
  );
}

function StoreSyncFix({ targets, forOneProduct }: { targets: SyncTarget[]; forOneProduct: boolean }) {
  return (
    <div className="mt-2 space-y-2">
      <p className="text-xs">{WHAT_THE_SYNC_LINKS}</p>
      {forOneProduct && <p className="text-xs">{WHOLE_STORE}</p>}
      {targets.length > 1 && (
        <p className="text-xs">Several stores are connected: sync the store whose products are unlinked.</p>
      )}
      {targets.map((target) => (
        <StoreSyncButton key={target.integrationId ?? "backend-choice"} target={target} />
      ))}
    </div>
  );
}

/** No issue: the merchant wanted it so. The only way back for a product that was deleted here (BUG-657). */
function LeftOut({ stores }: { stores: LeftOutItems[] }) {
  return (
    <div className="border border-gray-200 bg-gray-50 rounded-lg p-3 space-y-2">
      <h4 className="text-sm font-medium text-gray-700">Left Out of Syncs</h4>
      <p className="text-xs text-gray-600">
        Items of a store that you unlinked, or whose product you deleted here. &quot;Import again&quot; syncs the
        whole store: each of them is linked to your product with the same SKU (without a SKU, to the product you
        unlinked it from), or comes back as a new product, without the old rules and history. Some can stay out, such
        as an item whose product is linked to another store: if you unlinked it yourself, use &quot;Link
        again&quot; on that product&apos;s page.
      </p>
      {stores.map((store) => (
        <div key={store.integration_id} className="space-y-1">
          <p className="text-sm text-gray-700">
            {`${storeHost(store.store_url)}: ${store.count} ${store.count === 1 ? "item" : "items"}`}
          </p>
          <StoreSyncButton
            target={{
              integrationId: store.integration_id,
              label: stores.length > 1 ? `Import again for ${storeHost(store.store_url)}` : "Import again",
            }}
          />
        </div>
      ))}
    </div>
  );
}

export function DiagnosticPanel() {
  const [isOpen, setIsOpen] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [data, setData] = useState<DiagnosticResponse | null>(null);
  // Counts the answers: the buttons of a new one say nothing of a sync queued before it.
  const [run, setRun] = useState(0);
  const [error, setError] = useState<string | null>(null);

  const runDiagnostic = async () => {
    setIsLoading(true);
    setError(null);

    try {
      const result = await api.get<DiagnosticResponse>("/api/v1/diagnostic/integration-health");
      setData(result);
      setRun((count) => count + 1);
      setIsOpen(true);
    } catch (err) {
      if (err && typeof err === 'object' && 'detail' in err) {
        const detail = (err as { detail: string | object }).detail;
        setError(typeof detail === 'string' ? detail : JSON.stringify(detail));
      } else {
        setError(err instanceof Error ? err.message : "Failed to run diagnostic");
      }
    } finally {
      setIsLoading(false);
    }
  };

  const getSeverityColor = (severity: string) => {
    switch (severity) {
      case "HIGH":
        return "bg-red-100 text-red-800 border-red-200";
      case "MEDIUM":
        return "bg-yellow-100 text-yellow-800 border-yellow-200";
      case "LOW":
        return "bg-blue-100 text-blue-800 border-blue-200";
      default:
        return "bg-gray-100 text-gray-800 border-gray-200";
    }
  };

  const getSeverityIcon = (severity: string) => {
    switch (severity) {
      case "HIGH":
        return <AlertCircle className="h-4 w-4 text-red-600" />;
      case "MEDIUM":
        return <AlertTriangle className="h-4 w-4 text-yellow-600" />;
      default:
        return <AlertCircle className="h-4 w-4 text-blue-600" />;
    }
  };

  return (
    <div className="bg-white border border-gray-200 rounded-lg shadow-sm mb-6">
      {/* Header */}
      <div className="px-4 py-3 border-b border-gray-200 flex items-center justify-between">
        <div className="flex items-center gap-2">
          <span className="text-sm font-medium text-gray-900">
            🔧 Integration Diagnostic
          </span>
          {data && (
            <span
              className={`text-xs px-2 py-0.5 rounded-full ${
                data.summary.issues_found === 0
                  ? "bg-green-100 text-green-800"
                  : "bg-red-100 text-red-800"
              }`}
            >
              {data.summary.issues_found === 0
                ? "All Good"
                : `${data.summary.issues_found} Issue${data.summary.issues_found > 1 ? "s" : ""}`}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={runDiagnostic}
            disabled={isLoading}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-sm font-medium text-white bg-blue-600 hover:bg-blue-700 rounded-md disabled:opacity-50 disabled:cursor-not-allowed"
          >
            <RefreshCw className={`h-4 w-4 ${isLoading ? "animate-spin" : ""}`} />
            {isLoading ? "Running..." : "Run Diagnostic"}
          </button>
          {data && (
            <button
              onClick={() => setIsOpen(!isOpen)}
              className="p-1.5 text-gray-500 hover:text-gray-700"
            >
              {isOpen ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
            </button>
          )}
        </div>
      </div>

      {/* Error */}
      {error && (
        <div className="px-4 py-3 bg-red-50 border-b border-red-200">
          <p className="text-sm text-red-700">{error}</p>
        </div>
      )}

      {/* Results */}
      {data && isOpen && (
        <div key={run} className="p-4 space-y-4">
          {/* Summary */}
          <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
            <div className="bg-gray-50 rounded-lg p-3 text-center">
              <div className="text-2xl font-bold text-gray-900">
                {data.summary.total_integrations}
              </div>
              <div className="text-xs text-gray-500">Integrations</div>
            </div>
            <div className="bg-gray-50 rounded-lg p-3 text-center">
              <div className="text-2xl font-bold text-green-600">
                {data.summary.active_integrations}
              </div>
              <div className="text-xs text-gray-500">Active</div>
            </div>
            <div className="bg-gray-50 rounded-lg p-3 text-center">
              <div className="text-2xl font-bold text-gray-900">
                {data.summary.total_products}
              </div>
              <div className="text-xs text-gray-500">Products</div>
            </div>
            <div className="bg-gray-50 rounded-lg p-3 text-center">
              <div className="text-2xl font-bold text-gray-900">
                {data.summary.total_links}
              </div>
              <div className="text-xs text-gray-500">Links</div>
            </div>
            <div className="bg-gray-50 rounded-lg p-3 text-center">
              <div
                className={`text-2xl font-bold ${
                  data.summary.issues_found === 0 ? "text-green-600" : "text-red-600"
                }`}
              >
                {data.summary.issues_found}
              </div>
              <div className="text-xs text-gray-500">Issues</div>
            </div>
          </div>

          {/* Integration Status */}
          <div>
            <h4 className="text-sm font-medium text-gray-700 mb-2">Integration Status</h4>
            <div className="space-y-2">
              {data.integrations.map((integration) => (
                <div
                  key={integration.id}
                  className="flex items-center justify-between bg-gray-50 rounded-lg px-3 py-2"
                >
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium capitalize">
                      {integration.platform}
                    </span>
                    <span className="text-xs text-gray-500 truncate max-w-50">
                      {integration.store_url}
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    {integration.is_active ? (
                      <span className="inline-flex items-center gap-1 text-xs text-green-700 bg-green-100 px-2 py-0.5 rounded-full">
                        <CheckCircle className="h-3 w-3" />
                        Active
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 text-xs text-red-700 bg-red-100 px-2 py-0.5 rounded-full">
                        <AlertCircle className="h-3 w-3" />
                        {integration.status}
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* Issues */}
          {data.issues.length > 0 && (
            <div>
              <h4 className="text-sm font-medium text-gray-700 mb-2">
                Issues Found ({data.issues.length})
              </h4>
              <div className="space-y-2">
                {data.issues.map((issue, index) => (
                  <div
                    key={index}
                    className={`border rounded-lg p-3 ${getSeverityColor(issue.severity)}`}
                  >
                    <div className="flex items-start gap-2">
                      {getSeverityIcon(issue.severity)}
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-2 mb-1">
                          <span className="text-xs font-medium uppercase">
                            {issue.type.replace(/_/g, " ")}
                          </span>
                          <span
                            className={`text-xs px-1.5 py-0.5 rounded ${
                              issue.severity === "HIGH"
                                ? "bg-red-200"
                                : issue.severity === "MEDIUM"
                                ? "bg-yellow-200"
                                : "bg-blue-200"
                            }`}
                          >
                            {issue.severity}
                          </span>
                        </div>
                        <p className="text-sm">{issue.message}</p>
                        <p className="text-xs mt-1 opacity-75">
                          💡 {issue.suggestion}
                        </p>
                        {index === relinkIssueIndex(data.issues, data.integrations) && (
                          <StoreSyncFix
                            targets={syncTargetsOf(issue, data.integrations)}
                            forOneProduct={issue.type === "PRODUCT_NOT_LINKED"}
                          />
                        )}
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* All Good Message */}
          {data.issues.length === 0 && (
            <div className="bg-green-50 border border-green-200 rounded-lg p-4 flex items-center gap-3">
              <CheckCircle className="h-6 w-6 text-green-600" />
              <div>
                <p className="text-sm font-medium text-green-800">
                  All integrations healthy!
                </p>
                <p className="text-xs text-green-600">
                  All {data.summary.total_links} product links are configured correctly
                  and will push to their platforms.
                </p>
              </div>
            </div>
          )}

          {data.left_out && data.left_out.length > 0 && <LeftOut stores={data.left_out} />}

          {/* Product Details (collapsible) */}
          <details className="group">
            <summary className="text-sm font-medium text-gray-700 cursor-pointer hover:text-gray-900">
              ▼ Product Link Details ({Object.keys(data.products).length} products)
            </summary>
            <div className="mt-2 max-h-96 overflow-y-auto border rounded-lg">
              <table className="min-w-full text-xs">
                <thead className="bg-gray-50 sticky top-0">
                  <tr>
                    <th className="px-3 py-2 text-left font-medium text-gray-600">Product</th>
                    <th className="px-3 py-2 text-left font-medium text-gray-600">DB Price</th>
                    <th className="px-3 py-2 text-left font-medium text-gray-600">Platform Prices</th>
                    <th className="px-3 py-2 text-left font-medium text-gray-600">Status</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {Object.entries(data.products).map(([productId, product]) => (
                    <tr key={productId} className="hover:bg-gray-50 align-top">
                      <td className="px-3 py-2">
                        <div className="font-medium truncate max-w-37.5">
                          {product.product_name}
                        </div>
                        {product.sku && (
                          <div className="text-gray-400">SKU: {product.sku}</div>
                        )}
                      </td>
                      <td className="px-3 py-2 font-medium text-gray-900">
                        {product.current_price != null ? formatCurrency(product.current_price, product.currency) : "N/A"}
                      </td>
                      <td className="px-3 py-2">
                        {product.platforms_linked.length === 0 ? (
                          <span className="text-gray-400">No links</span>
                        ) : (
                          <div className="space-y-1">
                            {product.platforms_linked.map((link, i) => {
                              const drift =
                                link.external_price != null && product.current_price != null
                                  ? Math.abs(link.external_price - product.current_price)
                                  : null;
                              const hasDrift = drift != null && drift > 0.01;

                              return (
                                <div key={i} className="flex items-center gap-1.5">
                                  <span
                                    className={`inline-block w-20.5 px-1.5 py-0.5 rounded text-center text-[10px] font-medium ${
                                      link.would_push
                                        ? "bg-green-100 text-green-700"
                                        : "bg-red-100 text-red-700"
                                    }`}
                                  >
                                    {displayPlatform(link.platform)}
                                  </span>
                                  <span className="font-medium text-gray-700">
                                    {link.external_price != null
                                      ? formatCurrency(link.external_price, link.currency)
                                      : "—"}
                                  </span>
                                  {hasDrift && (
                                    <span className="text-[10px] font-medium text-red-600 bg-red-50 px-1 py-0.5 rounded">
                                      {link.external_price! > product.current_price!
                                        ? "+"
                                        : "−"}
                                      {formatCurrency(drift!, link.currency)}
                                    </span>
                                  )}
                                  {!hasDrift && link.external_price != null && (
                                    <span className="text-[10px] text-green-600">✓</span>
                                  )}
                                </div>
                              );
                            })}
                          </div>
                        )}
                      </td>
                      <td className="px-3 py-2">
                        {product.platforms_linked.length === 0 ? (
                          <span className="text-gray-400">Unlinked</span>
                        ) : product.platforms_linked.every(
                            (l) =>
                              l.would_push &&
                              l.external_price != null &&
                              product.current_price != null &&
                              Math.abs(l.external_price - product.current_price) <= 0.01
                          ) ? (
                          <span className="text-green-600">✓ Synced</span>
                        ) : product.platforms_linked.some(
                            (l) =>
                              l.external_price != null &&
                              product.current_price != null &&
                              Math.abs(l.external_price - product.current_price) > 0.01
                          ) ? (
                          <span className="text-red-600 font-medium">Drift</span>
                        ) : (
                          <span className="text-yellow-600">
                            {product.active_push_targets}/{product.total_platforms}
                          </span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        </div>
      )}
    </div>
  );
}



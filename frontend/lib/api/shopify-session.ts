// frontend/lib/api/shopify-session.ts

/**
 * The two calls that carry the raw Shopify ID token of App Bridge (BUG-902's frontend half,
 * design R9 4.5), and the readers of their error answers.
 *
 * The ID token goes to exactly these two backend routes and nowhere else. It is sent with the API
 * client's per-request `bearer` option: as the Authorization header of that one request, never
 * stored, never put into the bearer slot, and its 401 comes back as it is (no session refresh,
 * no "session lost"). In embedded mode the embedded session is not renewed before these calls:
 * the exchange IS the renewal (lib/auth/embedded-session.ts).
 */

import { apiClient, ApiError } from './client';
import type { ShopifyCallFailure } from '@/lib/domain/embedded-session';
import type { ShopifyInstallStartResponse, ShopifySessionResponse } from '@/types/shopify-session';

export type {
  ShopifyInstallStartErrorCode,
  ShopifyInstallStartErrorDetail,
  ShopifyInstallStartResponse,
  ShopifySessionErrorCode,
  ShopifySessionErrorDetail,
  ShopifySessionResponse,
} from '@/types/shopify-session';

export const SHOPIFY_SESSION_ENDPOINT = '/api/v1/auth/shopify/session';
export const SHOPIFY_INSTALL_START_ENDPOINT = '/api/v1/integrations/shopify/install/session';

/** An empty token would go out with no Authorization header at all. */
function requireIdToken(idToken: string): void {
  if (typeof idToken !== 'string' || idToken === '') {
    throw new TypeError('A Shopify ID token is required.');
  }
}

/**
 * POST /api/v1/auth/shopify/session: exchange a Shopify ID token for the app JWT of the account
 * the shop is linked to. Resolves with the 200 body; rejects with the client's ApiError (its
 * `details` hold the error body: read it with shopifyErrorDetailOf / refusalOf). Stores nothing.
 */
export async function exchangeShopifySession(idToken: string, signal?: AbortSignal): Promise<ShopifySessionResponse> {
  requireIdToken(idToken);
  return apiClient<ShopifySessionResponse>(SHOPIFY_SESSION_ENDPOINT, { method: 'POST', bearer: idToken, signal });
}

/**
 * POST /api/v1/integrations/shopify/install/session: prepare OAuth for the shop of the ID token
 * and answer Shopify's authorize page, which the app then opens at top level. `retry` sends
 * `retry=1`, which a person's "Try again" sends: without it the backend refuses a start right
 * after an attempt that just ended (409 SHOPIFY_CONNECT_JUST_FAILED), so that a failing callback
 * cannot loop between the admin and Shopify.
 */
export async function startEmbeddedInstall(
  idToken: string,
  retry: boolean,
  signal?: AbortSignal
): Promise<ShopifyInstallStartResponse> {
  requireIdToken(idToken);
  return apiClient<ShopifyInstallStartResponse>(SHOPIFY_INSTALL_START_ENDPOINT, {
    method: 'POST',
    bearer: idToken,
    params: retry ? { retry: '1' } : undefined,
    signal,
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// Reading an error answer
// ─────────────────────────────────────────────────────────────────────────────

/** The structured detail of a refusal, as far as this app reads it. */
export interface ShopifyErrorDetail {
  error_code: string;
  message?: unknown;
  /** The exchange's 409 SHOP_NOT_LINKED only: a UUID or null; checked by the reader of it. */
  claim_integration_id?: unknown;
}

/** Type guard: an object with a non-empty string `error_code` (the backend's structured detail). */
export function isShopifyErrorDetail(value: unknown): value is ShopifyErrorDetail {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const code = (value as Record<string, unknown>).error_code;
  return typeof code === 'string' && code !== '';
}

/**
 * The structured detail of an ApiError's body (ApiError.details): under `detail`, else under
 * `error`, where the backend repeats it. Null for anything else: a text detail, no body, or an
 * error that is not the client's ApiError.
 */
export function shopifyErrorDetailOf(error: unknown): ShopifyErrorDetail | null {
  if (!(error instanceof ApiError)) return null;
  const body = error.details;
  if (!body || typeof body !== 'object' || Array.isArray(body)) return null;
  const { detail, error: repeated } = body as Record<string, unknown>;
  if (isShopifyErrorDetail(detail)) return detail;
  if (isShopifyErrorDetail(repeated)) return repeated;
  return null;
}

/**
 * How one of the two calls failed, for lib/domain/embedded-session.ts (ShopifyCallFailure):
 * - `refused`: the backend answered with an error status; `errorCode` and `claimIntegrationId`
 *   come from the structured detail (null / undefined without one, as for a 429);
 * - `no_answer`: no answer was read (the network, an abort: the client's ApiError status 0), or
 *   the error is not the client's.
 */
export function refusalOf(error: unknown): ShopifyCallFailure {
  if (!(error instanceof ApiError) || error.status <= 0) return { kind: 'no_answer' };
  const detail = shopifyErrorDetailOf(error);
  return {
    kind: 'refused',
    status: error.status,
    errorCode: detail?.error_code ?? null,
    claimIntegrationId: detail?.claim_integration_id,
  };
}

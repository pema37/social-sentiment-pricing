// frontend/types/shopify-session.ts

/**
 * Sign-in from inside the Shopify admin (BUG-902, design R9 4.5): the answers of
 *
 *   POST /api/v1/auth/shopify/session                 backend/api/v1/routes/auth_shopify.py
 *   POST /api/v1/integrations/shopify/install/session backend/api/v1/routes/integrations/shopify_install.py
 *
 * as the backend gives them (the agreed interface of round 10). Both take the Shopify ID token of
 * App Bridge as `Authorization: Bearer`, no body and no cookie. An error answer's body is the
 * backend's HTTPException body (backend/core/exception_handlers.py): the structured detail sits
 * under `detail` (and again under `error`), and the API client keeps the whole body in
 * ApiError.details.
 */

import type { IntegrationStatus } from './integration';

// ─────────────────────────────────────────────────────────────────────────────
// The exchange: POST /api/v1/auth/shopify/session
// ─────────────────────────────────────────────────────────────────────────────

/**
 * 200: an ActualPrice access token (the app JWT) of the account the shop is linked to. No cookie
 * is set and there is no refresh token: a new Shopify ID token is the way to a new one.
 */
export interface ShopifySessionResponse {
  /** The app JWT, `expires_in` seconds long. Held only in memory (lib/auth/embedded-session.ts). */
  access_token: string;
  token_type: 'bearer';
  /** Seconds; 300 today. */
  expires_in: number;
  /** The shop host of the verified ID token, e.g. "cool-store.myshopify.com". */
  shop: string;
  /** The integration that links the shop to the account (a UUID). */
  integration_id: string;
  integration_status: IntegrationStatus;
  /** True when the linked integration needs a new token (a reconnect at top level). */
  needs_reconnect: boolean;
  /**
   * An integration nobody owns that holds a newer token of the shop, which the linked account
   * can claim (a UUID), or null.
   */
  claim_integration_id: string | null;
}

/** The `error_code` of each refusal of the exchange. */
export type ShopifySessionErrorCode =
  /** 401: no bearer token, or one that fails verification. */
  | 'SHOPIFY_SESSION_INVALID'
  /** 503: the app's Shopify client ID or client secret is not set. */
  | 'SHOPIFY_SESSION_UNAVAILABLE'
  /**
   * 409: no account is linked to the shop, or the one that connected it last has disconnected it;
   * `claim_integration_id` names an install to claim, or is null.
   */
  | 'SHOP_NOT_LINKED'
  /** 409: more than one account connected the shop, and their token pairs do not tell which did so last. */
  | 'SHOP_LINK_AMBIGUOUS'
  /** 403: the linked account was deactivated. */
  | 'ACCOUNT_INACTIVE'
  /** 403: the linked account is an administrator's, which never opens inside Shopify. */
  | 'ADMIN_ACCOUNT';

/** The structured `detail` of a refusal of the exchange. */
export interface ShopifySessionErrorDetail {
  /** A fixed text for the merchant. */
  message: string;
  error_code: ShopifySessionErrorCode;
  /** Only with SHOP_NOT_LINKED: the unowned integration to claim (a UUID), or null. */
  claim_integration_id?: string | null;
}

// ─────────────────────────────────────────────────────────────────────────────
// The install start: POST /api/v1/integrations/shopify/install/session[?retry=1]
// ─────────────────────────────────────────────────────────────────────────────

/** 200: Shopify's authorize page, to open at top level with open(url, '_top'). */
export interface ShopifyInstallStartResponse {
  /** https://admin.shopify.com/store/<name>/oauth/authorize?... */
  authorization_url: string;
}

/**
 * The `error_code` of each refusal of the install start: the exchange's own 401 and 503 (the
 * same ID-token check), and 409 SHOPIFY_CONNECT_JUST_FAILED when an attempt to connect the shop
 * has just ended and `retry=1` was not sent. (A 429 and a 400 for a shop that is not a shop host
 * carry no code.)
 */
export type ShopifyInstallStartErrorCode =
  | 'SHOPIFY_SESSION_INVALID'
  | 'SHOPIFY_SESSION_UNAVAILABLE'
  | 'SHOPIFY_CONNECT_JUST_FAILED';

/** The structured `detail` of a refusal of the install start. */
export interface ShopifyInstallStartErrorDetail {
  message: string;
  error_code: ShopifyInstallStartErrorCode;
}

// ─────────────────────────────────────────────────────────────────────────────
// App Bridge (the CDN script's global, window.shopify)
// ─────────────────────────────────────────────────────────────────────────────

/** What this app reads of App Bridge's global `shopify`. */
export interface ShopifyAppBridge {
  /** A new Shopify ID token (one minute long). */
  idToken?: () => Promise<string>;
  /** The app's configuration as App Bridge read it; `shop` is the shop host. */
  config?: {
    shop?: string;
  };
}

declare global {
  interface Window {
    /** App Bridge, once its script has loaded (inside the Shopify admin only). */
    shopify?: ShopifyAppBridge;
  }
}

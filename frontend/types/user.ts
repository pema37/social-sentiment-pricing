// User domain types
// AUTO-SYNCED with backend via openapi-typescript
// Last synced: 2026-01-08
// Source: components["schemas"]["UserResponse"], RegisterRequest, etc.

// ============================================
// USER TYPES
// ============================================

/**
 * User response from /auth/me and other endpoints
 * Matches: components["schemas"]["UserResponse"]
 *
 * FIXED (2026-12-11, BUG-482): declared is_superuser, which the backend never sends, and no
 * role, which it always sends: pages that gated on is_superuser let nobody in.
 */
export interface User {
  id: string;
  email: string;
  full_name: string | null;
  /**
   * "ADMIN" or "USER" (backend models/user.py, default "USER"). An admin is role "ADMIN",
   * compared exactly, as the backend's admin check does (core/deps.py require_admin).
   * GET /auth/me always sends it; optional only so that User objects written without it still
   * type-check. No role is no admin.
   */
  role?: string;
  is_active: boolean;
  /**
   * Whether the address was confirmed with the link sent to it: alert emails go out only then
   * (BUG-914). Optional because an older backend does not send it, which is not "no".
   */
  email_verified?: boolean;
  /**
   * @deprecated The backend has no such field and never sends it: an admin is role "ADMIN".
   * Optional only so that User objects written with it still type-check.
   */
  is_superuser?: boolean;
  created_at: string;
  updated_at: string | null;
}

// ============================================
// AUTH REQUEST TYPES
// ============================================

/**
 * Login request payload
 * Matches: components["schemas"]["LoginRequest"]
 */
export interface LoginCredentials {
  email: string;
  password: string;
}

/**
 * Register request payload
 * Matches: components["schemas"]["RegisterRequest"]
 */
export interface RegisterCredentials {
  email: string;
  password: string;
  full_name?: string | null;
}

/**
 * Forgot password request
 * Matches: components["schemas"]["ForgotPasswordRequest"]
 */
export interface ForgotPasswordRequest {
  email: string;
}

/**
 * Reset password request
 * Matches: components["schemas"]["ResetPasswordRequest"]
 */
export interface ResetPasswordRequest {
  token: string;
  new_password: string;
}

/**
 * Refresh token request
 * Matches: components["schemas"]["RefreshRequest"]
 */
export interface RefreshRequest {
  refresh_token: string;
}

// ============================================
// AUTH RESPONSE TYPES
// ============================================

/**
 * Token response from login/refresh
 * Matches: components["schemas"]["TokenResponse"]
 */
export interface AuthTokens {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
}

// ============================================
// PROFILE UPDATE TYPES
// ============================================

/**
 * Update profile request
 */
export interface UpdateProfileRequest {
  full_name?: string | null;
  email?: string | null;
  /** The account's current password: needed with a new email address, never sent otherwise. */
  current_password?: string;
}

/**
 * Change password request
 */
export interface ChangePasswordRequest {
  current_password: string;
  new_password: string;
}

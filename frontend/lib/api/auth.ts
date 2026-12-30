// frontend/lib/api/auth.ts

/**
 * Auth API functions.
 * 
 * PATCHED (2025-01-07): Updated LoginResponse to include refresh_token.
 */

import { api, apiClient } from './client';
import type { User, UpdateProfileRequest, ChangePasswordRequest } from '@/types';

/** How long Sign Out lets POST /auth/logout take before giving up on it. */
export const LOGOUT_TIMEOUT_MS = 5000;

export interface LoginResponse {
  access_token: string;
  refresh_token?: string;  // NEW: Refresh token from backend
  token_type: string;
}

export interface RegisterResponse {
  id: string;
  email: string;
}

/** The answer of the password-reset endpoints: a message only. */
export interface MessageResponse {
  message: string;
}

/** The answer to a request for the confirmation email: it went out, or there is nothing to confirm. */
export interface EmailConfirmationResponse {
  status: 'sent' | 'already_confirmed';
}

export const authApi = {
  // Authentication
  login: (email: string, password: string) =>
    api.post<LoginResponse>('/api/v1/auth/login', { email, password }),

  register: (email: string, password: string, fullName: string) =>
    api.post<RegisterResponse>('/api/v1/auth/register', {
      email,
      password,
      full_name: fullName,
    }),

  me: () => api.get<User>('/api/v1/auth/me'),

  // The account of an access token that is not the session's (the linking card inside the Shopify
  // admin): sent for this one request, never stored.
  accountOf: (accessToken: string) =>
    apiClient<User>('/api/v1/auth/me', { method: 'GET', bearer: accessToken }),

  // Clear the httpOnly session cookies: only the backend can (Set-Cookie on the answer).
  // Bounded: a stalled request is aborted after LOGOUT_TIMEOUT_MS.
  logout: () =>
    apiClient<{ message: string }>('/api/v1/auth/logout', {
      method: 'POST',
      signal: AbortSignal.timeout(LOGOUT_TIMEOUT_MS),
    }),

  // NEW: Refresh tokens
  refresh: (refreshToken: string) =>
    api.post<LoginResponse>('/api/v1/auth/refresh', { refresh_token: refreshToken }),

  // Password reset (BUG-352). The backend answers the same for every address; it e-mails a
  // link to /reset-password?token=... when the address has an active account.
  forgotPassword: (email: string) =>
    api.post<MessageResponse>('/api/v1/auth/forgot-password', { email }),

  // The token goes in the body, never in a URL. Every refusal of the token is a 400.
  resetPassword: (token: string, newPassword: string) =>
    api.post<MessageResponse>('/api/v1/auth/reset-password', { token, new_password: newPassword }),

  // Confirming the email address (BUG-914). As above: the token goes in the body, and every
  // refusal of it is a 400. It needs no session.
  confirmEmail: (token: string) =>
    api.post<MessageResponse>('/api/v1/auth/confirm-email', { token }),

  // Emails the signed-in account the link that confirms its address.
  sendEmailConfirmation: () =>
    api.post<EmailConfirmationResponse>('/api/v1/users/me/email-confirmation'),

  // Profile management
  updateProfile: (data: UpdateProfileRequest) =>
    api.patch<User>('/api/v1/users/me', data),

  changePassword: (data: ChangePasswordRequest) =>
    api.post<{ message: string }>('/api/v1/users/me/change-password', data),
};



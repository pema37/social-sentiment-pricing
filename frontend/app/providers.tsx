'use client'
import { useState, ReactNode } from 'react'
import { QueryClient, QueryClientProvider, QueryCache, MutationCache } from '@tanstack/react-query'
import { ReactQueryDevtools } from '@tanstack/react-query-devtools'
import { WagmiProvider } from 'wagmi'
import { RainbowKitProvider, darkTheme } from '@rainbow-me/rainbowkit'
import { wagmiConfig } from '@/lib/web3/config'
import { Toaster } from '@/components/ui/Toaster'
import { loginPathFor } from '@/lib/domain/redirects'
import { isEmbeddedSession } from '@/lib/auth/embedded-session'
import { useClearQueryCacheOnUserChange } from '@/lib/hooks/use-auth'
import { colors } from '@/lib/theme'
import { toast, Toaster as SonnerToaster } from 'sonner'
import {
  isAuthError,
  isExpiredError,
  getErrorMessage,
  parseApiError,
} from '@/lib/api/errors'

import '@rainbow-me/rainbowkit/styles.css'

interface ProvidersProps {
  children: ReactNode
}

/**
 * Redirect to login on auth failures.
 * Stores current path so login page can redirect back after sign-in.
 *
 * CHANGED (2026-12-21, R10-D1; BUG-902's frontend half, design R9 4.6): never inside the Shopify
 * admin (embedded mode). The page lives in the admin's frame there, where /login would show the
 * app's own sign-in page; the API client has already ended the embedded session
 * (lib/auth/embedded-session.ts), and the embedded gate shows its state and what to do.
 */
function handleAuthFailure() {
  if (isEmbeddedSession()) return
  // Avoid redirect loops if already on login page
  if (typeof window !== 'undefined' && !window.location.pathname.startsWith('/login')) {
    // Redirect to login, asking it to come back here afterwards (with the query
    // string: /integrations/claim needs its integration_id).
    window.location.href = loginPathFor(window.location.pathname + window.location.search)
  }
}

/**
 * What the app-wide mutation handler reads of a failed mutation: its options (the hook's
 * useMutation options) and its meta. A structural type, so that tests can pass a plain object.
 */
export interface FailedMutation {
  options: { onError?: unknown }
  meta?: Record<string, unknown>
}

/**
 * A mutation's `meta` key that asks for the app-wide error toast:
 * `useMutation({ ..., meta: { toastErrors: true } })`. Give it to a mutation whose screens show
 * nothing when it fails (no inline role="alert", no form message, no toast of their own from a
 * per-call onError or a catch around mutateAsync). A mutation without it is not toasted here.
 */
export const TOAST_ERRORS_META = 'toastErrors'

/**
 * True when the app-wide handler toasts a failed mutation: its meta asks for it
 * (TOAST_ERRORS_META) and its hook has no onError of its own (React Query calls this cache's
 * onError first, then the hook's: both run, so a hook that shows its error would show it twice).
 *
 * FIXED (2026-12-16, R8-F1): every failed mutation was toasted here, also those whose hook
 * toasts in its own onError and those whose screen shows the error inline (the password forms,
 * the payments cards, KeywordsManager, the diagnostic panel, the reconnect button). Sonner's
 * <Toaster /> was not mounted, so none of these toasts showed; with it mounted they would all
 * have doubled. The toast is opt-in, so that a screen that shows its own error never needs a
 * flag, in whichever session's file it lives.
 */
export function shouldToastMutationError(mutation: FailedMutation): boolean {
  if (typeof mutation.options.onError === 'function') return false
  return mutation.meta?.[TOAST_ERRORS_META] === true
}

/**
 * Global error handler for queries and mutations.
 * - A failed authentication (401: isAuthError) → redirect to login (standalone mode only; inside
 *   the Shopify admin nothing navigates: handleAuthFailure)
 * - Queries: nothing else (each screen shows its own query error)
 * - Mutations: a toast with the human-readable message, for a mutation that asks for it and
 *   has no onError of its own (shouldToastMutationError)
 *
 * FIXED (2026-12-16, R8-F1): any 410, or the code RECOMMENDATION_EXPIRED (isExpiredError),
 * also sent the merchant to the login page. The backend answers 410 only for a price
 * recommendation that expired (api/v1/routes/pricing/_helpers.py, approve/reject/apply): a
 * business answer, not a session problem. The session is checked by get_current_user
 * (backend/core/deps.py), which answers 401; lib/api/client.ts refreshes the session on a 401
 * and signs out only when that fails. Latent until now: lib/api/pricing.ts rethrows the
 * approve/reject/apply errors without their status (parseApprovalError), so no 410 reached this
 * handler; a future caller that kept the status would have signed the merchant out.
 */
function handleGlobalError(error: unknown, mutation?: FailedMutation) {
  if (isAuthError(error)) {
    handleAuthFailure()
    return
  }

  // For queries, only toast on non-retryable errors to avoid spamming
  // during transient failures that will be retried
  if (!mutation) return

  if (!shouldToastMutationError(mutation)) return
  toast.error(getErrorMessage(error))
}

/**
 * Retry logic: skip retries on errors that won't resolve by trying again.
 * - 401/403: auth problem, retrying won't help
 * - 404: resource doesn't exist
 * - 422: validation error, same payload will fail again
 * - Everything else: retry up to 2 times
 */
function shouldRetry(failureCount: number, error: unknown): boolean {
  if (isAuthError(error) || isExpiredError(error)) return false

  const parsed = parseApiError(error)
  const status = parsed.status

  // Don't retry client errors that won't change
  if (status === 403 || status === 404 || status === 422) return false

  // Retry retryable errors (5xx, network) up to 2 times
  return failureCount < 2
}

export function Providers({ children }: ProvidersProps) {
  const [queryClient] = useState(() => new QueryClient({
    queryCache: new QueryCache({
      onError: (error) => handleGlobalError(error),
    }),
    mutationCache: new MutationCache({
      onError: (error, _variables, _onMutateResult, mutation) => handleGlobalError(error, mutation),
    }),
    defaultOptions: {
      queries: {
        staleTime: 60 * 1000,
        refetchOnWindowFocus: true,
        refetchOnReconnect: true,
        retry: shouldRetry,
      },
      mutations: {
        retry: false, // Mutations never auto-retry
      },
    },
  }))

  // The cache belongs to the signed-in account: a different user signing in on this tab
  // starts from an empty cache (Sign Out clears it too).
  useClearQueryCacheOnUserChange(queryClient)

  return (
    <WagmiProvider config={wagmiConfig}>
      <QueryClientProvider client={queryClient}>
        <RainbowKitProvider
          theme={darkTheme({
            accentColor: '#10b981',
            accentColorForeground: 'white',
            borderRadius: 'medium',
            fontStack: 'system',
          })}
          modalSize="compact"
          appInfo={{
            appName: 'ActualPrice',
          }}
        >
          {children}
          {/* Two toast systems, each mounted once (BUG-498): the store toasts of
              lib/hooks/use-toast (bottom right), and sonner's, which the app-wide mutation
              toast and a dozen screens use (top right, so that the two never cover each
              other). app/layout.tsx mounted the store Toaster a second time. */}
          <Toaster />
          <SonnerToaster
            position="top-right"
            closeButton
            containerAriaLabel="Alerts"
            toastOptions={{
              style: {
                background: colors.background.white,
                color: colors.text.title,
                borderColor: colors.border.default,
              },
            }}
          />
          <ReactQueryDevtools initialIsOpen={false} />
        </RainbowKitProvider>
      </QueryClientProvider>
    </WagmiProvider>
  )
}

export default Providers


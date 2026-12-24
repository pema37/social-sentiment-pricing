'use client';

// frontend/components/features/integrations/ClaimConfirmation.tsx
//
// The confirmation behind /integrations/claim (app/(dashboard)/integrations/claim/page.tsx).
// A link to this page names a store connection nobody owns yet (?integration_id=...): an
// install completed while signed out, or a connection the callback kept for a claim.
//
// SECURITY (2026-12-01): the page used to claim it as soon as it loaded, so a link with the
// id of someone else's store attached that store to whoever opened it. It now shows the store
// and the account the backend names for that id (never a value from the link) and claims only
// when the merchant confirms. An id that is not a UUID is never put into a request path.
//
// SECURITY (2026-12-01, follow-up): the confirmation counts only a click the merchant could
// see coming. A page of another site can bring this one up under a pop-up that closes on the
// first click of a double-click, so that the second click lands on "Connect store"
// (DoubleClickjacking). So the button is enabled only once the confirmation has been shown in
// the focused, visible window for ARM_DELAY_MS without a break (the window losing focus or
// being hidden starts the count again), and it claims only after the pointer moved, the screen
// was touched or a key was pressed (not held down from before) on this page since then. In a
// frame (another page around this one) there is no "Connect store" at all: every real claim
// arrives in a window of its own (the redirect after OAuth), so a framed copy offers to open
// one.

import { useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { ApiError } from '@/lib/api/client';
import { claimIntegration, getClaimPreview, type ClaimPreview } from '@/lib/api/integrations';

type ClaimStatus = 'loading' | 'confirm' | 'claiming' | 'success' | 'error';

const INTEGRATION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
/** The integration id named in a claim link, or null when it is not a UUID (never put into a request path). */
export function integrationIdFromLink(linked: string | null): string | null {
  return linked !== null && INTEGRATION_ID.test(linked) ? linked : null;
}

const MISSING_ID = 'Missing integration ID. Please try connecting your store again.';
const NOT_CLAIMABLE =
  'This store connection was not found or is already linked to an account. Please connect your store again from Integrations.';
const PLATFORM_NAMES: Record<string, string> = { shopify: 'Shopify', woocommerce: 'WooCommerce' };
// How long the confirmation must have been in front of the merchant before it can be clicked.
const ARM_DELAY_MS = 1000;

export function ClaimFlow({ integrationId }: { integrationId: string | null }) {
  const router = useRouter();
  const [status, setStatus] = useState<ClaimStatus>(integrationId ? 'loading' : 'error');
  const [errorMessage, setErrorMessage] = useState(integrationId ? '' : MISSING_ID);
  const [preview, setPreview] = useState<ClaimPreview | null>(null);
  const [framed, setFramed] = useState(false);

  useEffect(() => {
    if (!integrationId) return;
    let current = true;
    getClaimPreview(integrationId).then(
      (found) => {
        if (!current) return;
        setPreview(found);
        setFramed(isFramed());
        setStatus('confirm');
      },
      (err: unknown) => {
        if (!current) return;
        setErrorMessage(err instanceof ApiError && err.status === 404 ? NOT_CLAIMABLE : errorText(err));
        setStatus('error');
      }
    );
    return () => {
      current = false;
    };
  }, [integrationId]);

  // Only reachable from the confirmation, which the first click replaces with 'claiming'.
  async function confirmClaim() {
    if (!integrationId || !preview) return;
    setStatus('claiming');
    try {
      await claimIntegration(integrationId);
      setStatus('success');
      await new Promise(resolve => setTimeout(resolve, 1500));
      const query = new URLSearchParams({ connected: 'true', integration_id: integrationId, platform: preview.platform });
      router.push(`/integrations?${query.toString()}`);
    } catch (err: unknown) {
      setStatus('error');
      setErrorMessage(errorText(err));
    }
  }

  const platformName = preview ? (PLATFORM_NAMES[preview.platform] ?? preview.platform) : 'Shopify';

  return (
    <div className="flex min-h-[60vh] items-center justify-center">
      <div className="w-full max-w-md rounded-lg border border-gray-200 bg-white p-8 shadow-sm text-center">

        {status === 'loading' && (
          <>
            <Spinner />
            <h2 className="mt-4 text-lg font-medium text-gray-900">Checking your store connection</h2>
            <p className="mt-2 text-sm text-gray-500">Just a moment...</p>
          </>
        )}

        {status === 'confirm' && preview && (
          <>
            <h2 className="text-lg font-medium text-gray-900">Connect this store to your account?</h2>
            <p className="mt-4 text-sm text-gray-600">{platformName} store</p>
            <p className="mt-1 break-all text-base font-semibold text-gray-900">{preview.shop_domain}</p>
            <p className="mt-4 text-sm text-gray-600">will be linked to the account</p>
            <p className="mt-1 break-all text-base font-semibold text-gray-900">{preview.account_email}</p>
            <p className="mt-4 text-xs text-gray-500">
              Only continue if you connected this store yourself. If you did not, choose Cancel.
            </p>
            {framed ? (
              <OpenInItsOwnWindow integrationId={integrationId} onCancel={() => router.push('/integrations')} />
            ) : (
              <ConfirmActions onConfirm={confirmClaim} onCancel={() => router.push('/integrations')} />
            )}
          </>
        )}

        {status === 'claiming' && (
          <>
            <Spinner />
            <h2 className="mt-4 text-lg font-medium text-gray-900">
              Linking your store
            </h2>
            <p className="mt-2 text-sm text-gray-500">
              Just a moment while we connect your {platformName} store to your account...
            </p>
          </>
        )}

        {status === 'success' && (
          <>
            <SuccessIcon />
            <h2 className="mt-4 text-lg font-medium text-gray-900">
              Store connected!
            </h2>
            <p className="mt-2 text-sm text-gray-500">
              Your {platformName} store has been linked to your account.
            </p>
            <p className="mt-4 text-xs text-gray-400">
              Redirecting to integrations...
            </p>
          </>
        )}

        {status === 'error' && (
          <>
            <ErrorIcon />
            <h2 className="mt-4 text-lg font-medium text-gray-900">
              Connection failed
            </h2>
            <p className="mt-2 text-sm text-red-600">{errorMessage}</p>
            <button
              onClick={() => router.push('/integrations')}
              className="mt-6 inline-flex items-center rounded-md bg-indigo-600 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-700"
            >
              Go to Integrations
            </button>
          </>
        )}

      </div>
    </div>
  );
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : 'Failed to link your store. Please try again.';
}

/** True when another page has this one in a frame. */
function isFramed(): boolean {
  try {
    return window.self !== window.top;
  } catch {
    return true;
  }
}

const BUTTON_SECONDARY =
  'inline-flex items-center rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50';
const BUTTON_PRIMARY =
  'inline-flex items-center rounded-md bg-indigo-600 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50';

/**
 * Cancel, and "Connect store" with the guard described at the top of the file: disabled until
 * the confirmation has been shown in the focused, visible window for ARM_DELAY_MS without a
 * break, then acting only on a click after the pointer moved, the screen was touched or a key
 * was pressed on this page.
 *
 * Exported (R10-D2) for the store link inside the Shopify admin
 * (components/features/embedded/EmbeddedClaim.tsx), which claims with a token the merchant
 * signed in for in the frame, never with an ambient cookie session; unchanged otherwise.
 */
export function ConfirmActions({ onConfirm, onCancel }: { onConfirm: () => void; onCancel: () => void }) {
  const [armed, setArmed] = useState(false);
  const [nudged, setNudged] = useState(false);
  // Set by the listeners below: armed, and the merchant has used the page since.
  const meant = useRef(false);

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let armedNow = false;
    const arm = () => {
      timer = undefined;
      armedNow = true;
      setArmed(true);
    };
    const startCounting = () => {
      if (armedNow || timer !== undefined) return;
      if (document.visibilityState === 'visible' && document.hasFocus()) timer = setTimeout(arm, ARM_DELAY_MS);
    };
    const disarm = () => {
      clearTimeout(timer);
      timer = undefined;
      armedNow = false;
      meant.current = false;
      setArmed(false);
    };
    const onVisibilityChange = () => (document.visibilityState === 'visible' ? startCounting() : disarm());
    const noteUse = () => {
      if (armedNow) meant.current = true;
    };
    // A finger or a pen has no pointer that moves before it taps: once armed, the tap counts.
    // A mouse button press does not (the second click of a double-click is one).
    const noteTouch = (event: PointerEvent) => {
      if (event.pointerType === 'touch' || event.pointerType === 'pen') noteUse();
    };
    // A key pressed after arming, not one held down since before (its repeats).
    const noteKey = (event: KeyboardEvent) => {
      if (!event.repeat) noteUse();
    };

    startCounting();
    window.addEventListener('focus', startCounting);
    window.addEventListener('blur', disarm);
    document.addEventListener('visibilitychange', onVisibilityChange);
    document.addEventListener('pointermove', noteUse, true);
    document.addEventListener('pointerdown', noteTouch, true);
    document.addEventListener('keydown', noteKey, true);
    return () => {
      clearTimeout(timer);
      window.removeEventListener('focus', startCounting);
      window.removeEventListener('blur', disarm);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      document.removeEventListener('pointermove', noteUse, true);
      document.removeEventListener('pointerdown', noteTouch, true);
      document.removeEventListener('keydown', noteKey, true);
    };
  }, []);

  function confirmIfMeant() {
    if (!meant.current) {
      setNudged(true);
      return;
    }
    onConfirm();
  }

  return (
    <>
      <div className="mt-6 flex justify-center gap-3">
        <button type="button" onClick={onCancel} className={BUTTON_SECONDARY}>
          Cancel
        </button>
        <button type="button" disabled={!armed} onClick={confirmIfMeant} className={BUTTON_PRIMARY}>
          Connect store
        </button>
      </div>
      {nudged && (
        <p className="mt-3 text-xs text-gray-500">Move the pointer onto Connect store and click it again.</p>
      )}
    </>
  );
}

/** In a frame: no "Connect store", a link that opens this page in a window of its own instead. */
function OpenInItsOwnWindow({ integrationId, onCancel }: { integrationId: string | null; onCancel: () => void }) {
  const ownWindow = `/integrations/claim?integration_id=${encodeURIComponent(integrationId ?? '')}`;
  return (
    <>
      <p className="mt-4 text-xs text-gray-500">
        This page is shown inside another page. To connect the store, open it in a window of its own.
      </p>
      <div className="mt-6 flex justify-center gap-3">
        <button type="button" onClick={onCancel} className={BUTTON_SECONDARY}>
          Cancel
        </button>
        <a href={ownWindow} target="_blank" rel="noopener noreferrer" className={BUTTON_PRIMARY}>
          Open in a new window
        </a>
      </div>
    </>
  );
}

export function Spinner() {
  return (
    <div className="mx-auto h-12 w-12">
      <svg
        className="animate-spin text-indigo-600"
        xmlns="http://www.w3.org/2000/svg"
        fill="none"
        viewBox="0 0 24 24"
      >
        <circle
          className="opacity-25"
          cx="12"
          cy="12"
          r="10"
          stroke="currentColor"
          strokeWidth="4"
        />
        <path
          className="opacity-75"
          fill="currentColor"
          d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
        />
      </svg>
    </div>
  );
}

function SuccessIcon() {
  return (
    <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-green-100">
      <svg
        className="h-6 w-6 text-green-600"
        fill="none"
        viewBox="0 0 24 24"
        stroke="currentColor"
        strokeWidth={2}
      >
        <path strokeLinecap="round" strokeLinejoin="round" d="M5 13l4 4L19 7" />
      </svg>
    </div>
  );
}

function ErrorIcon() {
  return (
    <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-red-100">
      <svg
        className="h-6 w-6 text-red-600"
        fill="none"
        viewBox="0 0 24 24"
        stroke="currentColor"
        strokeWidth={2}
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          d="M6 18L18 6M6 6l12 12"
        />
      </svg>
    </div>
  );
}

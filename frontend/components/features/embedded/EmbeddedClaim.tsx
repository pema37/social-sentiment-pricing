'use client';

// frontend/components/features/embedded/EmbeddedClaim.tsx
//
// The confirmation of a claim inside the Shopify admin (design R9 4.4.2, steps 3 and 4): the shop
// and the account as the server named them (GET /integrations/{id}/claim), the warning of the claim
// page, what linking gives away inside the admin, and the armed button of ClaimConfirmation.tsx
// (enabled after a second in the focused window, acting only on a click the merchant could see
// coming). Unlike the claim page this one is meant for a frame: the claim is made with a token the
// merchant signed in for here (or the app's own session), never with an ambient cookie session,
// and the integration id comes from the exchange for the shop of the verified ID token, never from
// a URL. It appears only after the merchant's own step, so its heading takes the keyboard focus:
// never "Connect store", which stays behind its arming.

import { useLayoutEffect, useRef } from 'react';
import { ConfirmActions } from '@/components/features/integrations/ClaimConfirmation';
import type { ClaimPreview } from '@/lib/api/integrations';
import { CLAIM_PAGE_WARNING, SHARED_ACCOUNT_WARNING } from './gate-content';
import { StepText, moveFocusTo } from './step-focus';

const PLATFORM_NAMES: Record<string, string> = { shopify: 'Shopify', woocommerce: 'WooCommerce' };

export interface EmbeddedClaimProps {
  preview: ClaimPreview;
  /** True while the claim is being made: the buttons give way to a spinner. */
  claiming: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export function EmbeddedClaim({ preview, claiming, onConfirm, onCancel }: EmbeddedClaimProps) {
  const platformName = PLATFORM_NAMES[preview.platform] ?? preview.platform;
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => {
    moveFocusTo(heading.current);
  }, []);
  return (
    <div className="text-center">
      <h3 ref={heading} tabIndex={-1} className="text-base font-medium text-gray-900">
        Link this store to the account?
      </h3>
      <p className="mt-4 text-sm text-gray-600">{platformName} store</p>
      <p className="mt-1 break-all text-base font-semibold text-gray-900">{preview.shop_domain}</p>
      <p className="mt-4 text-sm text-gray-600">will be linked to the account</p>
      <p className="mt-1 break-all text-base font-semibold text-gray-900">{preview.account_email}</p>
      <p className="mt-4 text-xs text-amber-700">{SHARED_ACCOUNT_WARNING}</p>
      <p className="mt-2 text-xs text-gray-500">{CLAIM_PAGE_WARNING}</p>
      {claiming ? (
        <StepText role="status" className="mt-6 text-sm text-gray-500">
          Linking your store...
        </StepText>
      ) : (
        <ConfirmActions onConfirm={onConfirm} onCancel={onCancel} />
      )}
    </div>
  );
}

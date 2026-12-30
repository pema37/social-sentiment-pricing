// frontend/components/features/settings/ShopifyCancelCard.tsx
'use client';

import { useId, useState } from 'react';
import { Button, Card, CardTitle } from '@/components/ui';
import { cancelTexts } from '@/lib/domain/shopify-billing';
import type { ShopifyBillingStatusResponse } from '@/types/payment';

interface ShopifyCancelCardProps {
  status: ShopifyBillingStatusResponse | undefined;
  onCancel: () => void;
  isCancelling: boolean;
}

/**
 * Cancels this store's subscription, once the merchant has confirmed what ends with it (cancelTexts).
 * The card asks itself: the page is shown in a frame of the Shopify admin, where a browser may leave
 * out confirm() without a word, and then the button would do nothing.
 */
export function ShopifyCancelCard({ status, onCancel, isCancelling }: ShopifyCancelCardProps) {
  const [isAsking, setIsAsking] = useState(false);
  const [wasKept, setWasKept] = useState(false);
  const textId = useId();
  const { description, question } = cancelTexts(status);

  return (
    <Card>
      <div className="flex items-center justify-between gap-4">
        <div>
          <CardTitle>Cancel Subscription</CardTitle>
          <p id={textId} className="text-sm text-gray-500 mt-1">
            {isAsking ? question : description}
          </p>
        </div>
        {isAsking ? (
          <div className="flex shrink-0 gap-2">
            <Button
              onClick={() => {
                setIsAsking(false);
                onCancel();
              }}
              variant="danger"
              size="sm"
              aria-describedby={textId}
            >
              Confirm
            </Button>
            {/* The focus was on the button that is gone now; from here the question is read out. */}
            <Button
              onClick={() => {
                setIsAsking(false);
                setWasKept(true);
              }}
              variant="secondary"
              size="sm"
              aria-describedby={textId}
              autoFocus
            >
              Keep Subscription
            </Button>
          </div>
        ) : (
          <Button
            onClick={() => setIsAsking(true)}
            variant="secondary"
            size="sm"
            isLoading={isCancelling}
            autoFocus={wasKept} // back from the question
            className="shrink-0 text-red-600 border-red-200 hover:bg-red-50"
          >
            Cancel Subscription
          </Button>
        )}
      </div>
    </Card>
  );
}

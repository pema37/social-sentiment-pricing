'use client';

// frontend/components/features/embedded/EmbeddedCard.tsx
//
// The one card the embedded gate shows instead of the app (design R9 4.4): a title, a fixed text,
// a spinner while something is under way, and at most one action. The classes of the former
// "Connecting to Shopify" card of app/(dashboard)/layout.tsx.

import { useId, useLayoutEffect, useRef, type ReactNode } from 'react';
import { Button } from '@/components/ui';
import { moveFocusTo } from './step-focus';

export interface EmbeddedCardProps {
  title: string;
  message: string;
  /** The shop host, shown under the title when known. */
  shop?: string | null;
  busy?: boolean;
  /** The card's one action. */
  actionLabel?: string | null;
  onAction?: () => void;
  /** 'alert' for a card that reports a problem, 'status' otherwise. */
  tone?: 'status' | 'alert';
  /**
   * True when the merchant's own action brought this card up: its title takes the keyboard focus,
   * now and when the card changes. Never on the first load (see step-focus.tsx).
   */
  takesFocus?: boolean;
  children?: ReactNode;
}

export function EmbeddedCard({
  title,
  message,
  shop = null,
  busy = false,
  actionLabel = null,
  onAction,
  tone = 'status',
  takesFocus = false,
  children,
}: EmbeddedCardProps) {
  const titleId = useId();
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => {
    if (takesFocus) moveFocusTo(heading.current);
  }, [takesFocus, title, message, actionLabel]);
  return (
    <div className="min-h-screen bg-gray-50 flex items-center justify-center px-4">
      <section
        aria-labelledby={titleId}
        className="w-full max-w-md rounded-lg border border-gray-200 bg-white p-8 text-center shadow-sm"
      >
        {busy && (
          <div
            aria-hidden="true"
            className="w-8 h-8 border-4 border-blue-600 border-t-transparent rounded-full animate-spin mx-auto mb-4"
          />
        )}
        <h2 ref={heading} id={titleId} tabIndex={-1} className="text-lg font-semibold text-gray-900">
          {title}
        </h2>
        {shop && <p className="mt-1 break-all text-sm text-gray-500">{shop}</p>}
        <p role={tone} className="mt-3 text-sm text-gray-600">
          {message}
        </p>
        {children}
        {actionLabel && onAction && (
          <Button type="button" className="mt-6" onClick={onAction}>
            {actionLabel}
          </Button>
        )}
      </section>
    </div>
  );
}

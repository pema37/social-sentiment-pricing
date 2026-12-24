'use client';

// Under a sync that missed most of a store's linked products and therefore unlinked none (BUG-574):
// the merchant says that they are gone from the store, and the next sync unlinks them.

import { useState } from 'react';

interface UnlinkMissingProductsProps {
  /** How many linked items of the store the sync missed (missingProductCount): each variant is one. */
  count: number;
  disabled: boolean;
  onConfirm: () => void;
}

const LINK_BUTTON = 'text-xs font-semibold text-red-700 underline hover:no-underline disabled:opacity-50';

export function UnlinkMissingProducts({ count, disabled, onConfirm }: UnlinkMissingProductsProps) {
  const [asked, setAsked] = useState(false);

  if (!asked) {
    return (
      <button type="button" className={LINK_BUTTON} disabled={disabled} onClick={() => setAsked(true)}>
        I removed or replaced these products
      </button>
    );
  }

  return (
    <div className="space-y-2">
      <p className="text-xs text-red-700">
        Unlink {count} store items and sync again? Each variant of a product counts as one. Your
        products stay in ActualPrice, but price changes no longer reach these items. A new item with
        the same SKU is linked instead where possible.
      </p>
      <div className="flex gap-3">
        <button type="button" className={LINK_BUTTON} disabled={disabled} onClick={onConfirm}>
          Unlink and sync
        </button>
        <button type="button" className={LINK_BUTTON} onClick={() => setAsked(false)}>
          Cancel
        </button>
      </div>
    </div>
  );
}

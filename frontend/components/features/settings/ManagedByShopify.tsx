// frontend/components/features/settings/ManagedByShopify.tsx

import { ExternalLink, Receipt } from 'lucide-react';
import { Card } from '@/components/ui';

/** Where a plan that Shopify bills is paid, in place of a payment method. */
export function ManagedByShopify() {
  return (
    <Card>
      <div className="flex items-center gap-3 text-sm text-gray-500">
        <Receipt className="w-5 h-5 text-gray-400" />
        <p>
          Billing is managed through your Shopify account.
          View invoices and receipts in your{' '}
          <a
            href="https://admin.shopify.com/settings/billing"
            target="_blank"
            rel="noopener noreferrer"
            className="text-blue-600 hover:underline"
          >
            Shopify billing settings <ExternalLink className="w-3 h-3 inline" />
          </a>
        </p>
      </div>
    </Card>
  );
}

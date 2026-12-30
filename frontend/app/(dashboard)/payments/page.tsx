'use client';

import dynamic from 'next/dynamic';
import { useRouter } from 'next/navigation';
import { SectionHeader } from '@/components/ui/SectionHeader';
import { useShopifyEmbedded } from '@/lib/context/shopify-embedded';

// Loaded only when it is shown: its wallet package reports the page's address to WalletConnect (BUG-835).
const MneePayments = dynamic(
  () => import('@/components/features/payments/MneePayments').then((payments) => payments.MneePayments),
  { ssr: false, loading: () => <p role="status" className="text-sm text-gray-500">Loading payments…</p> },
);

export default function PaymentsPage() {
  const { isEmbedded } = useShopifyEmbedded();
  const router = useRouter();

  // Inside Shopify → billing is handled through Shopify Billing API, not MNEE
  if (isEmbedded) {
    return (
      <div className="space-y-8">
        <SectionHeader
          title="Payments & Subscription"
          description="Your billing is managed through Shopify."
        />
        <div className="bg-blue-50 border border-blue-200 rounded-lg p-6 text-center">
          <p className="text-sm text-blue-800 mb-4">
            As a Shopify merchant, your subscription is managed through your Shopify account.
            View and manage your plan in billing settings.
          </p>
          <button
            onClick={() => router.push('/settings/billing')}
            className="px-4 py-2 bg-blue-600 text-white text-sm font-medium rounded-lg hover:bg-blue-700 transition-colors"
          >
            Go to Billing Settings
          </button>
        </div>
      </div>
    );
  }

  // Standalone → MNEE crypto payments on Ethereum (never shown inside Shopify)
  return <MneePayments />;
}

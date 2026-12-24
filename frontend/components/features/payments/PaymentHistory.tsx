// frontend/components/features/payments/PaymentHistory.tsx

'use client';

import { useState } from 'react';
import { Receipt, ExternalLink, Clock, CheckCircle, XCircle, AlertCircle, CircleHelp } from 'lucide-react';
import { Card } from '@/components/ui/Card';
import { useConfirmPayment, usePaymentHistory } from '@/lib/hooks/use-payments';
import { DEFAULT_PAYMENT_NETWORK, paymentNetworkOf, transactionExplorerUrl } from '@/lib/api/payments';
import type { Payment, PaymentStatus } from '@/types/payment';
import { formatLocaleDate } from '@/lib/domain/dates';

interface StatusDisplay {
  icon: React.ReactNode;
  color: string;
  label: string;
}

const STATUS_CONFIG: Record<PaymentStatus, StatusDisplay> = {
  pending: {
    icon: <Clock className="h-4 w-4" />,
    color: 'bg-yellow-100 text-yellow-700',
    label: 'Pending',
  },
  processing: {
    icon: <Clock className="h-4 w-4 animate-spin" />,
    color: 'bg-blue-100 text-blue-700',
    label: 'Processing',
  },
  confirmed: {
    icon: <CheckCircle className="h-4 w-4" />,
    color: 'bg-green-100 text-green-700',
    label: 'Confirmed',
  },
  failed: {
    icon: <XCircle className="h-4 w-4" />,
    color: 'bg-red-100 text-red-700',
    label: 'Failed',
  },
  expired: {
    icon: <AlertCircle className="h-4 w-4" />,
    color: 'bg-gray-100 text-gray-700',
    label: 'Expired',
  },
  refunded: {
    icon: <Receipt className="h-4 w-4" />,
    color: 'bg-purple-100 text-purple-700',
    label: 'Refunded',
  },
};

/**
 * How to show a payment's status. The API types it as any string, so a status missing from
 * STATUS_CONFIG gets a neutral badge with the status in words ("partially_refunded" reads
 * "Partially refunded"; no status reads "Unknown").
 * FIXED (2026-12-11, BUG-112): such a status crashed the whole payment history.
 */
function statusDisplayFor(status: unknown): StatusDisplay {
  if (typeof status === 'string' && Object.hasOwn(STATUS_CONFIG, status)) {
    return STATUS_CONFIG[status as PaymentStatus];
  }
  const words = typeof status === 'string' ? status.replace(/_+/g, ' ').trim().replace(/\s+/g, ' ') : '';
  return {
    icon: <CircleHelp className="h-4 w-4" />,
    color: 'bg-gray-100 text-gray-700',
    label: words ? words.charAt(0).toUpperCase() + words.slice(1) : 'Unknown',
  };
}

/**
 * Asks the server once more to confirm a payment that waits for its transaction. The answer stays
 * after the payment is no longer processing: it may say why it failed.
 */
function CheckAgain({ payment, txHash }: { payment: Payment; txHash: string }) {
  const confirmPayment = useConfirmPayment();
  const [message, setMessage] = useState<string | null>(null);

  const check = async () => {
    setMessage(null);
    try {
      const result = await confirmPayment.mutateAsync({
        paymentId: payment.id,
        data: { transaction_hash: txHash, network: DEFAULT_PAYMENT_NETWORK },
      });
      setMessage(result.message);
    } catch (error) {
      setMessage(error instanceof Error && error.message.trim() ? error.message : 'The payment could not be checked.');
    }
  };

  if (!message && payment.status !== 'processing') return null;

  return (
    <div className="mt-2 flex items-center justify-between gap-3 text-sm">
      <p role="status" className="text-gray-600">
        {message}
      </p>
      {payment.status === 'processing' && (
        <button
          onClick={() => void check()}
          disabled={confirmPayment.isPending}
          className="shrink-0 text-blue-600 hover:underline disabled:opacity-50"
        >
          {confirmPayment.isPending ? 'Checking...' : 'Check again'}
        </button>
      )}
    </div>
  );
}

const PAGE_SIZE = 10;
/** The most payments the server gives at once. */
const MOST_SHOWN = 100;

export function PaymentHistory() {
  const [limit, setLimit] = useState(PAGE_SIZE);
  const { data, isLoading, isPlaceholderData } = usePaymentHistory({ limit });

  // BUG-505: a date that cannot be read, or none, is "Date unknown", not "Invalid Date" or 1969.
  const formatDate = (dateStr: string) => {
    return formatLocaleDate(dateStr, 'Date unknown', 'en-US', {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  };

  const truncateTxid = (txid: string) => {
    if (txid.length <= 16) return txid;
    return `${txid.slice(0, 8)}...${txid.slice(-8)}`;
  };

  if (isLoading) {
    return (
      <Card className="p-6 animate-pulse">
        <div className="h-6 bg-gray-200 rounded w-1/4 mb-4"></div>
        <div className="space-y-3">
          {[1, 2, 3].map((i) => (
            <div key={i} className="h-16 bg-gray-200 rounded"></div>
          ))}
        </div>
      </Card>
    );
  }

  const payments = data?.payments || [];

  return (
    <Card className="p-6">
      <div className="flex items-center gap-2 mb-4">
        <Receipt className="h-5 w-5 text-blue-600" />
        <h3 className="text-lg font-semibold">Payment History</h3>
      </div>

      {payments.length === 0 ? (
        <div className="text-center py-8">
          <Receipt className="h-12 w-12 text-gray-300 mx-auto mb-3" />
          <p className="text-gray-500">No payment history yet</p>
          <p className="text-sm text-gray-400">
            Your payments will appear here once you subscribe to a plan.
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {payments.map((payment) => {
            const statusConfig = statusDisplayFor(payment.status);
            // The explorer of the payment's network; none when the network is not known (FE-R2-5).
            const explorerUrl = payment.txid ? transactionExplorerUrl(payment.txid, paymentNetworkOf(payment)) : null;
            
            return (
              <div
                key={payment.id}
                className="border rounded-lg p-4 hover:bg-gray-50 transition-colors"
              >
                <div className="flex items-start justify-between">
                  <div className="space-y-1">
                    <div className="flex items-center gap-2">
                      <span className={`flex items-center gap-1 text-sm px-2 py-1 rounded ${statusConfig.color}`}>
                        {statusConfig.icon}
                        {statusConfig.label}
                      </span>
                      <span className="text-sm text-gray-500 capitalize">
                        {payment.payment_type.replace('_', ' ')}
                      </span>
                    </div>
                    
                    {payment.description && (
                      <p className="text-sm text-gray-600">{payment.description}</p>
                    )}
                    
                    <p className="text-xs text-gray-400">
                      {formatDate(payment.created_at)}
                    </p>
                  </div>

                  <div className="text-right">
                    <p className="font-bold text-lg">
                      {payment.amount} MNEE
                    </p>
                    <p className="text-sm text-gray-500">
                      ≈ ${payment.amount} USD
                    </p>
                  </div>
                </div>

                {payment.txid && (
                  <div className="mt-3 pt-3 border-t">
                    <div className="flex items-center justify-between text-sm">
                      <span className="text-gray-500">Transaction:</span>
                      {explorerUrl ? (
                        <a
                          href={explorerUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="flex items-center gap-1 text-blue-600 hover:underline font-mono"
                        >
                          {truncateTxid(payment.txid)}
                          <ExternalLink className="h-3 w-3" />
                        </a>
                      ) : (
                        <span className="font-mono text-gray-700" title={payment.txid}>
                          {truncateTxid(payment.txid)}
                        </span>
                      )}
                    </div>
                    {paymentNetworkOf(payment) === DEFAULT_PAYMENT_NETWORK && (
                      <CheckAgain payment={payment} txHash={payment.txid} />
                    )}
                  </div>
                )}

                {payment.memo && (
                  <div className="mt-2 text-xs text-gray-400">
                    Memo: {payment.memo}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {data && data.total > payments.length && (
        <div className="mt-4 text-center text-sm">
          {limit < MOST_SHOWN ? (
            <button
              onClick={() => setLimit(limit + PAGE_SIZE)}
              disabled={isPlaceholderData}
              className="text-blue-600 hover:underline disabled:opacity-50"
            >
              Load more ({data.total - payments.length} remaining)
            </button>
          ) : (
            <p className="text-gray-500">The newest {payments.length} payments are shown.</p>
          )}
        </div>
      )}
    </Card>
  );
}

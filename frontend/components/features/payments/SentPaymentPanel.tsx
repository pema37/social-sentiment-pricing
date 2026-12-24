// frontend/components/features/payments/SentPaymentPanel.tsx

'use client';

import { useState, type FormEvent } from 'react';
import { Card } from '@/components/ui/Card';
import { Button } from '@/components/ui/Button';
import { useToast } from '@/lib/hooks/use-toast';
import { usePaymentCheck } from '@/lib/hooks/use-payment-check';
import { updateSentPayment, type SentPayment } from '@/lib/web3/sentPayments';

interface SentPaymentPanelProps {
  payment: SentPayment;
  /** The payment is confirmed: the plan is to be fetched again. */
  onConfirmed: () => void;
}

function TransactionHashForm({ payment, label }: { payment: SentPayment; label: string }) {
  const [hash, setHash] = useState('');

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const txHash = hash.trim();
    if (!txHash) return;
    updateSentPayment(payment.paymentId, {
      txHash,
      entered: true,
      minedHash: undefined,
      refused: false,
      movedNothing: false,
    });
  };

  return (
    <form onSubmit={submit} className="mt-4 space-y-2">
      <label className="block text-sm text-gray-700">
        {label}
        <input
          value={hash}
          onChange={(event) => setHash(event.target.value)}
          placeholder="0x..."
          pattern="\s*0[xX][0-9a-fA-F]{64}\s*"
          title="0x, then 64 digits and letters from a to f"
          autoComplete="off"
          className="mt-1 w-full font-mono text-xs bg-white p-2 rounded border"
        />
      </label>
      <Button type="submit" variant="secondary" disabled={!hash.trim()}>
        Check this transaction
      </Button>
    </form>
  );
}

function DismissButton({ payment }: { payment: SentPayment }) {
  return (
    <Button onClick={() => updateSentPayment(payment.paymentId, { dismissed: true })} variant="secondary">
      Dismiss
    </Button>
  );
}

/** The wallet was asked to pay, and its answer was lost. */
function UnknownTransaction({ payment }: { payment: SentPayment }) {
  return (
    <Card role="alert" className="p-6 bg-yellow-50 border-yellow-200">
      <h3 className="text-lg font-semibold mb-2 text-yellow-800">Look in your wallet first</h3>
      <p className="text-sm text-yellow-700">
        Your wallet was asked to send {payment.amount} MNEE, but we do not know whether it did. If it shows the
        transfer, do not pay again: enter its transaction hash here.
      </p>
      <p className="text-sm text-yellow-700 mt-1">
        If it shows no transfer, nothing was paid. One hour after you tried to pay, dismiss this and choose the plan
        again.
      </p>
      <TransactionHashForm payment={payment} label="Transaction hash" />
      <div className="mt-4">
        <DismissButton payment={payment} />
      </div>
    </Card>
  );
}

/** A sent transaction, checked until the payment is confirmed or refused. No second payment is offered. */
function CheckedTransaction({ payment, onConfirmed }: SentPaymentPanelProps) {
  const toast = useToast();
  const shownHash = payment.minedHash ?? payment.txHash ?? '';
  // The check goes on with the hash it began with; it finds the replacement itself.
  const [txHash] = useState(shownHash);
  const { asking, automatic, answer, checkAgain } = usePaymentCheck({
    paymentId: payment.paymentId,
    txHash,
    onMined: ({ hash, movedNothing }) =>
      // A hash that was typed in may be another transaction's: it says nothing about the wallet's own.
      updateSentPayment(payment.paymentId, {
        minedHash: hash,
        ...(movedNothing && !payment.entered && { movedNothing }),
      }),
    onConfirmed: (result) => {
      if (result.success && result.subscription_tier && result.subscription_tier !== payment.tier) {
        toast.info({
          title: 'Payment already confirmed',
          message: `This payment was confirmed before. You are on the ${result.subscription_tier} plan now.`,
        });
      } else if (result.success) {
        toast.success({
          title: 'Subscription Activated!',
          message: `You are now on the ${payment.tier} plan.`,
        });
      } else {
        toast.warning({
          title: 'Payment already confirmed',
          message:
            'This payment is already confirmed, but not with this transaction. ' +
            'If you sent MNEE for it twice, contact support.',
        });
      }
      updateSentPayment(payment.paymentId, { confirmed: true });
      onConfirmed();
    },
    onRefused: () => updateSentPayment(payment.paymentId, { refused: true }),
  });

  const refused = answer?.kind === 'refused';
  const unpaid = refused || payment.movedNothing === true;
  const failed = unpaid || (answer?.kind === 'error' && !automatic);
  const title = unpaid ? 'Payment not confirmed' : failed ? 'Could not confirm payment' : 'Payment pending';

  return (
    <Card className={`p-6 ${failed ? 'bg-red-50 border-red-200' : 'bg-yellow-50 border-yellow-200'}`}>
      <h3 className={`text-lg font-semibold mb-2 ${failed ? 'text-red-800' : 'text-yellow-800'}`}>{title}</h3>
      <div role="status" className={`text-sm ${failed ? 'text-red-700' : 'text-yellow-700'}`}>
        {answer && <p>{answer.message}</p>}
        {automatic && !unpaid && (
          <p>Ethereum needs about three minutes. This page checks your payment by itself.</p>
        )}
        {!unpaid && <p className="mt-1">Your payment of {payment.amount} MNEE was sent. Do not send it again.</p>}
        {payment.movedNothing && (
          <p className="mt-1">
            Ethereum shows that this transaction moved no MNEE. To pay, dismiss this and choose the plan again.
          </p>
        )}
      </div>

      <div className="mt-4">
        <span className="text-sm text-gray-600">Transaction:</span>
        <p className="font-mono text-xs bg-white p-2 rounded border break-all">{shownHash}</p>
        <p className="text-xs text-gray-600 mt-1">
          Keep the transaction hash until your plan is active: support can confirm the payment with it.
        </p>
      </div>

      {!automatic && (
        <TransactionHashForm
          payment={payment}
          label="Did you speed up the payment in your wallet? Enter its new transaction hash."
        />
      )}

      <div className="mt-4 flex gap-3">
        {!automatic && !refused && (
          <Button onClick={checkAgain} disabled={asking} variant="primary">
            {asking ? 'Checking...' : 'Check payment again'}
          </Button>
        )}
        <DismissButton payment={payment} />
      </div>
    </Card>
  );
}

/** A payment the wallet was asked to send, until it is confirmed or the merchant dismisses it. */
export function SentPaymentPanel({ payment, onConfirmed }: SentPaymentPanelProps) {
  if (!payment.txHash) return <UnknownTransaction payment={payment} />;
  return (
    <CheckedTransaction key={`${payment.paymentId} ${payment.txHash}`} payment={payment} onConfirmed={onConfirmed} />
  );
}

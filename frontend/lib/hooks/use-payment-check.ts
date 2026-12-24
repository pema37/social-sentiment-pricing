'use client';

// frontend/lib/hooks/use-payment-check.ts
import { useEffect, useEffectEvent, useState } from 'react';
import { useConfig } from 'wagmi';
import { DEFAULT_PAYMENT_NETWORK, confirmationOutcome, type ConfirmPaymentResult } from '@/lib/api/payments';
import { minedTransaction, type MinedTransaction } from '@/lib/web3/mneePayment';
import { useConfirmPayment } from './use-payments';

const CHECK_EVERY_MS = 20_000;
const CHECK_FOR_MS = 10 * 60_000;
/** How long checkAgain, or a refusal, waits for what Ethereum shows of the transaction. */
const MINED_WAIT_MS = 5_000;

interface PaymentCheck {
  /** The answer to checkAgain is awaited. */
  asking: boolean;
  /** The page asks again by itself. */
  automatic: boolean;
  /** The last answer; null: none yet. */
  answer: { kind: 'pending' | 'refused' | 'error'; message: string } | null;
}

interface PaymentCheckOptions {
  paymentId: string;
  /** The sent transaction. */
  txHash: string;
  /** The transaction is in a block. */
  onMined: (transaction: MinedTransaction) => void;
  /** The payment is confirmed: by this transaction, or (result.success false) by another one. */
  onConfirmed: (result: ConfirmPaymentResult) => void;
  onRefused: () => void;
}

/**
 * Asks the server to confirm a sent transaction until it is confirmed or refused: at once (it keeps
 * checking the hash it was told, also when the page is closed), then every 20 seconds for at most
 * 10 minutes, one request at a time, and never after the component is gone. Once the transaction is
 * in a block it is asked about by the hash it has there. After that checkAgain asks once more.
 */
export function usePaymentCheck({ paymentId, txHash, onMined, onConfirmed, onRefused }: PaymentCheckOptions) {
  const config = useConfig();
  const { mutateAsync } = useConfirmPayment();
  const [round, setRound] = useState(0);
  const [check, setCheck] = useState<PaymentCheck>({ asking: false, automatic: true, answer: null });

  const ask = useEffectEvent((hash: string) =>
    mutateAsync({ paymentId, data: { transaction_hash: hash, network: DEFAULT_PAYMENT_NETWORK } })
  );
  const inBlock = useEffectEvent(onMined);
  const confirmed = useEffectEvent(onConfirmed);
  const refused = useEffectEvent(onRefused);

  useEffect(() => {
    const closed = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const wait = (ms: number) =>
      new Promise<void>((resolve) => {
        timer = setTimeout(resolve, ms);
      });

    const run = async () => {
      let hash = txHash;
      const mined = minedTransaction(config, txHash, closed.signal).then((transaction) => {
        if (!transaction) return;
        hash = transaction.hash;
        inBlock(transaction);
      });
      const waitForMined = async () => {
        await Promise.race([mined, wait(MINED_WAIT_MS)]);
        clearTimeout(timer);
      };
      if (round > 0) await waitForMined();

      const endsAt = Date.now() + (round === 0 ? CHECK_FOR_MS : 0);
      while (!closed.signal.aborted) {
        let answer: NonNullable<PaymentCheck['answer']>;
        try {
          const result = await ask(hash);
          if (closed.signal.aborted) return;
          const outcome = confirmationOutcome(result);
          if (outcome === 'activated' || outcome === 'confirmed-by-another') return confirmed(result);
          answer = { kind: outcome, message: result.message || 'The payment is not confirmed yet.' };
        } catch (error) {
          if (closed.signal.aborted) return;
          const message = error instanceof Error ? error.message.trim() : '';
          answer = { kind: 'error', message: message || 'The payment could not be checked.' };
        }
        const automatic = answer.kind !== 'refused' && Date.now() + CHECK_EVERY_MS <= endsAt;
        setCheck({ asking: false, automatic, answer });
        if (answer.kind === 'refused') {
          refused();
          await waitForMined();
        }
        if (!automatic) return closed.abort();
        await wait(CHECK_EVERY_MS);
      }
    };
    void run();

    return () => {
      closed.abort();
      clearTimeout(timer);
    };
  }, [config, paymentId, txHash, round]);

  const checkAgain = () => {
    setCheck((last) => ({ ...last, asking: true }));
    setRound((last) => last + 1);
  };

  return { ...check, checkAgain };
}

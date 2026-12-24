// frontend/lib/auth/sign-in-call.ts
//
// The time limit of the calls that a card of the app inside the Shopify admin waits for without a
// button of its own: the account read and the install start (lib/hooks/use-embedded-session.ts), and
// the calls of the account-linking card and the claim banner
// (components/features/embedded/use-embedded-account-link.ts).

import { SIGN_IN_CALL_TIMEOUT_MS } from '@/lib/domain/embedded-session';

/**
 * What `call` answers, or a rejection when it has not answered within SIGN_IN_CALL_TIMEOUT_MS, or at
 * once when `signal` aborts. The signal `call` gets aborts in both cases; an answer that comes later
 * all the same is dropped. The timer is cleared on every path.
 */
export function withinTheLimit<T>(signal: AbortSignal, call: (signal: AbortSignal) => Promise<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new Error('Not needed any more.'));
      return;
    }
    const own = new AbortController();
    const end = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', giveUp);
    };
    const giveUp = () => {
      end();
      reject(new Error('No answer within the time limit.'));
      own.abort();
    };
    const timer = setTimeout(giveUp, SIGN_IN_CALL_TIMEOUT_MS);
    signal.addEventListener('abort', giveUp, { once: true });
    call(own.signal).then(
      (answer) => {
        end();
        resolve(answer);
      },
      (error: unknown) => {
        end();
        reject(error);
      }
    );
  });
}

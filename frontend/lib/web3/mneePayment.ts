/**
 * Paying a request with MNEE: on Ethereum mainnet only, the chain the server verifies payments on,
 * and exactly the request's amount, which is what ties the transfer to the request.
 */

import { createPublicClient, custom, isAddress, isHash, parseUnits } from 'viem'
import type { Config } from 'wagmi'
import { mainnet } from 'wagmi/chains'
import { getAccount, getPublicClient, switchChain, writeContract } from 'wagmi/actions'
import type { PaymentRequest } from '@/types/payment'
import { ERC20_ABI, MNEE_CONTRACT_ADDRESSES, MNEE_TOKEN } from './config'
import { forgetSentPayment, mayBePaid, rememberSentPayment, updateSentPayment } from './sentPayments'

/** amount_raw counts MNEE in 10**-5. */
const PRICE_DECIMALS = 5
/** The server refuses a transfer made over 24 hours after the request, which may be an hour old already. */
const PAY_WITHIN_MS = 12 * 60 * 60_000
const RECEIPT_RETRY_MS = 5_000
/** Longer than anyone waits: a new wait no longer knows a transaction that was replaced meanwhile. */
const RECEIPT_TIMEOUT_MS = 15 * 60_000

/** A reason not to pay, told to the merchant; the wallet was not asked to send. */
class NotAskedError extends Error {}

/** The request's amount in the token's units. */
export function paymentTokenUnits({ amount, amount_raw }: Pick<PaymentRequest, 'amount' | 'amount_raw'>): bigint {
  const readable = Number.isSafeInteger(amount_raw) && amount_raw > 0 && /^\d+(\.\d+)?$/.test(amount)
  const units = readable ? parseUnits(String(amount_raw), MNEE_TOKEN.decimals - PRICE_DECIMALS) : null
  // What the page shows must be what the wallet sends.
  if (units === null || parseUnits(amount, MNEE_TOKEN.decimals) !== units) {
    throw new NotAskedError('This payment request has no valid amount. Nothing was sent. Please contact support.')
  }
  return units
}

/** The connected wallet, on mainnet: one on another chain is asked to switch first. */
async function walletOnMainnet(config: Config) {
  const { connector, status } = getAccount(config)
  if (!connector || status !== 'connected') throw new NotAskedError('Connect your wallet to pay.')
  if ((await connector.getChainId()) !== mainnet.id) {
    // A wallet that declines, or cannot switch by itself, is still on its chain below.
    await switchChain(config, { chainId: mainnet.id, connector }).catch(() => undefined)
    if ((await connector.getChainId()) !== mainnet.id) {
      throw new NotAskedError('Nothing was sent. Switch your wallet to Ethereum Mainnet, then pay again.')
    }
  }
  return connector
}

const NOT_SENT_CODES: readonly unknown[] = [4001, 4100, 5000] // declined, not permitted, declined (WalletConnect)
const NOT_SENT_ERRORS: readonly unknown[] = [
  'ChainMismatchError',
  'ConnectorAccountNotFoundError',
  'ConnectorNotConnectedError',
  'InsufficientFundsError',
]

/** Whether `error` says that nothing was sent. Any other error (a lost connection) leaves that open. */
function saysNotSent(error: unknown): boolean {
  for (let cause = error, depth = 0; cause instanceof Object && depth < 10; depth++) {
    const { code, name } = cause as { code?: unknown; name?: unknown }
    if (NOT_SENT_CODES.includes(code) || NOT_SENT_ERRORS.includes(name)) return true
    cause = (cause as { cause?: unknown }).cause
  }
  return false
}

/**
 * Asks the wallet to pay `request`. null: it was asked (what is known of the transfer is in
 * sentPayments); a text: nothing was sent, and why. A request the wallet was asked to pay before
 * is not paid again.
 */
export async function sendMneePayment(config: Config, request: PaymentRequest, owner: string): Promise<string | null> {
  const paymentId = request.payment_id
  let units: bigint
  let connector: Awaited<ReturnType<typeof walletOnMainnet>>
  try {
    units = paymentTokenUnits(request)
    if (!isAddress(request.payment_address)) {
      throw new NotAskedError('This payment request has no valid address. Nothing was sent. Please contact support.')
    }
    if (Date.now() - request.received_at > PAY_WITHIN_MS) {
      throw new NotAskedError('This payment request is too old. Nothing was sent. Cancel it and choose the plan again.')
    }
    connector = await walletOnMainnet(config)
  } catch (error) {
    return error instanceof NotAskedError ? error.message : 'Your wallet did not answer. Nothing was sent.'
  }

  if (!mayBePaid(paymentId)) {
    updateSentPayment(paymentId, { dismissed: false })
    return null
  }
  rememberSentPayment({
    paymentId,
    owner,
    tier: request.tier,
    amount: request.amount,
    txHash: null,
    askedAt: Date.now(),
  })
  try {
    const txHash = await writeContract(config, {
      address: MNEE_CONTRACT_ADDRESSES[mainnet.id],
      abi: ERC20_ABI,
      functionName: 'transfer',
      args: [request.payment_address, units],
      connector,
      chainId: mainnet.id, // the wallet's chain is checked once more right before it is asked
    })
    // Shown, and so checked, also when it was dismissed while the wallet was still being asked.
    updateSentPayment(paymentId, { txHash, dismissed: false })
  } catch (error) {
    if (saysNotSent(error)) {
      forgetSentPayment(paymentId)
      return 'Your wallet did not send the payment. Nothing was paid.'
    }
  }
  return null
}

export interface MinedTransaction {
  /** Another hash than the one asked for when the wallet replaced the transaction (sped it up). */
  hash: string
  /** Ethereum shows that it moved no MNEE: it failed, or the wallet cancelled it. */
  movedNothing: boolean
}

/** The transaction `hash` once it is in a block; null when that was not seen before `signal` ended it. */
export async function minedTransaction(
  config: Config,
  hash: string,
  signal: AbortSignal
): Promise<MinedTransaction | null> {
  const rpc = getPublicClient(config, { chainId: mainnet.id })
  if (!rpc || !isHash(hash)) return null
  // viem's wait cannot be stopped: once `signal` ends it, it reaches the network no more.
  const client = createPublicClient({
    chain: mainnet,
    transport: custom(
      { request: async (args) => (signal.aborted ? Promise.reject(new Error('Closed')) : rpc.request(args)) },
      { retryCount: 0 }
    ),
  })
  const ended = new Promise<null>((resolve) => {
    if (signal.aborted) resolve(null)
    signal.addEventListener('abort', () => resolve(null), { once: true })
  })
  while (!signal.aborted) {
    let cancelled = false
    const receipt = client
      .waitForTransactionReceipt({
        hash,
        timeout: RECEIPT_TIMEOUT_MS,
        onReplaced: ({ reason }) => {
          cancelled = reason === 'cancelled'
        },
      })
      .catch(() => null)
    const mined = await Promise.race([receipt, ended])
    if (mined) return { hash: mined.transactionHash, movedNothing: cancelled || mined.status === 'reverted' }
    await Promise.race([new Promise((resolve) => setTimeout(resolve, RECEIPT_RETRY_MS)), ended])
  }
  return null
}

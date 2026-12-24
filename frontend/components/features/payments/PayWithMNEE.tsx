'use client';

/**
 * Pays a payment request with MNEE from the connected wallet, on Ethereum mainnet.
 * What became of it is in lib/web3/sentPayments, also when this component is gone by then.
**/

import { useEffect, useEffectEvent, useRef, useState } from 'react'
import { useAccount, useConfig } from 'wagmi'
import { mainnet } from 'wagmi/chains'
import { useMNEE } from '@/lib/web3/useMNEE'
import { paymentTokenUnits, sendMneePayment } from '@/lib/web3/mneePayment'
import type { PaymentRequest } from '@/types/payment'

interface PayWithMNEEProps {
  request: PaymentRequest
  /** The user who pays. */
  owner: string
  /** Whether the wallet is being asked. */
  onSending: (sending: boolean) => void
}

/** Whether `balance` (token units) is known to be too small for the request. */
function balanceTooSmall(request: PaymentRequest, balance: bigint): boolean {
  try {
    return balance < paymentTokenUnits(request)
  } catch {
    return false // said when it is paid
  }
}

export function PayWithMNEE({ request, owner, onSending }: PayWithMNEEProps) {
  const config = useConfig()
  const { isConnected, chainId } = useAccount()
  const { balance, balanceRaw, isLoadingBalance, balanceError } = useMNEE(mainnet.id)
  const [confirming, setConfirming] = useState(false)
  const [sending, setSending] = useState(false)
  const [notSent, setNotSent] = useState<string | null>(null)
  // A second click before the next render must not ask the wallet twice.
  const askingRef = useRef(false)

  // Gone while the wallet is asked (it lost its connection): its answer may never come.
  const leave = useEffectEvent(() => {
    if (askingRef.current) onSending(false)
  })
  useEffect(() => () => leave(), [])

  const balanceKnown = !isLoadingBalance && !balanceError
  const tooSmall = balanceKnown && balanceTooSmall(request, balanceRaw)

  const pay = async () => {
    if (askingRef.current) return
    askingRef.current = true
    setSending(true)
    setNotSent(null)
    onSending(true)
    const reason = await sendMneePayment(config, request, owner)
    askingRef.current = false
    setNotSent(reason)
    setSending(false)
    setConfirming(false)
    onSending(false)
  }

  if (!isConnected) {
    return (
      <button disabled className="w-full py-3 px-6 bg-gray-700 text-gray-400 rounded-lg cursor-not-allowed">
        Connect Wallet to Pay
      </button>
    )
  }

  if (sending) {
    return (
      <div role="status" className="w-full py-3 px-6 bg-gray-800 text-white rounded-lg text-center">
        Confirm the payment in your wallet. Do not close this page.
      </div>
    )
  }

  if (confirming) {
    return (
      <div className="w-full space-y-4">
        <div className="bg-gray-800 rounded-lg p-4 border border-gray-700">
          <h4 className="text-white font-medium mb-3">Confirm Payment</h4>
          <div className="space-y-2 text-sm">
            <div className="flex justify-between">
              <span className="text-gray-400">Amount:</span>
              <span className="text-white font-medium">{request.amount} MNEE</span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-400">Network:</span>
              <span className="text-white">Ethereum Mainnet</span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-400">Order ID:</span>
              <span className="text-white font-mono text-xs">{request.memo}</span>
            </div>
          </div>
        </div>

        <div className="flex gap-3">
          <button
            onClick={() => setConfirming(false)}
            className="flex-1 py-3 px-6 bg-gray-700 hover:bg-gray-600 text-white rounded-lg transition-colors"
          >
            Back
          </button>
          <button
            onClick={() => void pay()}
            className="flex-1 py-3 px-6 bg-emerald-600 hover:bg-emerald-700 text-white rounded-lg transition-colors"
          >
            Confirm Payment
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-2">
      {notSent && (
        <p role="alert" className="py-3 px-4 bg-red-50 border border-red-200 text-red-700 rounded-lg text-sm">
          {notSent}
        </p>
      )}
      {chainId !== mainnet.id && (
        <p className="text-sm text-gray-600">
          Your wallet is on another network. It asks you to switch to Ethereum Mainnet before you pay.
        </p>
      )}
      <button
        onClick={() => setConfirming(true)}
        disabled={isLoadingBalance || tooSmall}
        className="w-full py-3 px-6 rounded-lg font-medium transition-all bg-emerald-600 hover:bg-emerald-700 text-white disabled:opacity-50 disabled:cursor-not-allowed"
      >
        Pay {request.amount} MNEE
      </button>
      {tooSmall && <p className="text-sm text-red-700">Insufficient balance: you have {balance} MNEE on Ethereum.</p>}
      {balanceError && (
        <p className="text-sm text-gray-600">Your MNEE balance could not be read. Check it in your wallet first.</p>
      )}
    </div>
  )
}

export default PayWithMNEE

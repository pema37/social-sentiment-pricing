/**
 * The payment requests a wallet was asked to send, kept in this browser (no secret among them).
 * The server learns a transaction only when the page confirms it, and hands the same request out
 * again within the hour: without this, a reload in between would offer to pay it a second time.
 */

import { useMemo, useSyncExternalStore } from 'react'
import type { SubscriptionTier } from '@/types/payment'

export interface SentPayment {
  paymentId: string
  /** The user who paid ('' when not known). */
  owner: string
  tier: SubscriptionTier
  amount: string
  /** null: the wallet was asked to send, and what it did is not known. */
  txHash: string | null
  /** The hash it has in its block, when the wallet replaced the transaction (sped it up). */
  minedHash?: string
  /** txHash was typed in by the merchant, not given by the wallet. */
  entered?: boolean
  askedAt: number
  /** The server said the transaction cannot pay the request. */
  refused?: boolean
  /** Ethereum shows that the wallet's transaction moved no MNEE: it failed, or the wallet cancelled it. */
  movedNothing?: boolean
  /** The payment is confirmed. Kept: another tab may still show its request. */
  confirmed?: boolean
  /** The merchant dismissed it: shown again only when the plan is chosen again. */
  dismissed?: boolean
}

const STORAGE_KEY = 'mnee-sent-payments'
/** A request can be paid for a day; older entries only take space. */
const KEEP_MS = 7 * 24 * 60 * 60 * 1000

const listeners = new Set<() => void>()
/** What was last written, when the browser refuses to store it. */
let unstored: string | null = null

function readText(): string {
  if (unstored !== null) return unstored
  try {
    return localStorage.getItem(STORAGE_KEY) ?? ''
  } catch {
    return ''
  }
}

function parse(text: string): SentPayment[] {
  if (!text) return []
  try {
    const entries: unknown = JSON.parse(text)
    return Array.isArray(entries) ? entries.filter((entry) => typeof entry?.paymentId === 'string') : []
  } catch {
    return []
  }
}

function write(entries: SentPayment[]) {
  const text = JSON.stringify(entries.filter((entry) => Date.now() - entry.askedAt < KEEP_MS))
  try {
    localStorage.setItem(STORAGE_KEY, text)
    unstored = null
  } catch {
    unstored = text
  }
  listeners.forEach((listener) => listener())
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  // Written by another tab
  window.addEventListener('storage', listener)
  return () => {
    listeners.delete(listener)
    window.removeEventListener('storage', listener)
  }
}

/** Every entry, the newest last. Read afresh: another tab may have paid meanwhile. */
export function sentPayments(): SentPayment[] {
  return parse(readText())
}

/**
 * Whether the wallet may be asked to pay the request: not once it may have been paid. It may be
 * paid again only when Ethereum and the server both say that the transaction paid nothing.
 */
export function mayBePaid(paymentId: string, entries: SentPayment[] = sentPayments()): boolean {
  const entry = entries.find((sent) => sent.paymentId === paymentId)
  return !entry || (entry.refused === true && entry.movedNothing === true && !entry.confirmed)
}

export function rememberSentPayment(entry: SentPayment) {
  write([...sentPayments().filter(({ paymentId }) => paymentId !== entry.paymentId), entry])
}

export function updateSentPayment(paymentId: string, change: Partial<SentPayment>) {
  write(sentPayments().map((entry) => (entry.paymentId === paymentId ? { ...entry, ...change } : entry)))
}

export function forgetSentPayment(paymentId: string) {
  write(sentPayments().filter((entry) => entry.paymentId !== paymentId))
}

/** The entries, kept up to date (none while the page is rendered on the server). */
export function useSentPayments(): SentPayment[] {
  const text = useSyncExternalStore(subscribe, readText, () => '')
  return useMemo(() => parse(text), [text])
}

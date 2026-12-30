'use client';

/**
 * The wallet's providers (wagmi and RainbowKit), for the payments page only.
 *
 * WalletConnect's package, which they load, sends the full address of the page to WalletConnect.
 * So no page may load them whose address holds something secret, such as the token of a reset link
 * (BUG-835), and nothing in app/ imports them statically (app/__tests__/wallet-package.test.ts).
 */

import type { ReactNode } from 'react'
import { WagmiProvider } from 'wagmi'
import { RainbowKitProvider, darkTheme } from '@rainbow-me/rainbowkit'
import { wagmiConfig } from './config'

import '@rainbow-me/rainbowkit/styles.css'

/** Needs the app's QueryClientProvider above it (app/providers.tsx). */
export function Web3Provider({ children }: { children: ReactNode }) {
  return (
    <WagmiProvider config={wagmiConfig}>
      <RainbowKitProvider
        theme={darkTheme({
          accentColor: '#10b981',
          accentColorForeground: 'white',
          borderRadius: 'medium',
          fontStack: 'system',
        })}
        modalSize="compact"
        appInfo={{
          appName: 'ActualPrice',
        }}
      >
        {children}
      </RainbowKitProvider>
    </WagmiProvider>
  )
}

export default Web3Provider

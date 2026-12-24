'use client';

/**
 * MNEE Token Hook
 * 
 * The wallet's MNEE balance, on the wallet's chain unless `onChain` names one.
 * Paying is lib/web3/mneePayment.ts, on mainnet only.
 */

import { useAccount, useReadContract, useChainId } from 'wagmi'
import { formatUnits } from 'viem'
import { getMneeContractAddress, MNEE_TOKEN, ERC20_ABI } from './config'

export interface UseMNEEReturn {
  address: `0x${string}` | undefined
  isConnected: boolean
  balance: string
  balanceRaw: bigint
  isLoadingBalance: boolean
  /** Set when the balance could not be read; `balance` is then '0', which is not the balance. */
  balanceError: Error | null
  refetchBalance: () => void
  contractAddress: `0x${string}`
  chainId: number | undefined
}

export function useMNEE(onChain?: 1): UseMNEEReturn {
  const { address, isConnected } = useAccount()
  const walletChainId = useChainId()
  const chainId = onChain ?? walletChainId
  
  // Get the contract address for the current network
  const contractAddress = getMneeContractAddress(chainId)
  
  // Read MNEE balance
  const {
    data: balanceRaw,
    isLoading: isLoadingBalance,
    error: balanceError,
    refetch: refetchBalance,
  } = useReadContract({
    address: contractAddress,
    chainId,
    abi: ERC20_ABI,
    functionName: 'balanceOf',
    args: address ? [address] : undefined,
    query: {
      enabled: !!address,
    },
  })
  
  // Format balance for display
  const balance = balanceRaw 
    ? formatUnits(balanceRaw as bigint, MNEE_TOKEN.decimals)
    : '0'
  
  return {
    address,
    isConnected,
    balance,
    balanceRaw: (balanceRaw as bigint) || BigInt(0),
    isLoadingBalance,
    balanceError: (balanceError as Error | null) ?? null,
    refetchBalance,
    contractAddress,
    chainId,
  }
}

export default useMNEE

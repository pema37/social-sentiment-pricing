'use client';

import { useState, useEffect } from 'react';
import { useAccount, useDisconnect, useChainId } from 'wagmi';
import { useConnectModal } from '@rainbow-me/rainbowkit';
import { Wallet, ExternalLink, Copy, Check, LogOut, Loader2, Edit2, X } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { useMNEE } from '@/lib/web3/useMNEE';
import { api } from '@/lib/api/client';
import { getEtherscanUrl, getNetworkName, getMneeContractAddress } from '@/lib/web3/config';

interface WalletResponse {
  eth_wallet_address: string | null;
  bsv_wallet_address: string | null;
}

interface EthWalletCardProps {
  /** False where nothing can be paid with MNEE: no wallet is asked for, and one that is there can be seen and removed. */
  canPay?: boolean;
}

export function EthWalletCard({ canPay = true }: EthWalletCardProps) {
  const { address: connectedAddress, isConnected } = useAccount();
  const { disconnect } = useDisconnect();
  const { openConnectModal } = useConnectModal();
  const chainId = useChainId();
  const { balance, isLoadingBalance, balanceError, refetchBalance } = useMNEE();
  
  // Get contract address and etherscan URL based on current network
  const mneeContract = getMneeContractAddress(chainId);
  const etherscanUrl = getEtherscanUrl(chainId);
  const networkName = getNetworkName(chainId);
  
  const [copied, setCopied] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [savedAddress, setSavedAddress] = useState<string | null>(null);
  const [isEditing, setIsEditing] = useState(false);
  const [manualAddress, setManualAddress] = useState('');
  const [addressError, setAddressError] = useState('');

  // Use connected wallet address or saved manual address
  const displayAddress = connectedAddress || savedAddress;
  const isManualMode = !isConnected && !!savedAddress;
  
  // Check if RainbowKit is ready
  const isRainbowKitReady = !!openConnectModal;

  // Load saved wallet on mount
  useEffect(() => {
    const loadSavedWallet = async () => {
      try {
        const response = await api.get<WalletResponse>('/api/v1/users/me/wallet');
        setSavedAddress(response.eth_wallet_address);
      } catch (error) {
        console.error('Failed to load wallet:', error);
      }
    };
    loadSavedWallet();
  }, []);

  // Save wallet when connected via RainbowKit
  useEffect(() => {
    const saveWallet = async () => {
      if (isConnected && connectedAddress && connectedAddress !== savedAddress) {
        setIsSaving(true);
        try {
          await api.put<WalletResponse>('/api/v1/users/me/wallet', {
            eth_wallet_address: connectedAddress,
          });
          setSavedAddress(connectedAddress);
        } catch (error) {
          console.error('Failed to save wallet:', error);
        } finally {
          setIsSaving(false);
        }
      }
    };
    saveWallet();
  }, [isConnected, connectedAddress, savedAddress]);

  const validateEthAddress = (address: string): boolean => {
    return /^0x[a-fA-F0-9]{40}$/.test(address);
  };

  const handleSaveManualAddress = async () => {
    const trimmed = manualAddress.trim();
    
    if (!trimmed) {
      setAddressError('Please enter an address');
      return;
    }
    
    if (!validateEthAddress(trimmed)) {
      setAddressError('Invalid Ethereum address (must start with 0x and be 42 characters)');
      return;
    }

    setIsSaving(true);
    setAddressError('');
    
    try {
      await api.put<WalletResponse>('/api/v1/users/me/wallet', {
        eth_wallet_address: trimmed.toLowerCase(),
      });
      setSavedAddress(trimmed.toLowerCase());
      setIsEditing(false);
      setManualAddress('');
    } catch (error) {
      console.error('Failed to save wallet:', error);
      setAddressError('Failed to save address');
    } finally {
      setIsSaving(false);
    }
  };

  const handleClearAddress = async () => {
    setIsSaving(true);
    try {
      await api.put<WalletResponse>('/api/v1/users/me/wallet', {
        eth_wallet_address: null,
      });
      setSavedAddress(null);
      setIsEditing(false);
    } catch (error) {
      console.error('Failed to clear wallet:', error);
    } finally {
      setIsSaving(false);
    }
  };

  const handleCopyAddress = () => {
    if (displayAddress) {
      navigator.clipboard.writeText(displayAddress);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }
  };

  const truncateAddress = (addr: string) => {
    return `${addr.slice(0, 6)}...${addr.slice(-4)}`;
  };

  const handleDisconnect = () => {
    disconnect();
  };

  const handleStartEditing = () => {
    setIsEditing(true);
    setManualAddress(savedAddress || '');
    setAddressError('');
  };

  const handleCancelEditing = () => {
    setIsEditing(false);
    setManualAddress('');
    setAddressError('');
  };

  // Safe connect handler with fallback
  const handleConnect = () => {
    if (openConnectModal) {
      openConnectModal();
    } else {
      console.error('RainbowKit not initialized - openConnectModal is undefined');
      handleStartEditing();
    }
  };

  // The balance with two decimals, or null when it could not be read.
  // FIXED (2026-12-11, BUG-111): a failed read showed "0.00 MNEE", which reads as an empty
  // wallet; it now shows that the balance is unavailable, with a retry.
  const formatBalance = (bal: unknown): string | null => {
    if (bal == null || bal === '') return null;
    const num = Number(bal);
    if (!Number.isFinite(num)) return null;
    return num.toFixed(2);
  };
  const balanceText = balanceError ? null : formatBalance(balance);

  if (!canPay && !displayAddress && !isEditing) return null;

  return (
    <Card className="p-6">
      <div className="flex items-center justify-between mb-4">
        <h2 className="text-lg font-semibold flex items-center gap-2">
          <Wallet className="w-5 h-5 text-purple-600" />
          Ethereum Wallet
        </h2>
        {(isConnected || isManualMode) && (
          <span className="flex items-center gap-1.5 text-sm text-green-600">
            {isSaving ? (
              <>
                <Loader2 className="w-3 h-3 animate-spin" />
                Saving...
              </>
            ) : isManualMode ? (
              <>
                <span className="w-2 h-2 bg-yellow-500 rounded-full" />
                View Only
              </>
            ) : (
              <>
                <span className="w-2 h-2 bg-green-500 rounded-full" />
                Connected
              </>
            )}
          </span>
        )}
      </div>

      {/* Network indicator when connected */}
      {isConnected && (
        <div className="mb-4 px-2 py-1 bg-purple-100 rounded text-xs text-purple-700 inline-block">
          {networkName}
        </div>
      )}

      {/* Editing Mode - Manual Address Entry */}
      {isEditing && (
        <div className="space-y-4">
          <div>
            <label className="block text-sm text-gray-600 mb-1">
              ETH Wallet Address
            </label>
            <input
              type="text"
              value={manualAddress}
              onChange={(e) => {
                setManualAddress(e.target.value);
                setAddressError('');
              }}
              placeholder="0x..."
              className={`w-full px-3 py-2 border rounded-lg text-sm font-mono ${
                addressError ? 'border-red-300' : 'border-gray-300'
              } focus:outline-none focus:ring-2 focus:ring-purple-500`}
            />
            {addressError && (
              <p className="text-red-500 text-xs mt-1">{addressError}</p>
            )}
            <p className="text-xs text-gray-500 mt-1">
              Enter your Ethereum address to view your MNEE balance
            </p>
          </div>
          <div className="flex gap-2">
            <Button
              onClick={handleSaveManualAddress}
              isLoading={isSaving}
              disabled={isSaving}
              className="flex-1"
            >
              <Check className="w-4 h-4 mr-1" />
              Save
            </Button>
            <Button
              variant="secondary"
              onClick={handleCancelEditing}
              disabled={isSaving}
            >
              <X className="w-4 h-4 mr-1" />
              Cancel
            </Button>
          </div>
        </div>
      )}

      {/* No Wallet Connected - Show Connect Options */}
      {!isEditing && !displayAddress && (
        <div className="text-center py-6">
          <div className="w-16 h-16 bg-purple-100 rounded-full flex items-center justify-center mx-auto mb-4">
            <Wallet className="w-8 h-8 text-purple-600" />
          </div>
          <p className="text-gray-600 mb-4">
            Connect your Ethereum wallet to pay with MNEE ERC-20 tokens.
          </p>
          <div className="space-y-2">
            <Button 
              onClick={handleConnect} 
              className="w-full"
              disabled={!isRainbowKitReady}
            >
              {isRainbowKitReady ? 'Connect Wallet' : 'Initializing...'}
            </Button>
            <Button variant="secondary" onClick={handleStartEditing} className="w-full">
              <Edit2 className="w-4 h-4 mr-2" />
              Enter Address Manually
            </Button>
          </div>
          <p className="text-xs text-gray-500 mt-3">
            Supports MetaMask, Rainbow, Coinbase Wallet, and more
          </p>
        </div>
      )}

      {/* Wallet Connected or Manual Address Saved */}
      {!isEditing && displayAddress && (
        <div className="space-y-4">
          {/* Address */}
          <div className="bg-gray-50 rounded-lg p-3">
            <div className="flex items-center justify-between mb-1">
              <p className="text-xs text-gray-500">Wallet Address</p>
              {isManualMode && (
                <button
                  onClick={handleStartEditing}
                  className="text-xs text-purple-600 hover:underline"
                >
                  Edit
                </button>
              )}
            </div>
            <div className="flex items-center justify-between">
              <code className="text-sm font-mono">{truncateAddress(displayAddress)}</code>
              <div className="flex gap-1">
                <button
                  onClick={handleCopyAddress}
                  className="p-1.5 hover:bg-gray-200 rounded transition-colors"
                  title="Copy address"
                >
                  {copied ? (
                    <Check className="w-4 h-4 text-green-600" />
                  ) : (
                    <Copy className="w-4 h-4 text-gray-500" />
                  )}
                </button>
                <a
                  href={`${etherscanUrl}/address/${displayAddress}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="p-1.5 hover:bg-gray-200 rounded transition-colors"
                  title="View on Etherscan"
                >
                  <ExternalLink className="w-4 h-4 text-gray-500" />
                </a>
              </div>
            </div>
          </div>

          {/* MNEE Balance - Only show for connected wallets (not manual) */}
          {isConnected && (
            <div className="bg-purple-50 rounded-lg p-4">
              <p className="text-xs text-purple-600 mb-1">MNEE Balance</p>
              {isLoadingBalance ? (
                <div className="h-8 w-24 bg-purple-100 animate-pulse rounded" />
              ) : balanceText === null ? (
                <div role="alert">
                  <p className="text-sm font-medium text-red-700">Balance unavailable</p>
                  <p className="text-xs text-red-600 mt-1">
                    Your MNEE balance could not be loaded. Check your connection and try again.
                  </p>
                  <button
                    type="button"
                    onClick={() => refetchBalance()}
                    className="mt-2 text-xs font-medium text-purple-700 hover:underline"
                  >
                    Retry
                  </button>
                </div>
              ) : (
                <>
                  <p className="text-2xl font-bold text-purple-900">
                    {balanceText} MNEE
                  </p>
                  <p className="text-xs text-purple-600 mt-1">≈ ${balanceText} USD</p>
                </>
              )}
            </div>
          )}

          {/* Manual mode info */}
          {isManualMode && canPay && (
            <div className="bg-yellow-50 border border-yellow-200 rounded-lg p-3">
              <p className="text-xs text-yellow-800">
                <strong>View-only mode:</strong> Connect a wallet to see your balance and make payments.
              </p>
            </div>
          )}

          {/* Contract Info */}
          <div className="text-xs text-gray-500">
            <p>MNEE Contract ({networkName}):</p>
            <a
              href={`${etherscanUrl}/token/${mneeContract}`}
              target="_blank"
              rel="noopener noreferrer"
              className="font-mono text-purple-600 hover:underline break-all"
            >
              {mneeContract}
            </a>
          </div>

          {/* Disconnect / Clear */}
          {isConnected ? (
            <Button
              variant="ghost"
              size="sm"
              onClick={handleDisconnect}
              className="w-full text-gray-500 hover:text-red-600"
            >
              <LogOut className="w-4 h-4 mr-2" />
              Disconnect Wallet
            </Button>
          ) : (
            <div className="flex justify-end gap-2">
              {canPay && (
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={handleConnect}
                  className="flex-1"
                  disabled={!isRainbowKitReady}
                >
                  {isRainbowKitReady ? 'Connect Wallet' : 'Loading...'}
                </Button>
              )}
              <Button
                variant="ghost"
                size="sm"
                onClick={handleClearAddress}
                aria-label="Remove wallet address"
                className="text-gray-500 hover:text-red-600"
              >
                <X className="w-4 h-4" />
              </Button>
            </div>
          )}
        </div>
      )}
    </Card>
  );
}

export default EthWalletCard;

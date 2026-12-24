// @vitest-environment node
// frontend/__tests__/wallet-addresses-in-csp.test.ts
//
// BUG-1096: the addresses the wallet payment asks have to be in connect-src, or the browser refuses
// the request and only its console says so. __tests__/frame-ancestors.test.ts holds the policies of
// next.config.ts and middleware.ts together, so the one middleware.ts sends is enough here.

import { describe, expect, it } from 'vitest';
import { NextRequest } from 'next/server';
import { mainnet, sepolia } from 'wagmi/chains';
import { wagmiConfig } from '@/lib/web3/config';
import { middleware } from '@/middleware';

/** WalletConnect's relay: the default of @walletconnect/core, which lib/web3/config.ts leaves as it is. */
const WALLETCONNECT_RELAY = 'wss://relay.walletconnect.org';

function connectSources(): string[] {
  const request = new NextRequest(new URL('https://app.example/payments'), { headers: { cookie: 'ssp_auth=1' } });
  const policy = middleware(request).headers.get('content-security-policy') ?? '';
  const directive = policy.split(';').map((text) => text.trim()).find((text) => text.startsWith('connect-src '));
  return directive?.split(/\s+/).slice(1) ?? [];
}

/** As a browser reads a source: its scheme and its host, or any host under it after "*.". */
function isAllowed(address: string, sources: string[]): boolean {
  const { protocol, hostname } = new URL(address);
  return sources.some((source) => {
    const [, scheme, wildcard, host] = /^(\w+):\/\/(\*\.)?([^:/]+)/.exec(source) ?? [];
    return protocol === `${scheme}:` && (wildcard ? hostname.endsWith(`.${host}`) : hostname === host);
  });
}

describe('Content-Security-Policy: the wallet payment', () => {
  it.each([mainnet, sepolia])('lets the app ask the node of $name', (chain) => {
    const node = wagmiConfig._internal.transports[chain.id]({ chain }).value?.url;

    expect(node).toMatch(/^https:/);
    expect(isAllowed(node ?? '', connectSources())).toBe(true);
  });

  it("lets it open WalletConnect's relay", () => {
    expect(isAllowed(WALLETCONNECT_RELAY, connectSources())).toBe(true);
  });
});

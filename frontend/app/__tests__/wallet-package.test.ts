// frontend/app/__tests__/wallet-package.test.ts
//
// BUG-835: the wallet package sends the full address of every page that loads it to WalletConnect
// (https://pulse.walletconnect.org/e), and app/providers.tsx loaded it on all of them. On
// /reset-password?token=... that was a link with which a password can be set. The payments page
// loads it now, when it shows the wallet (next/dynamic): no file of app/ imports it statically,
// neither itself nor through the files it imports.

import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

const ROOT = resolve(__dirname, '../..');
const WALLET = /^(wagmi|viem|@wagmi|@rainbow-me|@walletconnect|@reown)(\/|$)/;
const STATIC_IMPORT = /^\s*(?:import|export)\s+(?!type\b)(?:[^'";]*?\sfrom\s+)?['"]([^'"]+)['"]/gm;

function sources(folder: string): string[] {
  return readdirSync(folder).flatMap((name) => {
    const path = join(folder, name);
    if (statSync(path).isDirectory()) return name === '__tests__' ? [] : sources(path);
    return /\.tsx?$/.test(name) ? [path] : [];
  });
}

function fileOf(name: string, from: string): string | undefined {
  const base = name.startsWith('@/') ? join(ROOT, name.slice(2)) : name.startsWith('.') ? resolve(dirname(from), name) : null;
  if (base === null) return undefined;
  return [base, `${base}.ts`, `${base}.tsx`, join(base, 'index.ts'), join(base, 'index.tsx')].find(
    (path) => /\.tsx?$/.test(path) && existsSync(path),
  );
}

/** The way from a file to the wallet package through static imports, or null. */
function wayToTheWallet(file: string, seen: Set<string>): string[] | null {
  if (seen.has(file)) return null;
  seen.add(file);
  for (const [, name] of readFileSync(file, 'utf8').matchAll(STATIC_IMPORT)) {
    if (WALLET.test(name)) return [relative(ROOT, file), name];
    const next = fileOf(name, file);
    const way = next && wayToTheWallet(next, seen);
    if (way) return [relative(ROOT, file), ...way];
  }
  return null;
}

// It reads every file that app/ reaches: seconds on a busy machine.
describe('the wallet package', { timeout: 60_000 }, () => {
  it('is found where it is imported', () => {
    const payments = join(ROOT, 'components/features/payments/MneePayments.tsx');

    expect(wayToTheWallet(payments, new Set())).toEqual(['components/features/payments/MneePayments.tsx', 'wagmi/chains']);
  });

  it('is imported statically by no file of app/', () => {
    const files = sources(join(ROOT, 'app'));

    expect(files.length).toBeGreaterThan(50);
    expect(files.map((file) => wayToTheWallet(file, new Set())).filter(Boolean)).toEqual([]);
  });
});

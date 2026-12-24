// frontend/lib/web3/__tests__/mneePayment.test.ts

/**
 * What the wallet is really asked for, seen from its side: wagmi and viem run unmocked against a
 * wallet and an Ethereum node that are plain functions. One transfer pays one request only when it
 * sends exactly the request's amount, on mainnet, once.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { custom, decodeFunctionData } from 'viem';
import { createConfig, type Config } from 'wagmi';
import { connect } from 'wagmi/actions';
import { mainnet, sepolia } from 'wagmi/chains';
import { injected } from 'wagmi/connectors';
import type { PaymentRequest } from '@/types/payment';
import { ERC20_ABI, MNEE_CONTRACT_ADDRESSES, getMneeContractAddress } from '../config';
import { minedTransaction, paymentTokenUnits, sendMneePayment } from '../mneePayment';
import { forgetSentPayment, mayBePaid, sentPayments, updateSentPayment } from '../sentPayments';

const PAYER = '0x00000000000000000000000000000000000000AA';
const RECIPIENT = '0x1111111111111111111111111111111111111111';
const HASH = `0x${'ab'.repeat(32)}`;
const NEW_HASH = `0x${'cd'.repeat(32)}`;
const MAINNET = '0x1';
const SEPOLIA = '0xaa36a7';

type Call = { method: string; params?: unknown };
type Answers = Record<string, (params: unknown[]) => unknown>;

/** The methods the wallet was asked for, in order, and the transactions among them. */
let asked: string[];
let transactions: { to: string; data: `0x${string}`; chainId?: string }[];
let chain: string;
let wallet: Answers;
let node: Answers;
let nodeCalls: number;
let config: Config;

function answering(answers: () => Answers, onCall: (method: string) => void) {
  return async ({ method, params }: Call) => {
    onCall(method);
    const answer = answers()[method];
    if (!answer) throw Object.assign(new Error(`${method} is not supported`), { code: -32601 });
    return answer(params as unknown[]);
  };
}

function request(change: Partial<PaymentRequest> = {}): PaymentRequest {
  return {
    payment_id: 'pay-1',
    status: 'pending',
    tier: 'starter',
    amount: '29.00037',
    amount_raw: 2900037,
    currency: 'MNEE',
    payment_address: RECIPIENT,
    memo: 'SSP-pay-1',
    expires_at: '2026-12-24T10:00:00Z',
    received_at: Date.now(),
    instructions: { step1: '', step2: '', step3: '', step4: '' },
    ...change,
  };
}

function refusal(code: number, message: string) {
  return Object.assign(new Error(message), { code });
}

beforeEach(async () => {
  localStorage.clear();
  asked = [];
  transactions = [];
  chain = MAINNET;
  nodeCalls = 0;
  node = {};
  wallet = {
    eth_accounts: () => [PAYER],
    eth_requestAccounts: () => [PAYER],
    eth_chainId: () => chain,
    wallet_switchEthereumChain: ([target]) => {
      chain = (target as { chainId: string }).chainId;
      return null;
    },
    eth_sendTransaction: ([transaction]) => {
      transactions.push(transaction as (typeof transactions)[number]);
      return HASH;
    },
  };
  const provider = {
    on: () => {},
    removeListener: () => {},
    request: answering(() => wallet, (method) => asked.push(method)),
  };
  const toNode = custom({ request: answering(() => node, () => (nodeCalls += 1)) }, { retryCount: 0 });
  config = createConfig({
    chains: [mainnet, sepolia],
    connectors: [injected({ target: () => ({ id: 'test', name: 'Test', provider: provider as never }) })],
    multiInjectedProviderDiscovery: false,
    storage: null,
    transports: { [mainnet.id]: toNode, [sepolia.id]: toNode },
  });
});

async function connectWallet() {
  await connect(config, { connector: config.connectors[0] });
  asked = [];
}

describe('paymentTokenUnits', () => {
  it.each([
    ['29.00037', 2900037, '29000370000000000000'],
    ['99.00003', 9900003, '99000030000000000000'],
    ['299.00999', 29900999, '299009990000000000000'],
    ['29.00000', 2900000, '29000000000000000000'],
  ])('is exactly %s MNEE', (amount, amount_raw, units) => {
    expect(paymentTokenUnits({ amount, amount_raw }).toString()).toBe(units);
  });

  it.each([
    ['another amount than the one shown', '29.00', 2900037],
    ['part of a unit', '29.000375', 2900037.5],
    ['nothing', '0.00000', 0],
    ['no number', '29.00037', undefined as unknown as number],
  ])('refuses a request that asks for %s', (_what, amount, amount_raw) => {
    expect(() => paymentTokenUnits({ amount, amount_raw })).toThrow('no valid amount');
  });
});

describe('sendMneePayment', () => {
  beforeEach(connectWallet);

  it('asks the wallet for exactly amount_raw, on the mainnet contract, and keeps the hash', async () => {
    expect(await sendMneePayment(config, request(), 'user-1')).toBeNull();

    expect(transactions).toHaveLength(1);
    expect(transactions[0].to.toLowerCase()).toBe(MNEE_CONTRACT_ADDRESSES[mainnet.id].toLowerCase());
    const { functionName, args } = decodeFunctionData({ abi: ERC20_ABI, data: transactions[0].data });
    expect(functionName).toBe('transfer');
    expect(args).toEqual([RECIPIENT, BigInt('29000370000000000000')]);
    expect(sentPayments()).toMatchObject([
      { paymentId: 'pay-1', owner: 'user-1', tier: 'starter', amount: '29.00037', txHash: HASH },
    ]);
  });

  it('asks a wallet on Sepolia to switch first, and pays on mainnet', async () => {
    chain = SEPOLIA;

    expect(await sendMneePayment(config, request(), 'user-1')).toBeNull();

    expect(asked.indexOf('wallet_switchEthereumChain')).toBeGreaterThan(-1);
    expect(asked.indexOf('eth_sendTransaction')).toBeGreaterThan(asked.indexOf('wallet_switchEthereumChain'));
    expect(chain).toBe(MAINNET);
    expect(transactions.map(({ to }) => to.toLowerCase())).toEqual([
      MNEE_CONTRACT_ADDRESSES[mainnet.id].toLowerCase(),
    ]);
  });

  it('sends nothing when the wallet does not switch', async () => {
    chain = SEPOLIA;
    wallet.wallet_switchEthereumChain = () => {
      throw refusal(4001, 'User rejected the request.');
    };

    expect(await sendMneePayment(config, request(), 'user-1')).toMatch(/Nothing was sent. Switch your wallet/);

    expect(transactions).toEqual([]);
    expect(mayBePaid('pay-1')).toBe(true);
  });

  it.each([1, 2])('sends nothing when the wallet leaves mainnet right before it is asked (%i)', async (onMainnet) => {
    let answers = 0;
    wallet.eth_chainId = () => (++answers <= onMainnet ? MAINNET : SEPOLIA);

    expect(await sendMneePayment(config, request(), 'user-1')).toMatch(/Nothing was paid/);

    expect(transactions).toEqual([]);
    expect(mayBePaid('pay-1')).toBe(true);
  });

  it.each([
    ['declines', refusal(4001, 'User rejected the request.')],
    ['declines over WalletConnect', refusal(5000, 'User rejected.')],
    ['has no ether for the fee', refusal(-32000, 'insufficient funds for gas * price + value')],
  ])('lets the request be paid again when the wallet %s', async (_what, error) => {
    wallet.eth_sendTransaction = () => {
      throw error;
    };

    expect(await sendMneePayment(config, request(), 'user-1')).toMatch(/did not send the payment/);

    expect(sentPayments()).toEqual([]);
  });

  it('never asks again once the answer of the wallet was lost', async () => {
    wallet.eth_sendTransaction = ([transaction]) => {
      transactions.push(transaction as (typeof transactions)[number]);
      throw new Error('WebSocket connection closed');
    };

    expect(await sendMneePayment(config, request(), 'user-1')).toBeNull();
    expect(sentPayments()).toMatchObject([{ paymentId: 'pay-1', txHash: null }]);
    expect(await sendMneePayment(config, request(), 'user-1')).toBeNull();

    expect(transactions).toHaveLength(1);
  });

  it('never asks again for a request that was paid, and does for another one', async () => {
    await sendMneePayment(config, request(), 'user-1');
    await sendMneePayment(config, request(), 'user-1');
    expect(transactions).toHaveLength(1);

    await sendMneePayment(config, request({ payment_id: 'pay-2' }), 'user-1');
    expect(transactions).toHaveLength(2);
  });

  it('shows a payment that was dismissed again: once its hash is known, and when it is to be paid again', async () => {
    wallet.eth_sendTransaction = ([transaction]) => {
      transactions.push(transaction as (typeof transactions)[number]);
      updateSentPayment('pay-1', { dismissed: true });
      return HASH;
    };
    await sendMneePayment(config, request(), 'user-1');
    expect(sentPayments()).toMatchObject([{ txHash: HASH, dismissed: false }]);

    updateSentPayment('pay-1', { dismissed: true });
    await sendMneePayment(config, request(), 'user-1');
    expect(sentPayments()).toMatchObject([{ txHash: HASH, dismissed: false }]);
    expect(transactions).toHaveLength(1);
  });

  it('remembers what it asked also when the browser stores nothing', async () => {
    vi.stubGlobal('localStorage', {
      getItem: () => null,
      setItem: () => {
        throw new Error('QuotaExceededError');
      },
    });
    await sendMneePayment(config, request({ payment_id: 'pay-3' }), 'user-1');
    await sendMneePayment(config, request({ payment_id: 'pay-3' }), 'user-1');
    vi.unstubAllGlobals();
    forgetSentPayment('pay-3');

    expect(transactions).toHaveLength(1);
  });

  it.each([
    ['its amount and amount_raw differ', { amount: '29.00' }, /no valid amount/],
    ['it has no address', { payment_address: 'SSP' }, /no valid address/],
    ['it is too old', { received_at: Date.now() - 13 * 60 * 60 * 1000 }, /too old/],
  ])('does not ask the wallet when %s', async (_what, change, reason) => {
    expect(await sendMneePayment(config, request(change), 'user-1')).toMatch(reason);
    expect(asked).not.toContain('eth_sendTransaction');
    expect(sentPayments()).toEqual([]);
  });
});

it('pays only from a connected wallet', async () => {
  expect(await sendMneePayment(config, request(), 'user-1')).toBe('Connect your wallet to pay.');
});

it.each([undefined, 0, 137])('never takes the chain %s for Sepolia', (chainId) => {
  expect(getMneeContractAddress(chainId)).toBe(MNEE_CONTRACT_ADDRESSES[mainnet.id]);
});

describe('minedTransaction', () => {
  const DATA = '0xa9059cbb';
  const CONTRACT = MNEE_CONTRACT_ADDRESSES[mainnet.id];
  const transaction = (hash: string, change: object = {}) => ({
    hash,
    from: PAYER,
    to: CONTRACT,
    nonce: '0x5',
    value: '0x0',
    input: DATA,
    type: '0x2',
    blockNumber: null,
    ...change,
  });
  const receipt = (hash: string, status = '0x1') => ({ transactionHash: hash, status, blockNumber: '0x10' });

  /** The wallet sent HASH; its block holds `replacement` with the same nonce instead. */
  function replacedBy(replacement: object) {
    node = {
      eth_blockNumber: () => '0x10',
      eth_getTransactionByHash: () => transaction(HASH),
      eth_getBlockByNumber: () => ({ number: '0x10', hash: HASH, transactions: [transaction(NEW_HASH, replacement)] }),
      eth_getTransactionReceipt: ([hash]) => (hash === NEW_HASH ? receipt(NEW_HASH) : null),
    };
  }

  const never = new AbortController().signal;

  afterEach(() => {
    vi.useRealTimers();
  });

  it('gives the hash of the receipt', async () => {
    node.eth_getTransactionReceipt = () => receipt(HASH);
    expect(await minedTransaction(config, HASH, never)).toEqual({ hash: HASH, movedNothing: false });
  });

  it('gives the new hash of a transaction that was sped up', async () => {
    replacedBy({});
    expect(await minedTransaction(config, HASH, never)).toEqual({ hash: NEW_HASH, movedNothing: false });
  });

  it('says that a cancelled transaction moved nothing', async () => {
    replacedBy({ to: PAYER, input: '0x' });
    expect(await minedTransaction(config, HASH, never)).toEqual({ hash: NEW_HASH, movedNothing: true });
  });

  it('says that a failed transaction moved nothing', async () => {
    node.eth_getTransactionReceipt = () => receipt(HASH, '0x0');
    expect(await minedTransaction(config, HASH, never)).toEqual({ hash: HASH, movedNothing: true });
  });

  it('asks the node no more once it is ended', async () => {
    vi.useFakeTimers();
    node = { eth_blockNumber: () => '0x10', eth_getTransactionReceipt: () => null };
    const page = new AbortController();
    const mined = minedTransaction(config, HASH, page.signal);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(nodeCalls).toBeGreaterThan(1);

    page.abort();
    expect(await mined).toBeNull();
    const before = nodeCalls;
    await vi.advanceTimersByTimeAsync(20 * 60_000);
    expect(nodeCalls).toBe(before);
  });

  it('looks for no transaction that is not a hash', async () => {
    expect(await minedTransaction(config, 'not a hash', never)).toBeNull();
    expect(nodeCalls).toBe(0);
  });
});

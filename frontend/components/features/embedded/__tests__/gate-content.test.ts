// frontend/components/features/embedded/__tests__/gate-content.test.ts

import { describe, it, expect } from 'vitest';
import {
  CLAIM_PAGE_WARNING,
  RECONNECT_BANNER_TEXT,
  gateCardOf,
  reconnectBannerOf,
  type GateCardStatus,
} from '../gate-content';
import {
  EMBEDDED_SESSION_STATUSES,
  embeddedSessionMessage,
  type InstallProgress,
} from '@/lib/domain/embedded-session';

const IDLE: InstallProgress = { phase: 'idle', failure: null };
const OPENED: InstallProgress = { phase: 'opened', failure: null };

describe('gateCardOf', () => {
  it('shows no card in ready (the app is shown)', () => {
    expect(gateCardOf('ready', IDLE)).toBeNull();
  });

  it("gives every other state its own title and the state's fixed text", () => {
    const cards = EMBEDDED_SESSION_STATUSES.filter((status) => status !== 'ready').map((status) => {
      const card = gateCardOf(status, IDLE);
      expect(card).not.toBeNull();
      expect(card?.message).toBe(embeddedSessionMessage(status));
      return card?.title;
    });
    expect(new Set(cards).size).toBe(cards.length);
  });

  it.each<[GateCardStatus, string, string]>([
    ['bridge_unavailable', 'sign_in', 'Try again'],
    ['session_refused', 'sign_in', 'Try again'],
    ['unavailable', 'sign_in', 'Try again'],
    ['rate_limited', 'sign_in', 'Try again'],
    ['error', 'sign_in', 'Try again'],
    ['ambiguous', 'sign_in', 'Check again'],
    ['inactive', 'sign_in', 'Check again'],
    ['admin_account', 'sign_in', 'Check again'],
    ['needs_connect', 'connect_store', 'Connect store'],
    ['connect_failed', 'connect_store', 'Try again'],
  ])('%s has one action: %s (%s)', (status, kind, label) => {
    const card = gateCardOf(status, IDLE);
    expect(card?.action).toEqual({ kind, label });
    expect(card?.busy).toBe(false);
  });

  it('shows a spinner and no button while connecting', () => {
    expect(gateCardOf('connecting', IDLE)).toMatchObject({ busy: true, action: null });
  });

  it('connects the store without a button, and offers one once Shopify was opened at the top', () => {
    expect(gateCardOf('needs_install', IDLE)).toMatchObject({ busy: true, action: null });
    expect(gateCardOf('needs_install', { phase: 'starting', failure: null })).toMatchObject({ busy: true, action: null });
    expect(gateCardOf('needs_install', OPENED)).toMatchObject({
      busy: false,
      action: { kind: 'connect_store', label: 'Connect store' },
    });
  });

  it('says that the store uses an administrator account', () => {
    expect(gateCardOf('admin_account', IDLE)?.title).toBe('This store uses an administrator account');
  });

  it('needs_account has no card button: its forms are the action', () => {
    expect(gateCardOf('needs_account', IDLE)).toMatchObject({ busy: false, action: null });
  });
});

describe('reconnectBannerOf', () => {
  it('offers Reconnect, then shows the start working, then a failure with Try again', () => {
    expect(reconnectBannerOf(IDLE)).toEqual({ message: RECONNECT_BANNER_TEXT, actionLabel: 'Reconnect', busy: false });
    expect(reconnectBannerOf({ phase: 'starting', failure: null })).toMatchObject({ actionLabel: null, busy: true });
    expect(reconnectBannerOf({ phase: 'failed', failure: 'rate_limited' })).toEqual({
      message: embeddedSessionMessage('rate_limited'),
      actionLabel: 'Try again',
      busy: false,
    });
  });
});

describe('the claim page warning', () => {
  it('is the sentence of ClaimConfirmation.tsx', async () => {
    const { readFileSync } = await import('node:fs');
    const { resolve } = await import('node:path');
    const source = readFileSync(resolve(__dirname, '../../integrations/ClaimConfirmation.tsx'), 'utf8');
    expect(source.replace(/\s+/g, ' ')).toContain(CLAIM_PAGE_WARNING);
  });
});

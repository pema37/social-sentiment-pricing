// frontend/app/demo/__tests__/embedded-gate.test.tsx
//
// The gate of the demo pages (BUG-1130). It read ?embedded=1: a demo page opened in the admin's
// frame without the parameter was shown there, and one opened normally with it was blocked.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { renderToString } from 'react-dom/server';
import type { DocumentMode } from '@/lib/domain/embedded';

const mocks = vi.hoisted(() => ({ mode: 'standalone' as DocumentMode }));

// A happy-dom window is a top-level one: the frame check is the one thing replaced.
vi.mock('@/lib/domain/embedded', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/domain/embedded')>();
  return { ...actual, documentMode: (): DocumentMode => mocks.mode };
});

import { DemoEmbeddedGate } from '../embedded-gate';

const PAGE = (
  <DemoEmbeddedGate>
    <p>the demo</p>
  </DemoEmbeddedGate>
);

beforeEach(() => {
  mocks.mode = 'standalone';
});

afterEach(() => {
  window.history.replaceState(null, '', '/');
});

describe('the gate of the demo pages', () => {
  it.each(['/demo', '/demo?embedded=1&shop=cool-store.myshopify.com'])('shows the demo outside Shopify at %s', (address) => {
    window.history.replaceState(null, '', address);

    render(PAGE);

    expect(screen.getByText('the demo')).toBeTruthy();
    expect(screen.queryByText('Demo Not Available')).toBeNull();
  });

  it.each(['/demo', '/demo?embedded=1&shop=cool-store.myshopify.com'])('says so in its place inside Shopify at %s', (address) => {
    mocks.mode = 'embedded';
    window.history.replaceState(null, '', address);

    render(PAGE);

    expect(screen.queryByText('the demo')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Demo Not Available' })).toBeTruthy();
  });

  it('says neither in the server render, which cannot know', () => {
    const html = renderToString(PAGE);

    expect(html).not.toContain('the demo');
    expect(html).not.toContain('Demo Not Available');
  });
});

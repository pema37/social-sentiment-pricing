// frontend/components/ui/__tests__/error-boundary.test.tsx
//
// BUG-1095: the boundary around every dashboard page catches what a page throws, so app/error.tsx,
// which reports to Sentry, never sees it. The boundary reports it itself, through the same call:
// beforeSend in instrumentation-client.ts (lib/sentry.ts, stripPii) cleans both alike.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

const mocks = vi.hoisted(() => ({ captureException: vi.fn() }));
vi.mock('@sentry/nextjs', () => ({ captureException: mocks.captureException }));

import { ErrorBoundary } from '@/components/ui';

const crash = new Error('the page broke');

function Broken(): never {
  throw crash;
}

describe('ErrorBoundary', () => {
  beforeEach(() => {
    mocks.captureException.mockReset();
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => vi.restoreAllMocks());

  it('reports a crash once, and not again when the page is drawn again', () => {
    const { rerender } = render(<ErrorBoundary><Broken /></ErrorBoundary>);
    rerender(<ErrorBoundary><Broken /></ErrorBoundary>);
    rerender(<ErrorBoundary><Broken /></ErrorBoundary>);

    expect(screen.getByRole('alert').textContent).toContain('Something went wrong');
    expect(mocks.captureException.mock.calls).toEqual([[crash]]);
  });

  it('reports nothing for a page that works', () => {
    render(<ErrorBoundary><p>All good</p></ErrorBoundary>);

    expect(screen.getByText('All good')).toBeTruthy();
    expect(mocks.captureException).not.toHaveBeenCalled();
  });
});

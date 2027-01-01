// frontend/app/(dashboard)/analytics/audit/__tests__/page.test.tsx
//
// BUG-054: the retrospective audit page sent its own requests, the PDF export with fetch() and
// an Authorization header it built itself. It now leaves them to its hooks: the audit comes from
// useLatestAudit, the PDF export and the e-mail from lib/hooks/use-retrospective-audit-report.
// The hooks are mocked here; these tests check that the page still asks for the same things,
// with the same arguments, and shows what the hooks report.
//
// E-mailing the audit is for admins only (the e-mail route is admin-only, BUG-366): the page
// reads the signed-in user with useUser (lib/hooks/use-auth.ts, mocked here) and shows the
// Email button and its form to an admin: role "ADMIN", compared exactly, what GET /auth/me
// sends and the backend checks (core/deps.py require_admin). is_superuser, which the backend
// never sends, makes nobody an admin (BUG-482). Export PDF is for all.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { render, screen, fireEvent } from '@testing-library/react';
import type { AuditEmailRequest } from '@/lib/api/retrospective-audit-report';
import type { components } from '@/types/api-generated';
import type { RetrospectiveAuditResponse } from '@/types/retrospective-audit';
import type { User } from '@/types/user';

const hooks = vi.hoisted(() => ({
  useLatestAudit: vi.fn(),
  exportPdf: vi.fn<(lookbackDays: number) => Promise<void>>(),
  sendEmail: vi.fn<(request: AuditEmailRequest) => Promise<void>>(),
  reset: vi.fn<() => void>(),
  exporting: { loading: false },
  emailing: { loading: false, sent: false, error: null as string | null },
}));

vi.mock('@/lib/hooks/use-retrospective-audit', () => ({
  useLatestAudit: hooks.useLatestAudit,
}));

vi.mock('@/lib/hooks/use-retrospective-audit-report', () => ({
  useExportAuditPdf: () => ({ exportPdf: hooks.exportPdf, loading: hooks.exporting.loading }),
  useEmailAuditPdf: () => ({ sendEmail: hooks.sendEmail, reset: hooks.reset, ...hooks.emailing }),
}));

const auth = vi.hoisted(() => ({ useUser: vi.fn() }));

vi.mock('@/lib/hooks/use-auth', () => ({ useUser: auth.useUser }));

import RetrospectiveAuditPage from '@/app/(dashboard)/analytics/audit/page';

const PAGE_SOURCE = resolve(dirname(fileURLToPath(import.meta.url)), '../page.tsx');

const AUDIT: RetrospectiveAuditResponse = {
  id: 'audit-1',
  user_id: 'user-1',
  created_at: '2026-12-10T12:00:00Z',
  summary: {
    total_products_analyzed: 1,
    lookback_days: 90,
    analysis_period_start: '2026-09-11T12:00:00Z',
    analysis_period_end: '2026-12-10T12:00:00Z',
    assumed_daily_units: 5,
    total_estimated_impact: '1234.56',
    total_lost_revenue: '1000.00',
    total_missed_margin: '234.56',
    avg_days_overpriced: '12',
    avg_days_underpriced: '3',
    avg_overpriced_gap_percent: '4.2',
    top_loss_products: ['Blue Mug'],
    monthly_projected_loss: '411.52',
    annual_projected_loss: '5007.00',
  },
  sku_results: [
    {
      product_id: 'p-1',
      product_name: 'Blue Mug',
      sku: 'MUG-BLUE',
      category: 'Kitchen',
      current_price: '24.00',
      current_competitor_avg: '22.50',
      current_gap_percent: '6.7',
      competitor_count: 2,
      competitor_names: ['Mugs R Us', 'CupCo'],
      days_overpriced: 60,
      avg_overpriced_gap_percent: '5.1',
      estimated_lost_revenue: '1000.00',
      days_underpriced: 10,
      avg_underpriced_gap_percent: '-3.0',
      estimated_missed_margin: '234.56',
      days_aligned: 20,
      total_estimated_impact: '1234.56',
      daily_gaps: [],
    },
  ],
  methodology: 'Daily prices compared with the competitor average over the period.',
};

const MERCHANT: User = {
  id: 'user-1',
  email: 'merchant@example.com',
  full_name: 'Mia Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-01-05T09:00:00Z',
  updated_at: null,
};

/** The User type still lists is_superuser, but the backend has none and checks the role only. */
const SUPERUSER_NOT_ADMIN: User = {
  ...MERCHANT,
  id: 'user-3',
  email: 'super@example.com',
  full_name: 'Sam Super',
  is_superuser: true,
};

/** A User object written before the type had a role. */
const NO_ROLE: User = {
  id: 'user-2',
  email: 'old@example.com',
  full_name: 'Otto Old',
  is_active: true,
  created_at: '2026-01-05T09:00:00Z',
  updated_at: null,
};

/**
 * GET /api/v1/auth/me as the backend sends it (UserResponse, backend/schemas/auth.py): a `role`
 * ("ADMIN" or "USER") and no `is_superuser`. useUser() hands this JSON to the page as it is.
 */
type MeResponse = components['schemas']['UserResponse'];

const ME_MERCHANT: MeResponse = {
  id: 'user-1',
  email: 'merchant@example.com',
  username: null,
  full_name: 'Mia Merchant',
  role: 'USER',
  is_active: true,
  email_verified: true,
  created_at: '2026-01-05T09:00:00Z',
  updated_at: null,
};

const ME_ADMIN: MeResponse = {
  ...ME_MERCHANT,
  id: 'admin-1',
  email: 'admin@example.com',
  full_name: 'Ada Admin',
  role: 'ADMIN',
};

/** What useUser() reports: the signed-in user once loaded; no data while loading or signed out. */
function signedIn(user: User | MeResponse | undefined, { isLoading = false } = {}) {
  auth.useUser.mockReturnValue({ data: user, isLoading, error: null });
}

/** The form the e-mail modal renders around its submit button. */
function emailForm(): HTMLFormElement {
  const form = screen.getByRole('button', { name: /Send Audit PDF/ }).closest('form');
  if (!form) throw new Error('the e-mail modal has no form');
  return form;
}

function openEmailModal() {
  fireEvent.click(screen.getByRole('button', { name: /^Email$/ }));
}

describe('Retrospective audit page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    hooks.useLatestAudit.mockReturnValue({ data: AUDIT, isLoading: false, error: null });
    // Only an admin gets the Email button: the e-mail tests below run as one, as GET /auth/me
    // sends it (role ADMIN, no is_superuser).
    signedIn(ME_ADMIN);
    hooks.exporting.loading = false;
    hooks.emailing.loading = false;
    hooks.emailing.sent = false;
    hooks.emailing.error = null;
  });

  it('reads no token and sends no request itself', () => {
    const source = readFileSync(PAGE_SOURCE, 'utf8');

    expect(source).not.toMatch(/localStorage|sessionStorage/);
    expect(source).not.toMatch(/\bfetch\(/);
    expect(source).not.toMatch(/getBearerToken|Authorization/);
    expect(source).not.toMatch(/from ['"]@\/lib\/api\//);
    expect(source).not.toMatch(/from ['"]@\/lib\/auth\//);
  });

  it('shows the audit for the default 90 days', () => {
    render(<RetrospectiveAuditPage />);

    expect(hooks.useLatestAudit).toHaveBeenLastCalledWith(90);
    expect(screen.getByText('Retrospective Pricing Audit')).not.toBeNull();
    expect(screen.getAllByText('$1,235').length).toBeGreaterThan(0);
    expect(screen.getByText('Assumes 5 sales a day of each product, not your real sales')).not.toBeNull(); // BUG-738
    expect(screen.getByText('Blue Mug')).not.toBeNull();
  });

  it('exports the PDF for the lookback shown', () => {
    render(<RetrospectiveAuditPage />);

    fireEvent.click(screen.getByRole('button', { name: /Export PDF/ }));
    expect(hooks.exportPdf).toHaveBeenLastCalledWith(90);

    fireEvent.click(screen.getByRole('button', { name: '30d' }));
    expect(hooks.useLatestAudit).toHaveBeenLastCalledWith(30);
    fireEvent.click(screen.getByRole('button', { name: /Export PDF/ }));
    expect(hooks.exportPdf).toHaveBeenLastCalledWith(30);
    expect(hooks.exportPdf).toHaveBeenCalledTimes(2);
  });

  it('shows the export in progress and disables the button meanwhile', () => {
    hooks.exporting.loading = true;
    render(<RetrospectiveAuditPage />);

    const button = screen.getByRole('button', { name: /Generating/ }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(screen.queryByRole('button', { name: /Export PDF/ })).toBeNull();
  });

  it('e-mails the audit PDF with what the form holds, trimmed', () => {
    render(<RetrospectiveAuditPage />);
    openEmailModal();

    fireEvent.change(screen.getByPlaceholderText('prospect@store.com'), {
      target: { value: '  prospect@store.com ' },
    });
    fireEvent.change(screen.getByPlaceholderText(/Their Store Name/), {
      target: { value: ' Acme Outdoors ' },
    });
    fireEvent.change(screen.getByPlaceholderText(/Optional message/), {
      target: { value: 'As promised, the numbers.' },
    });
    fireEvent.submit(emailForm());

    expect(hooks.sendEmail).toHaveBeenCalledTimes(1);
    expect(hooks.sendEmail).toHaveBeenCalledWith({
      to_email: 'prospect@store.com',
      lookback_days: 90,
      store_name: 'Acme Outdoors',
      personal_note: 'As promised, the numbers.',
    });
  });

  it('leaves the blank optional fields out of the e-mail request', () => {
    render(<RetrospectiveAuditPage />);
    fireEvent.click(screen.getByRole('button', { name: '180d' }));
    openEmailModal();

    fireEvent.change(screen.getByPlaceholderText('prospect@store.com'), {
      target: { value: 'prospect@store.com' },
    });
    fireEvent.submit(emailForm());

    const [request] = hooks.sendEmail.mock.calls[0];
    expect(request).toEqual({ to_email: 'prospect@store.com', lookback_days: 180 });
    expect(request.store_name).toBeUndefined();
    expect(request.personal_note).toBeUndefined();
  });

  it('sends nothing while the recipient is blank', () => {
    render(<RetrospectiveAuditPage />);
    openEmailModal();

    fireEvent.change(screen.getByPlaceholderText('prospect@store.com'), {
      target: { value: '   ' },
    });
    fireEvent.submit(emailForm());

    expect(hooks.sendEmail).not.toHaveBeenCalled();
  });

  it('shows the error the e-mail hook reports', () => {
    hooks.emailing.error = 'Failed to send email: SendGrid quota exceeded';
    render(<RetrospectiveAuditPage />);
    openEmailModal();

    expect(screen.getByText('Failed to send email: SendGrid quota exceeded')).not.toBeNull();
  });

  it('shows the e-mail as sent, and Done resets the hook and closes the modal', () => {
    hooks.emailing.sent = true;
    render(<RetrospectiveAuditPage />);
    openEmailModal();

    expect(screen.getByText('Email sent!')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Done' }));

    expect(hooks.reset).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Email sent!')).toBeNull();
  });

  describe('who may e-mail it (admins only, BUG-366)', () => {
    const emailButton = () => screen.queryByRole('button', { name: /^Email$/ });
    const emailModal = () => screen.queryByText('Email Audit Report');

    it.each([
      { who: 'an admin, as GET /auth/me sends one (role ADMIN, no is_superuser)', user: ME_ADMIN },
      { who: 'an admin as the User type declares one (role ADMIN)', user: { ...MERCHANT, role: 'ADMIN' } },
    ])('gives $who both Email and Export PDF', ({ user }) => {
      signedIn(user);
      render(<RetrospectiveAuditPage />);

      expect(screen.getByRole('button', { name: /Export PDF/ })).not.toBeNull();
      expect(emailButton()).not.toBeNull();

      openEmailModal();
      expect(emailModal()).not.toBeNull();
    });

    it.each([
      { who: 'a merchant, as GET /auth/me sends one (role USER)', signIn: () => signedIn(ME_MERCHANT) },
      {
        // require_admin compares the role exactly: "admin" is no admin to the backend either.
        who: 'a role that is not exactly ADMIN',
        signIn: () => signedIn({ ...ME_MERCHANT, role: 'admin' }),
      },
      // The backend has no is_superuser and checks the role only (BUG-482).
      { who: 'a user with is_superuser but role USER', signIn: () => signedIn(SUPERUSER_NOT_ADMIN) },
      { who: 'a user still loading', signIn: () => signedIn(undefined, { isLoading: true }) },
      { who: 'no signed-in user', signIn: () => signedIn(undefined) },
      { who: 'a user object without a role', signIn: () => signedIn(NO_ROLE) },
    ])('gives $who Export PDF only', ({ signIn }) => {
      signIn();
      render(<RetrospectiveAuditPage />);

      expect(emailButton()).toBeNull();
      expect(emailModal()).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: /Export PDF/ }));
      expect(hooks.exportPdf).toHaveBeenLastCalledWith(90);
    });

    it('shows Email once the user has loaded as an admin', () => {
      signedIn(undefined, { isLoading: true });
      const { rerender } = render(<RetrospectiveAuditPage />);
      expect(emailButton()).toBeNull();

      signedIn(ME_ADMIN);
      rerender(<RetrospectiveAuditPage />);
      expect(emailButton()).not.toBeNull();
    });

    it.each([
      { who: 'a merchant (role USER)', user: ME_MERCHANT },
      { who: 'a user with is_superuser but role USER', user: SUPERUSER_NOT_ADMIN },
    ])('offers $who no other way into the e-mail form', ({ user }) => {
      signedIn(user);
      render(<RetrospectiveAuditPage />);

      // Open the SKU detail panel too, then press every button the page shows.
      fireEvent.click(screen.getByText('Blue Mug'));
      for (const button of screen.getAllByRole('button')) fireEvent.click(button);

      expect(emailModal()).toBeNull();
      expect(screen.queryByRole('button', { name: /Send Audit PDF/ })).toBeNull();
      expect(hooks.sendEmail).not.toHaveBeenCalled();
    });

    it.each([
      { change: 'is no longer an admin', user: ME_MERCHANT },
      { change: 'is signed out', user: undefined },
    ])('closes an open e-mail form when the user $change', ({ user }) => {
      signedIn(ME_ADMIN);
      const { rerender } = render(<RetrospectiveAuditPage />);
      openEmailModal();
      expect(emailModal()).not.toBeNull();

      signedIn(user);
      rerender(<RetrospectiveAuditPage />);

      expect(emailModal()).toBeNull();
      expect(emailButton()).toBeNull();
      expect(screen.getByRole('button', { name: /Export PDF/ })).not.toBeNull();
    });
  });
});

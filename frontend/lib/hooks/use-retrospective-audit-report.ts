'use client';

/**
 * Retrospective Audit Report hooks: download the audit as a PDF, or e-mail it.
 *
 * Component state, not useMutation: these two report their failures the way the audit page
 * always has: the e-mail modal shows the message, a failed export is logged. (The app's
 * MutationCache in app/providers.tsx toasts only mutations flagged meta: { toastErrors: true }.)
 */
import { useState } from 'react';
import {
  retrospectiveAuditReportApi,
  type AuditEmailRequest,
} from '@/lib/api/retrospective-audit-report';

/** Hand a file to the browser as a download. */
function saveFile(file: Blob, filename: string): void {
  const url = URL.createObjectURL(file);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

/** Download the audit for the last `lookbackDays` days as pricing-audit-<days>d.pdf. */
export function useExportAuditPdf() {
  const [loading, setLoading] = useState(false);

  async function exportPdf(lookbackDays: number): Promise<void> {
    setLoading(true);
    try {
      const pdf = await retrospectiveAuditReportApi.downloadPdf(lookbackDays);
      saveFile(pdf, `pricing-audit-${lookbackDays}d.pdf`);
    } catch (err) {
      console.error('PDF export failed:', err);
    } finally {
      setLoading(false);
    }
  }

  return { exportPdf, loading };
}

/** E-mail the audit PDF. `sent` and `error` describe the last attempt; reset() clears them. */
export function useEmailAuditPdf() {
  const [loading, setLoading] = useState(false);
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function sendEmail(request: AuditEmailRequest): Promise<void> {
    setLoading(true);
    setError(null);
    setSent(false);

    try {
      await retrospectiveAuditReportApi.emailPdf(request);
      setSent(true);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to send email');
    } finally {
      setLoading(false);
    }
  }

  function reset(): void {
    setSent(false);
    setError(null);
  }

  return { sendEmail, loading, sent, error, reset };
}

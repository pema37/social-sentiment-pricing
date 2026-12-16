/**
 * Retrospective Audit Report API: the audit as a PDF, downloaded or e-mailed.
 *
 *   POST /api/v1/audit/retrospective/pdf    backend/api/v1/routes/retrospective_audit.py
 *   POST /api/v1/audit/retrospective/email  backend/api/v1/routes/audit_email.py
 */
import { api } from './client';

/** Body of POST /audit/retrospective/email (AuditEmailRequest in audit_email.py). */
export interface AuditEmailRequest {
  to_email: string;
  /** 7 to 365 days. */
  lookback_days: number;
  /** Shown in the e-mail's subject line: one line. */
  store_name?: string;
  /** Included in the e-mail body. */
  personal_note?: string;
}

/** Answer of POST /audit/retrospective/email (AuditEmailResponse in audit_email.py). */
export interface AuditEmailResponse {
  success: boolean;
  message: string;
  message_id?: string | null;
}

export const retrospectiveAuditReportApi = {
  /** Generate the audit and e-mail it as a PDF attachment. */
  emailPdf: (request: AuditEmailRequest) =>
    api.post<AuditEmailResponse>('/api/v1/audit/retrospective/email', request),

  /**
   * Generate the audit as a PDF. Every failure rejects with an ApiError.
   *
   * With api.postBlob, not api.post: the answer is application/pdf, and api.post reads every
   * answer as JSON. It is the shared client's request all the same: the session cookies, the
   * Shopify session token, and after a 401 one refresh of the session and one retry.
   */
  downloadPdf: (lookbackDays: number): Promise<Blob> =>
    api.postBlob('/api/v1/audit/retrospective/pdf', { lookback_days: lookbackDays }),
};

// frontend/lib/domain/alerts.ts
// Domain layer: Transforms between form data and API shapes
// Single place to fix when API changes - components don't know API details

import { z } from 'zod';
import { parseTimestamp } from './dates';
import type { 
  Alert,
  AlertConfiguration,
  AlertConfigurationCreate,
  AlertConfigurationUpdate,
  AlertType,
  AlertSeverity,
  AlertChannel,
  AlertStatus,
} from '@/types/alert';

// ============================================
// CONSTANTS
// ============================================

const ALERT_TYPE_NAMES: Record<AlertType, string> = {
  sentiment_drop: 'Sentiment Drop',
  sentiment_spike: 'Sentiment Spike',
  volume_surge: 'Volume Surge',
  viral_mention: 'Viral Mention',
  competitor_price_change: 'Competitor Price Change',
  price_recommendation: 'Price Recommendation',
  price_applied: 'Price Applied',
  trend_detected: 'Trend Detected',
  anomaly_detected: 'Anomaly Detected',
};

/**
 * The alert types that read social data (mentions and their sentiment). The backend's
 * alert evaluator has them switched off (SENTIMENT_ALERTS_ENABLED) or has no detector for them,
 * so a configuration of one of these types makes no alert yet (BUG-390, BUG-917).
 */
export const SOCIAL_DATA_ALERT_TYPES: readonly AlertType[] = [
  'sentiment_drop',
  'sentiment_spike',
  'volume_surge',
  'viral_mention',
  'trend_detected',
  'anomaly_detected',
];

export const SOCIAL_DATA_LABEL_SUFFIX = ' (needs social data)';

export function alertTypeNeedsSocialData(type: AlertType): boolean {
  return SOCIAL_DATA_ALERT_TYPES.includes(type);
}

/** The options of the alert-type picker: the types that need social data say so. */
export const ALERT_TYPES: { value: AlertType; label: string }[] = (
  Object.keys(ALERT_TYPE_NAMES) as AlertType[]
).map((value) => ({
  value,
  label: alertTypeNeedsSocialData(value)
    ? `${ALERT_TYPE_NAMES[value]}${SOCIAL_DATA_LABEL_SUFFIX}`
    : ALERT_TYPE_NAMES[value],
}));

export const ALERT_SEVERITIES: { value: AlertSeverity; label: string; color: string }[] = [
  { value: 'low', label: 'Low', color: 'gray' },
  { value: 'medium', label: 'Medium', color: 'yellow' },
  { value: 'high', label: 'High', color: 'orange' },
  { value: 'critical', label: 'Critical', color: 'red' },
];

/** Where an alert goes besides the app. Every alert is listed there, so that is no choice (BUG-1020). */
export const ALERT_CHANNELS: { value: AlertChannel; label: string }[] = [
  { value: 'email', label: 'Email' },
  { value: 'slack', label: 'Slack' },
  { value: 'webhook', label: 'Webhook' },
];

/** The channels with in_app among them: an alert that has no channel at all is never made. */
export function withInApp(channels: AlertChannel[]): AlertChannel[] {
  return channels.includes('in_app') ? channels : ['in_app', ...channels];
}

/** An alert's channels after the email switch: the others, Slack and webhook, stay. */
export function switchedEmail(channels: AlertChannel[], email: boolean): AlertChannel[] {
  const others = channels.filter((channel) => channel !== 'email');
  return withInApp(email ? ['email', ...others] : others);
}

/** The hosts of Slack's webhooks, as backend/services/notification/slack_service.py has them. */
const SLACK_WEBHOOK_HOSTS = ['hooks.slack.com', 'hooks.slack-gov.com'];

/** Whether the backend sends to this address. Any other is refused: when it is saved, and at each alert. */
export function isSlackWebhookUrl(address: unknown): boolean {
  if (typeof address !== 'string') return false;
  try {
    const { protocol, hostname, port, username, password } = new URL(address.trim());
    return protocol === 'https:' && SLACK_WEBHOOK_HOSTS.includes(hostname) && !port && !username && !password;
  } catch {
    return false;
  }
}

const NOT_DELIVERED: Record<string, string> = {
  email: 'Email: not sent. Check in Settings, Notifications that your address is confirmed.',
  slack: 'Slack: not sent. Check the webhook address in Alert Settings.',
  webhook: 'Webhook: not sent. Check in Alert Settings that the address is right, and that your server answers.',
};

/** What to look at when a channel did not take an alert (Alert.channels_failed). */
export function notDeliveredText(channel: string): string {
  return NOT_DELIVERED[channel] ?? `${channel}: not sent.`;
}

/** Whether every product the alert was for has been deleted: the backend switches it off and keeps the empty list. */
export function lostItsProducts(alert: Pick<AlertConfiguration, 'product_ids'>): boolean {
  return alert.product_ids?.length === 0;
}

/** Whether the alert is made. One without a channel is not; the notification settings could store that. */
export function alertIsOn(alert: Pick<AlertConfiguration, 'is_active' | 'channels'>): boolean {
  return alert.is_active && alert.channels.length > 0;
}

/** Why the merchant gets no alert of this type, for the notification settings; null when alerts come. */
export function whyNoAlerts(type: AlertType, configurations: AlertConfiguration[]): string | null {
  if (alertTypeNeedsSocialData(type)) return 'Not sent yet: needs social data';
  const ofType = configurations.filter((configuration) => configuration.alert_type === type);
  if (ofType.length === 0) return 'Starts when you save';
  return ofType.some(alertIsOn) ? null : 'Off: turn it on in Alert Settings';
}

export const ALERT_STATUSES: { value: AlertStatus; label: string }[] = [
  { value: 'pending', label: 'Pending' },
  { value: 'sent', label: 'Sent' },
  { value: 'failed', label: 'Failed' },
  { value: 'acknowledged', label: 'Acknowledged' },
  { value: 'resolved', label: 'Resolved' },
];

// ============================================
// ZOD SCHEMAS
// ============================================

const alertTypes = [
  'sentiment_drop',
  'sentiment_spike',
  'volume_surge',
  'viral_mention',
  'competitor_price_change',
  'price_recommendation',
  'price_applied',
  'trend_detected',
  'anomaly_detected',
] as const;

const alertChannels = ['email', 'slack', 'webhook', 'in_app'] as const;

// The backend's limits (backend/schemas/alert.py, BUG-390): a longer cooldown or more
// alerts a day is refused with a 422.
export const MAX_COOLDOWN_MINUTES = 10080;
export const MAX_ALERTS_PER_DAY = 100;

/** One of the two thresholds of an alert: how the form asks for it, and the values it takes. */
export interface ThresholdField {
  label: string;
  help: string;
  placeholder: string;
  min: number;
  max?: number;
  step: number | 'any';
}

/**
 * The thresholds of each type that has them, and what they mean there: the conditions
 * `threshold_value` and `threshold_percent` as backend/services/notification/alert_rules.py reads
 * them. The form offered a value from -1 to 1 for every type, also for prices (BUG-919).
 */
export const THRESHOLD_FIELDS: Partial<Record<AlertType, { value: ThresholdField; percent: ThresholdField }>> = {
  competitor_price_change: {
    value: {
      label: 'Smallest Change (amount)',
      help: "Only when the price changes by at least this amount, in the price's own currency",
      placeholder: 'e.g., 5.00',
      min: 0,
      step: 0.01,
    },
    percent: {
      label: 'Smallest Change (%)',
      help: 'Only when the price changes by at least this percentage (5 if empty)',
      placeholder: 'e.g., 15',
      min: 0,
      step: 'any',
    },
  },
  volume_surge: {
    value: {
      label: 'Smallest Number of Mentions',
      help: 'Only when the last 24 hours had at least this many',
      placeholder: 'e.g., 50',
      min: 0,
      step: 1,
    },
    percent: {
      label: 'Smallest Increase (%)',
      help: 'Only when mentions grow by at least this percentage in a day (100 if empty)',
      placeholder: 'e.g., 150',
      min: 0,
      step: 'any',
    },
  },
  sentiment_drop: {
    value: {
      label: 'Sentiment Level',
      help: 'Only when sentiment falls below this value (-1 to 1)',
      placeholder: 'e.g., -0.5',
      min: -1,
      max: 1,
      step: 0.01,
    },
    percent: {
      label: 'Smallest Drop (points)',
      help: 'Only when sentiment falls by at least this much in a day: 20 points are 0.2 (20 if empty)',
      placeholder: 'e.g., 30',
      min: 0,
      max: 200,
      step: 'any',
    },
  },
  sentiment_spike: {
    value: {
      label: 'Sentiment Level',
      help: 'Only when sentiment rises above this value (-1 to 1)',
      placeholder: 'e.g., 0.5',
      min: -1,
      max: 1,
      step: 0.01,
    },
    percent: {
      label: 'Smallest Rise (points)',
      help: 'Only when sentiment rises by at least this much in a day: 20 points are 0.2 (20 if empty)',
      placeholder: 'e.g., 30',
      min: 0,
      max: 200,
      step: 'any',
    },
  },
};

/**
 * Alert configuration form schema
 */
export const alertConfigFormSchema = z.object({
  name: z.string().trim().min(1, 'Name is required'),
  description: z.string(),
  alert_type: z.enum(alertTypes),
  is_active: z.boolean(),
  product_ids: z.array(z.string()),
  channels: z.array(z.enum(alertChannels)),
  cooldown_minutes: z.string().refine((val) => {
    if (val === '') return true;
    const num = parseInt(val, 10);
    return !isNaN(num) && num >= 1 && num <= MAX_COOLDOWN_MINUTES;
  }, { message: `Must be between 1 and ${MAX_COOLDOWN_MINUTES} minutes (a week)` }),
  max_per_day: z.string().refine((val) => {
    if (val === '') return true;
    const num = parseInt(val, 10);
    return !isNaN(num) && num >= 1 && num <= MAX_ALERTS_PER_DAY;
  }, { message: `Must be between 1 and ${MAX_ALERTS_PER_DAY}` }),
  // Condition fields (varies by alert_type)
  threshold_value: z.string(),
  threshold_percent: z.string(),
  // Channel settings
  slack_webhook_url: z.string(),
  webhook_url: z.string(),
});

// ============================================
// TYPES
// ============================================

export type AlertConfigFormData = z.input<typeof alertConfigFormSchema>;
export type AlertConfigFormErrors = Partial<Record<keyof AlertConfigFormData, string>>;

// ============================================
// UTILITIES
// ============================================

function parseInteger(value: string | number | undefined | null): number | undefined {
  if (value === undefined || value === null || value === '') return undefined;
  if (typeof value === 'number') return isNaN(value) ? undefined : Math.floor(value);
  const num = parseInt(value.toString().trim(), 10);
  return isNaN(num) ? undefined : num;
}

// ============================================
// API → Form
// ============================================

export const DEFAULT_ALERT_CONFIG_FORM: AlertConfigFormData = {
  name: '',
  description: '',
  alert_type: 'sentiment_drop',
  is_active: true,
  product_ids: [],
  channels: ['in_app'],
  cooldown_minutes: '60',
  max_per_day: '10',
  threshold_value: '',
  threshold_percent: '',
  slack_webhook_url: '',
  webhook_url: '',
};

export function alertConfigToFormData(config: Partial<AlertConfiguration>): AlertConfigFormData {
  const conditions = config.conditions ?? {};
  const channelSettings = config.channel_settings ?? {};

  return {
    name: config.name ?? '',
    description: config.description ?? '',
    alert_type: config.alert_type ?? 'sentiment_drop',
    // Off without a channel, as alertIsOn has it
    is_active: (config.is_active ?? true) && config.channels?.length !== 0,
    product_ids: config.product_ids ?? [],
    channels: (config.channels as AlertChannel[]) ?? ['in_app'],
    cooldown_minutes: config.cooldown_minutes?.toString() ?? '60',
    max_per_day: config.max_per_day?.toString() ?? '10',
    threshold_value: (conditions as Record<string, unknown>).threshold_value?.toString() ?? '',
    threshold_percent: (conditions as Record<string, unknown>).threshold_percent?.toString() ?? '',
    slack_webhook_url: (channelSettings as Record<string, unknown>).slack_webhook_url?.toString() ?? '',
    webhook_url: (channelSettings as Record<string, unknown>).webhook_url?.toString() ?? '',
  };
}

// ============================================
// Form → API
// ============================================

export function formDataToCreateAlertConfig(form: AlertConfigFormData): AlertConfigurationCreate {
  const payload: AlertConfigurationCreate = {
    name: form.name.trim(),
    alert_type: form.alert_type,
    is_active: form.is_active,
    channels: withInApp(form.channels),
    cooldown_minutes: parseInteger(form.cooldown_minutes) ?? 60,
    max_per_day: parseInteger(form.max_per_day) ?? 10,
  };

  if (form.description.trim()) payload.description = form.description.trim();
  if (form.product_ids.length > 0) payload.product_ids = form.product_ids;

  // Build conditions based on alert type
  const conditions: Record<string, unknown> = {};
  if (form.threshold_value.trim()) {
    const val = parseFloat(form.threshold_value);
    if (!isNaN(val)) conditions.threshold_value = val;
  }
  if (form.threshold_percent.trim()) {
    const val = parseFloat(form.threshold_percent);
    if (!isNaN(val)) conditions.threshold_percent = val;
  }
  if (Object.keys(conditions).length > 0) payload.conditions = conditions;

  // Build channel settings
  const channelSettings: Record<string, unknown> = {};
  if (form.channels.includes('slack') && form.slack_webhook_url.trim()) {
    channelSettings.slack_webhook_url = form.slack_webhook_url.trim();
  }
  if (form.channels.includes('webhook') && form.webhook_url.trim()) {
    channelSettings.webhook_url = form.webhook_url.trim();
  }
  if (Object.keys(channelSettings).length > 0) payload.channel_settings = channelSettings;

  return payload;
}

/** The channel settings the form has a field for. */
const FORM_CHANNEL_SETTINGS = ['slack_webhook_url', 'webhook_url'];

/**
 * `saved` holds the alert's channel settings as they are: an update replaces all of them, so those
 * the form has no field for (a webhook's signing secret, which only the API sets) go back with it.
 */
export function formDataToUpdateAlertConfig(
  form: AlertConfigFormData,
  saved: Record<string, unknown> = {}
): AlertConfigurationUpdate {
  const conditions: Record<string, unknown> = {};
  if (form.threshold_value.trim()) {
    const val = parseFloat(form.threshold_value);
    if (!isNaN(val)) conditions.threshold_value = val;
  }
  if (form.threshold_percent.trim()) {
    const val = parseFloat(form.threshold_percent);
    if (!isNaN(val)) conditions.threshold_percent = val;
  }

  const channelSettings: Record<string, unknown> = Object.fromEntries(
    Object.entries(saved).filter(([setting]) => !FORM_CHANNEL_SETTINGS.includes(setting))
  );
  if (form.channels.includes('slack') && form.slack_webhook_url.trim()) {
    channelSettings.slack_webhook_url = form.slack_webhook_url.trim();
  }
  if (form.channels.includes('webhook') && form.webhook_url.trim()) {
    channelSettings.webhook_url = form.webhook_url.trim();
  }

  // Null only where it means something to the API: no description, every product.
  return {
    name: form.name.trim() || null,
    description: form.description.trim() || null,
    is_active: form.is_active,
    product_ids: form.product_ids.length > 0 ? form.product_ids : null,
    channels: withInApp(form.channels),
    conditions,
    channel_settings: channelSettings,
    cooldown_minutes: parseInteger(form.cooldown_minutes) ?? 60,
    max_per_day: parseInteger(form.max_per_day) ?? 10,
  };
}

/**
 * What an edit changes: where the form differs from the loaded alert. The API keeps the rest. Until
 * 2026-12-30 a save sent the whole alert, and put back what had been changed elsewhere since.
 *
 * sentBefore: the fields that earlier saves of the form sent. A save that failed can be stored (its
 * answer was lost), so they are sent again, also where the merchant put back what was loaded.
 */
export function alertConfigChanges(
  form: AlertConfigFormData,
  loaded: AlertConfiguration,
  sentBefore: string[] = []
): AlertConfigurationUpdate {
  const before: AlertConfigurationUpdate = {
    ...formDataToUpdateAlertConfig(alertConfigToFormData(loaded), loaded.channel_settings),
    // As they are stored: the form shows an alert without a channel as off, and an empty list of
    // products (they were deleted) is not every product.
    is_active: loaded.is_active,
    channels: loaded.channels,
    product_ids: loaded.product_ids,
  };
  return Object.fromEntries(
    Object.entries(formDataToUpdateAlertConfig(form, loaded.channel_settings)).filter(
      ([field, value]) =>
        sentBefore.includes(field) ||
        JSON.stringify(value) !== JSON.stringify(before[field as keyof AlertConfigurationUpdate])
    )
  );
}

// ============================================
// VALIDATION
// ============================================

export function validateAlertConfigForm(form: AlertConfigFormData): AlertConfigFormErrors {
  const result = alertConfigFormSchema.safeParse(form);
  if (result.success) return {};

  const errors: AlertConfigFormErrors = {};
  for (const issue of result.error.issues) {
    const path = issue.path[0] as keyof AlertConfigFormData;
    if (path && !errors[path]) errors[path] = issue.message;
  }
  return errors;
}

/**
 * Validate and transform for create
 */
export function validateAndCreateAlertConfig(form: AlertConfigFormData): 
  | { success: true; data: AlertConfigurationCreate }
  | { success: false; errors: AlertConfigFormErrors } {
  
  const errors = validateAlertConfigForm(form);
  if (Object.keys(errors).length > 0) return { success: false, errors };
  return { success: true, data: formDataToCreateAlertConfig(form) };
}

/**
 * Validate and transform for update
 */
export function validateAndUpdateAlertConfig(
  form: AlertConfigFormData,
  loaded: AlertConfiguration,
  sentBefore?: string[]
):
  | { success: true; data: AlertConfigurationUpdate }
  | { success: false; errors: AlertConfigFormErrors } {
  
  const errors = validateAlertConfigForm(form);
  if (Object.keys(errors).length > 0) return { success: false, errors };
  return { success: true, data: alertConfigChanges(form, loaded, sentBefore) };
}

// ============================================
// DISPLAY HELPERS
// ============================================

/**
 * Get human-readable alert type label
 */
export function getAlertTypeLabel(type: AlertType): string {
  return Object.prototype.hasOwnProperty.call(ALERT_TYPE_NAMES, type) ? ALERT_TYPE_NAMES[type] : type;
}

/**
 * Get severity color for badges
 */
export function getSeverityColor(severity: AlertSeverity): 'gray' | 'yellow' | 'orange' | 'red' {
  const colors: Record<AlertSeverity, 'gray' | 'yellow' | 'orange' | 'red'> = {
    low: 'gray',
    medium: 'yellow',
    high: 'orange',
    critical: 'red',
  };
  return colors[severity] ?? 'gray';
}

/**
 * Get status color for badges
 */
export function getAlertStatusColor(status: AlertStatus): 'gray' | 'green' | 'red' | 'blue' | 'yellow' {
  const colors: Record<AlertStatus, 'gray' | 'green' | 'red' | 'blue' | 'yellow'> = {
    pending: 'yellow',
    sent: 'green',
    failed: 'red',
    acknowledged: 'blue',
    resolved: 'gray',
  };
  return colors[status] ?? 'gray';
}

/**
 * Get status label
 */
export function getAlertStatusLabel(status: AlertStatus): string {
  const found = ALERT_STATUSES.find(s => s.value === status);
  return found?.label ?? status;
}

/**
 * Format alert time relative to now: "Just now", "5m ago", "3h ago", "2d ago", then the date.
 *
 * "Date unknown" for a timestamp that is missing or does not parse (BUG-492). Every difference
 * was NaN for such a value, so it fell through to toLocaleDateString() and printed "Invalid
 * Date"; null was the 1970 epoch's date ("12/31/1969" west of UTC).
 */
export function formatAlertTime(dateString: string | null | undefined): string {
  const date = parseTimestamp(dateString);
  if (!date) return 'Date unknown';
  const now = new Date();
  const diffMs = now.getTime() - date.getTime();
  const diffMins = Math.floor(diffMs / 60000);
  const diffHours = Math.floor(diffMins / 60);
  const diffDays = Math.floor(diffHours / 24);

  if (diffMins < 1) return 'Just now';
  if (diffMins < 60) return `${diffMins}m ago`;
  if (diffHours < 24) return `${diffHours}h ago`;
  if (diffDays < 7) return `${diffDays}d ago`;
  
  return date.toLocaleDateString();
}

/**
 * Check if alert is unread (pending or sent but not acknowledged)
 */
export function isAlertUnread(alert: Alert): boolean {
  return alert.status === 'pending' || alert.status === 'sent';
}




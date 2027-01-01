import { describe, it, expect } from 'vitest';
import {
  alertConfigToFormData,
  formDataToCreateAlertConfig,
  formDataToUpdateAlertConfig,
  validateAlertConfigForm,
  validateAndCreateAlertConfig,
  alertConfigChanges,
  getAlertTypeLabel,
  isSlackWebhookUrl,
  notDeliveredText,
  getSeverityColor,
  getAlertStatusColor,
  getAlertStatusLabel,
  formatAlertTime,
  isAlertUnread,
  DEFAULT_ALERT_CONFIG_FORM,
  ALERT_TYPES,
  ALERT_CHANNELS,
  MAX_ALERTS_PER_DAY,
  MAX_COOLDOWN_MINUTES,
  SOCIAL_DATA_ALERT_TYPES,
  alertTypeNeedsSocialData,
  alertIsOn,
  switchedEmail,
  whyNoAlerts,
  type AlertConfigFormData,
} from '../alerts';
import type { AlertChannel, AlertConfiguration, AlertType } from '@/types/alert';

describe('validateAlertConfigForm', () => {
  it('requires name', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: '' };
    const errors = validateAlertConfigForm(form);
    expect(errors.name).toBeDefined();
  });

  it('takes a name of spaces for no name', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: '   ' };
    const errors = validateAlertConfigForm(form);
    expect(errors.name).toBe('Name is required');
  });

  // Every alert is listed in the app (BUG-1020): it needs no further channel
  it('takes an alert that goes nowhere but into the app', () => {
    const form: AlertConfigFormData = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', channels: [] };
    expect(validateAlertConfigForm(form)).toEqual({});
  });

  it('passes with valid data', () => {
    const form: AlertConfigFormData = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Critical Alerts',
      channels: ['email', 'in_app'],
    };
    const errors = validateAlertConfigForm(form);
    expect(Object.keys(errors)).toHaveLength(0);
  });

  it('validates cooldown_minutes minimum', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', cooldown_minutes: '0' };
    const errors = validateAlertConfigForm(form);
    expect(errors.cooldown_minutes).toBeDefined();
  });

  it('accepts valid cooldown_minutes', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', cooldown_minutes: '30' };
    const errors = validateAlertConfigForm(form);
    expect(errors.cooldown_minutes).toBeUndefined();
  });

  it('allows empty cooldown_minutes', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', cooldown_minutes: '' };
    const errors = validateAlertConfigForm(form);
    expect(errors.cooldown_minutes).toBeUndefined();
  });

  it('validates max_per_day minimum', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', max_per_day: '0' };
    const errors = validateAlertConfigForm(form);
    expect(errors.max_per_day).toBeDefined();
  });

  it('accepts valid max_per_day', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', max_per_day: '5' };
    const errors = validateAlertConfigForm(form);
    expect(errors.max_per_day).toBeUndefined();
  });
});

describe('formDataToCreateAlertConfig', () => {
  it('includes required fields', () => {
    const form: AlertConfigFormData = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Critical Alerts',
      alert_type: 'sentiment_drop',
      channels: ['email'],
    };
    const request = formDataToCreateAlertConfig(form);
    expect(request.name).toBe('Critical Alerts');
    expect(request.alert_type).toBe('sentiment_drop');
    expect(request.channels).toEqual(['in_app', 'email']);
  });

  it('parses cooldown_minutes as integer', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', cooldown_minutes: '45' };
    const request = formDataToCreateAlertConfig(form);
    expect(request.cooldown_minutes).toBe(45);
  });

  it('parses max_per_day as integer', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', max_per_day: '20' };
    const request = formDataToCreateAlertConfig(form);
    expect(request.max_per_day).toBe(20);
  });

  it('defaults cooldown_minutes to 60', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', cooldown_minutes: '' };
    const request = formDataToCreateAlertConfig(form);
    expect(request.cooldown_minutes).toBe(60);
  });

  it('defaults max_per_day to 10', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', max_per_day: '' };
    const request = formDataToCreateAlertConfig(form);
    expect(request.max_per_day).toBe(10);
  });

  it('omits empty description', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', description: '' };
    const request = formDataToCreateAlertConfig(form);
    expect(request.description).toBeUndefined();
  });

  it('includes description when provided', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', description: 'Important alerts' };
    const request = formDataToCreateAlertConfig(form);
    expect(request.description).toBe('Important alerts');
  });

  it('includes product_ids when provided', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', product_ids: ['p1', 'p2'] };
    const request = formDataToCreateAlertConfig(form);
    expect(request.product_ids).toEqual(['p1', 'p2']);
  });

  it('omits empty product_ids', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', product_ids: [] };
    const request = formDataToCreateAlertConfig(form);
    expect(request.product_ids).toBeUndefined();
  });

  it('builds conditions from threshold fields', () => {
    const form = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Test',
      threshold_value: '0.5',
      threshold_percent: '10',
    };
    const request = formDataToCreateAlertConfig(form);
    expect(request.conditions).toEqual({
      threshold_value: 0.5,
      threshold_percent: 10,
    });
  });

  it('omits conditions when thresholds empty', () => {
    const form = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Test',
      threshold_value: '',
      threshold_percent: '',
    };
    const request = formDataToCreateAlertConfig(form);
    expect(request.conditions).toBeUndefined();
  });

  it('builds channel_settings for slack', () => {
    const form: AlertConfigFormData = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Test',
      channels: ['slack'],
      slack_webhook_url: 'https://hooks.slack.com/xxx',
    };
    const request = formDataToCreateAlertConfig(form);
    expect(request.channel_settings).toEqual({
      slack_webhook_url: 'https://hooks.slack.com/xxx',
    });
  });

  it('builds channel_settings for webhook', () => {
    const form: AlertConfigFormData = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Test',
      channels: ['webhook'],
      webhook_url: 'https://example.com/webhook',
    };
    const request = formDataToCreateAlertConfig(form);
    expect(request.channel_settings).toEqual({
      webhook_url: 'https://example.com/webhook',
    });
  });

  it('ignores slack_webhook_url if slack not in channels', () => {
    const form: AlertConfigFormData = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Test',
      channels: ['email'],
      slack_webhook_url: 'https://hooks.slack.com/xxx',
    };
    const request = formDataToCreateAlertConfig(form);
    expect(request.channel_settings).toBeUndefined();
  });
});

describe('alertConfigChanges', () => {
  const SAVED: AlertConfiguration = {
    id: 'config-1',
    user_id: 'user-1',
    name: 'Competitor moves',
    description: null,
    alert_type: 'competitor_price_change',
    is_active: true,
    product_ids: ['p1'],
    conditions: { threshold_percent: 15 },
    channels: ['email', 'in_app'],
    channel_settings: {},
    cooldown_minutes: 60,
    max_per_day: 10,
    created_at: '2026-12-01T09:00:00Z',
    updated_at: '2026-12-01T09:00:00Z',
    last_triggered_at: null,
  };
  const edited = (change: Partial<AlertConfigFormData>, saved = SAVED) =>
    alertConfigChanges({ ...alertConfigToFormData(saved), ...change }, saved);

  it('is empty for a form that nobody touched, and else holds what was changed', () => {
    expect(edited({})).toEqual({});
    expect(edited({ name: ' Moves ' })).toEqual({ name: 'Moves' });
    expect(edited({ threshold_value: '2' })).toEqual({ conditions: { threshold_value: 2, threshold_percent: 15 } });
    expect(edited({ product_ids: [] })).toEqual({ product_ids: null });
  });

  // Stored so by the notification settings of old: the alert is off, whatever is_active says.
  it('leaves an alert without a channel off, until the merchant switches it on', () => {
    const silent = { ...SAVED, channels: [] };
    expect(alertConfigToFormData(silent).is_active).toBe(false);
    expect(edited({ name: 'Moves' }, silent)).toEqual({ name: 'Moves', is_active: false, channels: ['in_app'] });
    expect(edited({ is_active: true }, silent)).toEqual({ channels: ['in_app'] });
  });
});

it.each([
  ['https://hooks.slack.com/services/T0/B0/made-up', true],
  [' https://HOOKS.slack.com:443/services/T0/B0/made-up ', true],
  ['https://hooks.slack-gov.com/services/T0/B0/made-up', true],
  ['http://hooks.slack.com/services/T0/B0/made-up', false],
  ['https://hooks.slack.com:8443/services/T0/B0/made-up', false],
  ['https://someone@hooks.slack.com/services/T0/B0/made-up', false],
  ['https://team.slack.com/archives/C0123', false],
  ['https://hooks.slack.com.example.com/services/T0/B0/made-up', false],
  ['hooks.slack.com/services/T0/B0/made-up', false],
  ['', false],
  [undefined, false],
])('a Slack webhook is one the backend sends to: %s', (address, isOne) => {
  // backend/tests/test_alert_slack_address.py asks the backend's own check about the same addresses.
  expect(isSlackWebhookUrl(address)).toBe(isOne);
});

it('says what to look at when a channel did not take an alert', () => {
  expect(notDeliveredText('slack')).toBe('Slack: not sent. Check the webhook address in Alert Settings.');
  expect(notDeliveredText('sms')).toBe('sms: not sent.');
});

describe('formDataToUpdateAlertConfig', () => {
  it('returns null for empty name', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: '' };
    const request = formDataToUpdateAlertConfig(form);
    expect(request.name).toBeNull();
  });

  it('returns null for empty description', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', description: '' };
    const request = formDataToUpdateAlertConfig(form);
    expect(request.description).toBeNull();
  });

  it('returns null for empty product_ids', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', product_ids: [] };
    const request = formDataToUpdateAlertConfig(form);
    expect(request.product_ids).toBeNull();
  });

  // It sent null for both until 2026-12-24. The API stored the null and could not read it again:
  // the edit, and from then on the merchant's list of configurations, answered 500.
  it('sends empty conditions and channel settings, not null', () => {
    const form: AlertConfigFormData = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Competitor moves',
      channels: ['email', 'in_app'],
    };
    // backend/tests/test_r3b_alerts2_null_settings.py sends this payload to the route.
    expect(formDataToUpdateAlertConfig(form)).toEqual({
      name: 'Competitor moves',
      description: null,
      is_active: true,
      product_ids: null,
      channels: ['email', 'in_app'],
      conditions: {},
      channel_settings: {},
      cooldown_minutes: 60,
      max_per_day: 10,
    });
  });

  // They cannot be empty: a null was refused with "A database error occurred" (503).
  it('defaults an emptied cooldown_minutes and max_per_day as a new configuration does', () => {
    const form = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', cooldown_minutes: '', max_per_day: '' };
    const request = formDataToUpdateAlertConfig(form);
    expect(request.cooldown_minutes).toBe(60);
    expect(request.max_per_day).toBe(10);
  });
});

describe('alertConfigToFormData', () => {
  it('handles empty/partial config', () => {
    const form = alertConfigToFormData({});
    expect(form.name).toBe('');
    expect(form.alert_type).toBe('sentiment_drop');
    expect(form.is_active).toBe(true);
    expect(form.channels).toEqual(['in_app']);
    expect(form.cooldown_minutes).toBe('60');
    expect(form.max_per_day).toBe('10');
  });

  it('maps all fields correctly', () => {
    const config = {
      name: 'Critical Alerts',
      description: 'Important notifications',
      alert_type: 'viral_mention' as const,
      is_active: false,
      product_ids: ['p1', 'p2'],
      channels: ['email', 'slack'] as AlertChannel[],
      cooldown_minutes: 30,
      max_per_day: 5,
      conditions: { threshold_value: 0.8, threshold_percent: 15 },
      channel_settings: { slack_webhook_url: 'https://hooks.slack.com/xxx' },
    };
    const form = alertConfigToFormData(config);
    expect(form.name).toBe('Critical Alerts');
    expect(form.description).toBe('Important notifications');
    expect(form.alert_type).toBe('viral_mention');
    expect(form.is_active).toBe(false);
    expect(form.product_ids).toEqual(['p1', 'p2']);
    expect(form.channels).toEqual(['email', 'slack']);
    expect(form.cooldown_minutes).toBe('30');
    expect(form.max_per_day).toBe('5');
    expect(form.threshold_value).toBe('0.8');
    expect(form.threshold_percent).toBe('15');
    expect(form.slack_webhook_url).toBe('https://hooks.slack.com/xxx');
  });
});

describe('validateAndCreateAlertConfig', () => {
  it('returns success with valid data', () => {
    const form: AlertConfigFormData = {
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Test Alert',
      channels: ['email'],
    };
    const result = validateAndCreateAlertConfig(form);
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.name).toBe('Test Alert');
    }
  });

  it('returns errors with invalid data', () => {
    const form: AlertConfigFormData = { ...DEFAULT_ALERT_CONFIG_FORM, name: '', max_per_day: '0' };
    const result = validateAndCreateAlertConfig(form);
    expect(result.success).toBe(false);
    if (!result.success) {
      expect(result.errors.name).toBeDefined();
      expect(result.errors.max_per_day).toBeDefined();
    }
  });
});

describe('display helpers', () => {
  describe('getAlertTypeLabel', () => {
    it('returns label for known types', () => {
      expect(getAlertTypeLabel('sentiment_drop')).toBe('Sentiment Drop');
      expect(getAlertTypeLabel('viral_mention')).toBe('Viral Mention');
      expect(getAlertTypeLabel('price_applied')).toBe('Price Applied');
    });

    it('returns type as-is for unknown types', () => {
      expect(getAlertTypeLabel('unknown_type' as never)).toBe('unknown_type');
    });
  });

  describe('getSeverityColor', () => {
    it('returns correct colors', () => {
      expect(getSeverityColor('low')).toBe('gray');
      expect(getSeverityColor('medium')).toBe('yellow');
      expect(getSeverityColor('high')).toBe('orange');
      expect(getSeverityColor('critical')).toBe('red');
    });

    it('defaults to gray for unknown', () => {
      expect(getSeverityColor('unknown' as never)).toBe('gray');
    });
  });

  describe('getAlertStatusColor', () => {
    it('returns correct colors', () => {
      expect(getAlertStatusColor('pending')).toBe('yellow');
      expect(getAlertStatusColor('sent')).toBe('green');
      expect(getAlertStatusColor('failed')).toBe('red');
      expect(getAlertStatusColor('acknowledged')).toBe('blue');
      expect(getAlertStatusColor('resolved')).toBe('gray');
    });
  });

  describe('getAlertStatusLabel', () => {
    it('returns correct labels', () => {
      expect(getAlertStatusLabel('pending')).toBe('Pending');
      expect(getAlertStatusLabel('sent')).toBe('Sent');
      expect(getAlertStatusLabel('acknowledged')).toBe('Acknowledged');
    });

    it('returns status as-is for unknown', () => {
      expect(getAlertStatusLabel('unknown' as never)).toBe('unknown');
    });
  });

  describe('formatAlertTime', () => {
    it('formats recent times as "Just now"', () => {
      const now = new Date().toISOString();
      expect(formatAlertTime(now)).toBe('Just now');
    });

    it('formats minutes ago', () => {
      const fiveMinAgo = new Date(Date.now() - 5 * 60 * 1000).toISOString();
      expect(formatAlertTime(fiveMinAgo)).toBe('5m ago');
    });

    it('formats hours ago', () => {
      const threeHoursAgo = new Date(Date.now() - 3 * 60 * 60 * 1000).toISOString();
      expect(formatAlertTime(threeHoursAgo)).toBe('3h ago');
    });

    it('formats days ago', () => {
      const twoDaysAgo = new Date(Date.now() - 2 * 24 * 60 * 60 * 1000).toISOString();
      expect(formatAlertTime(twoDaysAgo)).toBe('2d ago');
    });
  });

  describe('isAlertUnread', () => {
    it('returns true for pending', () => {
      expect(isAlertUnread({ status: 'pending' } as never)).toBe(true);
    });

    it('returns true for sent', () => {
      expect(isAlertUnread({ status: 'sent' } as never)).toBe(true);
    });

    it('returns false for acknowledged', () => {
      expect(isAlertUnread({ status: 'acknowledged' } as never)).toBe(false);
    });

    it('returns false for resolved', () => {
      expect(isAlertUnread({ status: 'resolved' } as never)).toBe(false);
    });
  });
});

describe('constants', () => {
  it('ALERT_TYPES has all types', () => {
    expect(ALERT_TYPES.length).toBeGreaterThan(0);
    expect(ALERT_TYPES.find(t => t.value === 'sentiment_drop')).toBeDefined();
    expect(ALERT_TYPES.find(t => t.value === 'viral_mention')).toBeDefined();
  });

  it('ALERT_CHANNELS has the channels a merchant can choose', () => {
    expect(ALERT_CHANNELS.map((channel) => channel.value)).toEqual(['email', 'slack', 'webhook']);
  });
});

// The In-App switch had no effect of its own (BUG-1020): the app lists every alert, whatever its channels
// are, and without any channel none is made. So in_app is always stored, and is_active says whether it is on.
describe('an alert and the app', () => {
  const alert = (alert_type: AlertType, channels: AlertChannel[], is_active = true) =>
    ({ alert_type, channels, is_active }) as AlertConfiguration;

  it('stores in_app with every alert, once', () => {
    const channels = (chosen: AlertChannel[]) => {
      const form: AlertConfigFormData = { ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', channels: chosen };
      const created = formDataToCreateAlertConfig(form).channels;
      expect(formDataToUpdateAlertConfig(form).channels).toEqual(created);
      return created;
    };
    expect(channels([])).toEqual(['in_app']);
    expect(channels(['slack'])).toEqual(['in_app', 'slack']);
    expect(channels(['email', 'in_app'])).toEqual(['email', 'in_app']);
  });

  it('switches the email and nothing else', () => {
    expect(switchedEmail(['email', 'slack', 'webhook'], false)).toEqual(['in_app', 'slack', 'webhook']);
    expect(switchedEmail(['in_app', 'slack'], true)).toEqual(['email', 'in_app', 'slack']);
    expect(switchedEmail([], true)).toEqual(['in_app', 'email']);
    expect(switchedEmail([], false)).toEqual(['in_app']);
  });

  it('is off when paused, and without a channel', () => {
    expect(alertIsOn(alert('price_applied', ['in_app']))).toBe(true);
    expect(alertIsOn(alert('price_applied', ['email']))).toBe(true);
    expect(alertIsOn(alert('price_applied', ['email'], false))).toBe(false);
    expect(alertIsOn(alert('price_applied', []))).toBe(false);
  });

  it('says why the merchant gets none', () => {
    const paused = alert('competitor_price_change', ['in_app'], false);
    const type = 'competitor_price_change';
    expect(whyNoAlerts(type, [])).toBe('Starts when you save');
    expect(whyNoAlerts(type, [alert('price_applied', ['in_app'])])).toBe('Starts when you save');
    expect(whyNoAlerts(type, [paused])).toBe('Off: turn it on in Alert Settings');
    expect(whyNoAlerts(type, [alert(type, [])])).toBe('Off: turn it on in Alert Settings');
    // One for some products is paused, another one is on
    expect(whyNoAlerts(type, [paused, alert(type, ['email'])])).toBeNull();
    expect(whyNoAlerts('sentiment_drop', [alert('sentiment_drop', ['in_app'])])).toBe('Not sent yet: needs social data');
  });
});



// BUG-390 (2026-12-16): the backend's alert evaluator leaves the types that read social data
// off while ingestion collects mock data only, and refuses a cooldown over a week or more
// than 100 alerts a day.
describe('alert types that need social data', () => {
  it('are the sentiment, volume, viral, trend and anomaly types', () => {
    expect([...SOCIAL_DATA_ALERT_TYPES].sort()).toEqual(
      ['anomaly_detected', 'sentiment_drop', 'sentiment_spike', 'trend_detected', 'viral_mention', 'volume_surge'],
    );
    expect(alertTypeNeedsSocialData('sentiment_drop')).toBe(true);
    expect(alertTypeNeedsSocialData('competitor_price_change')).toBe(false);
  });

  it('say so in the type picker', () => {
    const label = (value: string) => ALERT_TYPES.find((type) => type.value === value)?.label;

    expect(label('sentiment_drop')).toBe('Sentiment Drop (needs social data)');
    expect(label('anomaly_detected')).toBe('Anomaly Detected (needs social data)');
    expect(label('competitor_price_change')).toBe('Competitor Price Change');
    expect(label('price_recommendation')).toBe('Price Recommendation');
    expect(label('price_applied')).toBe('Price Applied');
    expect(ALERT_TYPES).toHaveLength(9);
  });

  it('keep their plain name where an alert is shown', () => {
    expect(getAlertTypeLabel('volume_surge')).toBe('Volume Surge');
  });
});

describe('the limits the backend enforces', () => {
  it('a cooldown of at most a week', () => {
    const at = (cooldown_minutes: string) =>
      validateAlertConfigForm({ ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', cooldown_minutes }).cooldown_minutes;

    expect(MAX_COOLDOWN_MINUTES).toBe(10080);
    expect(at('10080')).toBeUndefined();
    expect(at('10081')).toBeDefined();
  });

  it('at most a hundred alerts a day', () => {
    const at = (max_per_day: string) =>
      validateAlertConfigForm({ ...DEFAULT_ALERT_CONFIG_FORM, name: 'Test', max_per_day }).max_per_day;

    expect(MAX_ALERTS_PER_DAY).toBe(100);
    expect(at('100')).toBeUndefined();
    expect(at('101')).toBeDefined();
  });

  it('no e-mail address is ever sent in the channel settings', () => {
    const request = formDataToCreateAlertConfig({
      ...DEFAULT_ALERT_CONFIG_FORM,
      name: 'Test',
      alert_type: 'competitor_price_change',
      channels: ['email', 'in_app'],
    });

    expect(request.channel_settings).toBeUndefined();
  });
});

'use client';

// Notification Settings Page

import { useState, useEffect, useCallback } from 'react';
import Link from 'next/link';
import { Card, CardTitle } from '@/components/ui';
import { Button } from '@/components/ui/Button';
import { Mail, MessageSquare, Zap, TrendingDown, Users, Save } from 'lucide-react';
import { toast } from '@/lib/hooks/use-toast';
import { useAlertConfigurations, useCreateAlertConfiguration, useUpdateAlertConfiguration } from '@/lib/hooks/use-alerts';
import { switchedEmail, whyNoAlerts } from '@/lib/domain/alerts';
import { EmailConfirmationNotice } from '@/components/features/settings/EmailConfirmationNotice';
import type { AlertType, AlertConfiguration } from '@/types';

interface NotificationSettingDef {
  id: string;
  alertType: AlertType;
  label: string;
  description: string;
  icon: React.ElementType;
  defaultEmail: boolean;
}

const settingDefs: NotificationSettingDef[] = [
  {
    id: 'price_recommendations',
    alertType: 'price_recommendation',
    label: 'Price Recommendations',
    description: 'When new pricing recommendations are generated',
    icon: Zap,
    defaultEmail: true,
  },
  {
    id: 'sentiment_alerts',
    alertType: 'sentiment_drop',
    label: 'Sentiment Alerts',
    description: 'Significant changes in product sentiment',
    icon: TrendingDown,
    defaultEmail: true,
  },
  {
    id: 'competitor_changes',
    alertType: 'competitor_price_change',
    label: 'Competitor Price Changes',
    description: 'When competitors change their prices',
    icon: Users,
    defaultEmail: false,
  },
  {
    id: 'viral_mentions',
    alertType: 'viral_mention',
    label: 'Viral Mentions',
    description: 'When your products are trending on social media',
    icon: MessageSquare,
    defaultEmail: true,
  },
];

/** Whether each alert goes out by email: as stored, or the default of a type without an alert yet. */
function emailSwitches(configs: AlertConfiguration[]): Record<string, boolean> {
  return Object.fromEntries(
    settingDefs.map((def) => {
      const config = configs.find((c) => c.alert_type === def.alertType);
      return [def.id, config ? config.channels.includes('email') : def.defaultEmail];
    })
  );
}

export default function NotificationSettingsPage() {
  const { data: configs, isError, refetch } = useAlertConfigurations();
  const createConfig = useCreateAlertConfiguration();
  const updateConfig = useUpdateAlertConfiguration();

  const [email, setEmail] = useState(() => emailSwitches([]));
  const [isSaving, setIsSaving] = useState(false);
  const [initialized, setInitialized] = useState(false);

  useEffect(() => {
    if (configs && !initialized) {
      setEmail(emailSwitches(configs));
      setInitialized(true);
    }
  }, [configs, initialized]);

  const handleSave = useCallback(async () => {
    if (!configs) return;
    setIsSaving(true);

    try {
      const stored = emailSwitches(configs);
      const promises: Promise<unknown>[] = [];

      for (const def of settingDefs) {
        const existing = configs.find((c) => c.alert_type === def.alertType);
        const channels = switchedEmail(existing?.channels ?? [], email[def.id]);

        if (existing) {
          if (email[def.id] === stored[def.id]) continue;
          promises.push(
            updateConfig.mutateAsync({ id: existing.id, data: { channels } })
          );
        } else {
          promises.push(
            createConfig.mutateAsync({
              name: def.label,
              alert_type: def.alertType,
              channels,
              is_active: true,
            })
          );
        }
      }

      await Promise.all(promises);
      toast.success({ title: 'Preferences saved', message: 'Your notification preferences have been updated' });
    } catch {
      toast.error({ title: 'Save failed', message: 'Could not save notification preferences. Please try again.' });
    } finally {
      setIsSaving(false);
    }
  }, [configs, email, createConfig, updateConfig]);

  return (
    <Card>
      <CardTitle>Notification Preferences</CardTitle>
      <p className="text-sm text-gray-500 mt-1">
        Every alert is listed in the app. Choose which ones you also get by email. To pause an alert, or to
        send it to Slack or a webhook, go to{' '}
        <Link href="/alerts/settings" className="text-blue-600 hover:underline">
          Alert Settings
        </Link>
        .
      </p>
      {isError && !configs && (
        <p role="alert" className="text-sm text-red-600 mt-4">
          Your notification settings could not be loaded.{' '}
          <button type="button" onClick={() => refetch()} className="font-medium underline">
            Try again
          </button>
        </p>
      )}
      <EmailConfirmationNotice />

      <div className="mt-6">
        {/* Header */}
        <div className="flex items-center justify-end pb-3 border-b border-gray-200">
          <div className="flex items-center gap-1 text-sm font-medium text-gray-500">
            <Mail className="w-4 h-4" />
            <span>Email</span>
          </div>
        </div>

        {/* Settings List */}
        <div className="divide-y divide-gray-100">
          {settingDefs.map((def) => {
            const none = configs && whyNoAlerts(def.alertType, configs);
            return (
              <div key={def.id} className="flex items-center justify-between py-4">
                <div className="flex items-center gap-3">
                  <div className="p-2 bg-gray-100 rounded-lg">
                    <def.icon className="w-4 h-4 text-gray-600" />
                  </div>
                  <div>
                    <p className="text-sm font-medium text-gray-900">{def.label}</p>
                    <p className="text-xs text-gray-500">{def.description}</p>
                    {none && <p className="text-xs text-amber-700">{none}</p>}
                  </div>
                </div>

                <button
                  type="button"
                  role="switch"
                  aria-checked={email[def.id]}
                  aria-label={`${def.label} by email`}
                  onClick={() => setEmail((prev) => ({ ...prev, [def.id]: !prev[def.id] }))}
                  disabled={!configs}
                  className={`relative w-10 h-6 rounded-full transition-colors ${
                    email[def.id] ? 'bg-blue-600' : 'bg-gray-200'
                  }`}
                >
                  <span
                    className={`absolute top-1 left-1 w-4 h-4 bg-white rounded-full transition-transform ${
                      email[def.id] ? 'translate-x-4' : 'translate-x-0'
                    }`}
                  />
                </button>
              </div>
            );
          })}
        </div>
      </div>

      <div className="mt-6 pt-4 border-t border-gray-100">
        <Button onClick={handleSave} disabled={isSaving || !configs}>
          <Save className="w-4 h-4 mr-2" />
          {isSaving ? 'Saving...' : 'Save Preferences'}
        </Button>
      </div>
    </Card>
  );
}

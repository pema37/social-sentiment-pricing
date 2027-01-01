'use client';

// Alert configuration card component
import { useState } from 'react';
import { Trash2, Pencil } from 'lucide-react';
import {
  useUpdateAlertConfiguration,
  useDeleteAlertConfiguration
} from '@/lib/hooks/use-alerts';
import { useToast } from '@/lib/hooks/use-toast';
import { alertIsOn, getAlertTypeLabel, isSlackWebhookUrl, lostItsProducts, withInApp } from '@/lib/domain/alerts';
import type { AlertConfiguration, AlertChannel } from '@/types';

interface AlertConfigurationCardProps {
  configuration: AlertConfiguration;
  onEdit: (config: AlertConfiguration) => void;
}

const channelLabels: Record<AlertChannel, string> = {
  email: 'Email',
  in_app: 'In-App',
  slack: 'Slack',
  webhook: 'Webhook',
};

export function AlertConfigurationCard({ configuration, onEdit }: AlertConfigurationCardProps) {
  const [isDeleting, setIsDeleting] = useState(false);
  const toast = useToast();

  const updateConfig = useUpdateAlertConfiguration();
  const deleteConfig = useDeleteAlertConfiguration();

  const isOn = alertIsOn(configuration);
  const hasNoProducts = lostItsProducts(configuration);
  // Saved before 2026-12-30, when any address was taken
  const isSlackRefused =
    configuration.channels.includes('slack') && !isSlackWebhookUrl(configuration.channel_settings.slack_webhook_url);

  const handleToggleActive = () => {
    // An alert that is off for want of a channel needs one to come on again
    const channels = configuration.channels.length > 0 ? {} : { channels: withInApp([]) };
    updateConfig.mutate(
      { id: configuration.id, data: isOn ? { is_active: false } : { is_active: true, ...channels } },
      { onError: () => toast.error('Failed to update alert configuration') },
    );
  };

  const handleDelete = async () => {
    if (!confirm('Delete this alert configuration?')) return;
    
    setIsDeleting(true);
    try {
      await deleteConfig.mutateAsync(configuration.id);
    } catch {
      toast.error('Failed to delete alert configuration');
    } finally {
      setIsDeleting(false);
    }
  };

  return (
    <div className={`bg-white rounded-lg border p-4 ${
      isOn ? 'border-gray-200' : 'border-gray-100 opacity-60'
    }`}>
      <div className="flex items-start justify-between gap-4">
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 mb-1">
            <h3 className="font-medium text-gray-900 truncate">{configuration.name}</h3>
            <span className="px-2 py-0.5 text-xs font-medium bg-gray-100 text-gray-600 rounded-full">
              {getAlertTypeLabel(configuration.alert_type)}
            </span>
          </div>
          
          {configuration.description && (
            <p className="text-sm text-gray-500 mb-2">{configuration.description}</p>
          )}

          <div className="flex flex-wrap gap-1 mt-2">
            {withInApp(configuration.channels).map((channel) => (
              <span
                key={channel}
                className="px-2 py-0.5 text-xs bg-blue-50 text-blue-700 rounded"
              >
                {channelLabels[channel] || channel}
              </span>
            ))}
          </div>

          {hasNoProducts && (
            <p className="mt-2 text-sm text-gray-700">Its products were deleted. Edit the alert to choose others.</p>
          )}
          {isSlackRefused && (
            <p className="mt-2 text-sm text-red-600">
              Slack gets nothing: the address is not a Slack webhook. Edit the alert to correct it.
            </p>
          )}

          <div className="flex items-center gap-4 mt-3 text-xs text-gray-500">
            <span>Cooldown: {configuration.cooldown_minutes}m</span>
            {configuration.max_per_day && (
              <span>Max/day: {configuration.max_per_day}</span>
            )}
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          {/* Toggle */}
          <button
            onClick={handleToggleActive}
            disabled={updateConfig.isPending || (hasNoProducts && !isOn)}
            className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${
              isOn ? 'bg-blue-600' : 'bg-gray-200'
            }`}
            aria-label={isOn ? 'Disable' : 'Enable'}
          >
            <span
              className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                isOn ? 'translate-x-6' : 'translate-x-1'
              }`}
            />
          </button>

          {/* Edit */}
          <button
            onClick={() => onEdit(configuration)}
            className="p-1.5 text-gray-400 hover:text-gray-600 hover:bg-gray-100 rounded"
            aria-label="Edit"
          >
            <Pencil className="w-4 h-4" />
          </button>

          {/* Delete */}
          <button
            onClick={handleDelete}
            disabled={isDeleting}
            className="p-1.5 text-gray-400 hover:text-red-600 hover:bg-red-50 rounded disabled:opacity-50"
            aria-label="Delete"
          >
            <Trash2 className="w-4 h-4" />
          </button>
        </div>
      </div>
    </div>
  );
}

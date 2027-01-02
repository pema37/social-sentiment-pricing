'use client';

// Pricing Settings Page
// Configure auto-approve thresholds and notifications

/* eslint-disable react-hooks/set-state-in-effect */

import { useRouter } from 'next/navigation';
import { useState, useCallback, useEffect, useMemo } from 'react';
import { ArrowLeft, Settings, Save, Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { readPricingSettings, type PricingSettingsErrors, type PricingSettingsForm } from '@/lib/domain/pricing';
import { cn } from '@/lib/utils';
import {
  usePricingSettings,
  useUpdatePricingSettings,
} from '@/lib/hooks/use-pricing';

// ============================================
// COMPONENT
// ============================================

export default function PricingSettingsPage() {
  const router = useRouter();

  // Fetch current settings
  const { data: settings, isLoading, isError, refetch } = usePricingSettings();
  const updateMutation = useUpdatePricingSettings();

  // Compute initial form data from settings - use correct backend field names
  const initialFormData = useMemo<PricingSettingsForm>(() => ({
    auto_approve_enabled: settings?.auto_approve_enabled ?? false,
    auto_approve_max_increase: (settings?.auto_approve_max_increase ?? 5).toString(),
    auto_approve_max_decrease: (settings?.auto_approve_max_decrease ?? 10).toString(),
    auto_approve_min_confidence: (settings?.auto_approve_min_confidence ?? 0.7).toString(),
    min_margin_percent: (settings?.min_margin_percent ?? 10).toString(),
    global_cooldown_hours: (settings?.global_cooldown_hours ?? 24).toString(),
  }), [settings]);

  // Form state - re-initialize when settings change
  const [formData, setFormData] = useState<PricingSettingsForm>(initialFormData);
  const [errors, setErrors] = useState<PricingSettingsErrors>({});
  const [hasChanges, setHasChanges] = useState(false);

  // Reset form when settings change
  useEffect(() => {
    setFormData(initialFormData);
    setErrors({});
    setHasChanges(false);
  }, [initialFormData]);

  // Handle field changes
  const handleChange = useCallback(
    (field: keyof PricingSettingsForm, value: string | boolean) => {
      setFormData((prev) => ({ ...prev, [field]: value }));
      setErrors((prev) => ({ ...prev, [field]: undefined }));
      setHasChanges(true);
    },
    []
  );

  // Handle save - what was changed, once every number is one
  const handleSave = useCallback(async () => {
    const changes = readPricingSettings(formData, initialFormData);
    if (!changes.success) {
      setErrors(changes.errors);
      return;
    }
    if (Object.keys(changes.data).length === 0) {
      setHasChanges(false); // everything is as it was saved
      return;
    }
    try {
      await updateMutation.mutateAsync(changes.data);
      setHasChanges(false);
    } catch (error) {
      console.error('Save error:', error);
    }
  }, [formData, initialFormData, updateMutation]);

  const errorText = (field: keyof PricingSettingsErrors) =>
    errors[field] && <p className="mt-1 text-sm text-red-600">{errors[field]}</p>;

  // Loading state
  if (isLoading) {
    return (
      <div className="p-6 max-w-3xl mx-auto">
        <div className="mb-6">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => router.push('/pricing')}
            className="mb-4"
          >
            <ArrowLeft className="h-4 w-4 mr-2" />
            Back to Pricing
          </Button>
          <div className="h-8 w-48 bg-gray-200 rounded animate-pulse mb-2" />
          <div className="h-5 w-72 bg-gray-100 rounded animate-pulse" />
        </div>

        <div className="space-y-6">
          {[...Array(3)].map((_, i) => (
            <Card key={i} padding="md">
              <div className="animate-pulse space-y-4">
                <div className="h-6 w-40 bg-gray-200 rounded" />
                <div className="h-10 w-full bg-gray-100 rounded-lg" />
              </div>
            </Card>
          ))}
        </div>
      </div>
    );
  }

  // Error state
  // Not when a reload in the background fails: the form keeps what was typed.
  if (isError && !settings) {
    return (
      <div className="p-6 max-w-3xl mx-auto">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => router.push('/pricing')}
          className="mb-4"
        >
          <ArrowLeft className="h-4 w-4 mr-2" />
          Back to Pricing
        </Button>

        <Card padding="md" className="bg-red-50 border-red-200">
          <h3 className="text-red-800 font-medium mb-2">Error Loading Settings</h3>
          <p className="text-red-600 text-sm mb-4">
            Could not load pricing settings. Please try again.
          </p>
          <Button variant="secondary" size="sm" onClick={() => refetch()}>
            Try Again
          </Button>
        </Card>
      </div>
    );
  }

  return (
    <div className="p-6 max-w-3xl mx-auto">
      {/* Header */}
      <div className="flex items-center justify-between mb-6">
        <div>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => router.push('/pricing')}
            className="mb-4"
          >
            <ArrowLeft className="h-4 w-4 mr-2" />
            Back to Pricing
          </Button>

          <h1 className="text-2xl font-bold text-gray-900 flex items-center gap-2">
            <Settings className="h-6 w-6 text-gray-600" />
            Pricing Settings
          </h1>
          <p className="text-gray-600 mt-1">
            Configure automatic pricing behavior
          </p>
        </div>

        <Button
          variant="primary"
          onClick={handleSave}
          disabled={!hasChanges || updateMutation.isPending}
        >
          {updateMutation.isPending ? (
            <Loader2 className="h-4 w-4 mr-2 animate-spin" />
          ) : (
            <Save className="h-4 w-4 mr-2" />
          )}
          Save Changes
        </Button>
      </div>

      {/* Not while a save is on its way: its answer fills the form again. */}
      <fieldset disabled={updateMutation.isPending} className="space-y-6">
        {/* Auto-Approve Settings */}
        <Card padding="md">
          <h2 className="text-lg font-semibold text-gray-900 mb-4">
            Automatic Price Approval
          </h2>

          <div className="space-y-6">
            {/* Auto-approve toggle */}
            <div className="flex items-center justify-between">
              <div>
                <p className="font-medium text-gray-900">Enable Auto-Approve</p>
                <p className="text-sm text-gray-500">
                  Automatically approve low-risk price recommendations. Only for products with Auto-Pricing on: the
                  switch is on each product&apos;s page, and off for a new product.
                </p>
              </div>
              <button
                type="button"
                onClick={() => handleChange('auto_approve_enabled', !formData.auto_approve_enabled)}
                className={cn(
                  'relative inline-flex h-6 w-11 items-center rounded-full transition-colors',
                  formData.auto_approve_enabled ? 'bg-blue-600' : 'bg-gray-200'
                )}
              >
                <span
                  className={cn(
                    'inline-block h-4 w-4 transform rounded-full bg-white transition-transform',
                    formData.auto_approve_enabled ? 'translate-x-6' : 'translate-x-1'
                  )}
                />
              </button>
            </div>

            {/* Max auto-approve increase */}
            <div>
              <label htmlFor="auto_approve_max_increase" className="block text-sm font-medium text-gray-700 mb-1">
                Max Auto-Approve Increase (%)
              </label>
              <p className="text-sm text-gray-500 mb-2">
                Auto-approve price increases up to this percentage
              </p>
              <input
                id="auto_approve_max_increase"
                type="number"
                value={formData.auto_approve_max_increase}
                onChange={(e) => handleChange('auto_approve_max_increase', e.target.value)}
                min="0"
                max="100"
                step="0.5"
                disabled={!formData.auto_approve_enabled}
                className={cn(
                  'w-full max-w-xs px-3 py-2 border border-gray-300 rounded-lg text-sm',
                  'focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent',
                  'disabled:bg-gray-100 disabled:text-gray-500'
                )}
              />
              {formData.auto_approve_enabled && errorText('auto_approve_max_increase')}
            </div>

            {/* Max auto-approve decrease */}
            <div>
              <label htmlFor="auto_approve_max_decrease" className="block text-sm font-medium text-gray-700 mb-1">
                Max Auto-Approve Decrease (%)
              </label>
              <p className="text-sm text-gray-500 mb-2">
                Auto-approve price decreases up to this percentage
              </p>
              <input
                id="auto_approve_max_decrease"
                type="number"
                value={formData.auto_approve_max_decrease}
                onChange={(e) => handleChange('auto_approve_max_decrease', e.target.value)}
                min="0"
                max="100"
                step="0.5"
                disabled={!formData.auto_approve_enabled}
                className={cn(
                  'w-full max-w-xs px-3 py-2 border border-gray-300 rounded-lg text-sm',
                  'focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent',
                  'disabled:bg-gray-100 disabled:text-gray-500'
                )}
              />
              {formData.auto_approve_enabled && errorText('auto_approve_max_decrease')}
            </div>

            {/* The numbers of backend/services/pricing/total_change.py */}
            <p className="text-sm text-gray-500">
              In total, automatic changes move a price by at most 20% within 30 days, up or down, counted from the last
              price in that time that you set or approved, or that your store sent. A change that would go further waits
              for your approval.
            </p>
          </div>
        </Card>

        {/* Confidence Settings */}
        <Card padding="md">
          <h2 className="text-lg font-semibold text-gray-900 mb-4">
            Confidence Threshold
          </h2>

          <div>
            <label htmlFor="auto_approve_min_confidence" className="block text-sm font-medium text-gray-700 mb-1">
              Minimum Confidence Score
            </label>
            <p className="text-sm text-gray-500 mb-2">
              Only auto-approve recommendations above this confidence level (0.0 - 1.0)
            </p>
            <input
              id="auto_approve_min_confidence"
              type="number"
              value={formData.auto_approve_min_confidence}
              onChange={(e) => handleChange('auto_approve_min_confidence', e.target.value)}
              min="0"
              max="1"
              step="0.05"
              className="w-full max-w-xs px-3 py-2 border border-gray-300 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
            />
            {errorText('auto_approve_min_confidence')}
          </div>
        </Card>

        {/* Minimum margin: counted as in backend/services/pricing/recommendation_helpers.py (margin_floor) */}
        <Card padding="md">
          <h2 className="text-lg font-semibold text-gray-900 mb-4">
            Minimum Margin
          </h2>

          <div>
            <label htmlFor="min_margin_percent" className="block text-sm font-medium text-gray-700 mb-1">
              Minimum margin (%)
            </label>
            <p className="text-sm text-gray-500 mb-2">
              Recommendations and automatic changes do not lower a price below the product&apos;s cost plus this
              percentage of the cost: at 10%, a product that costs 20.00 is not lowered below 22.00. It counts for
              products with a cost: a product sync takes the one noted in your store, and you can enter it when you
              edit a product. 0 turns it off.
            </p>
            <input
              id="min_margin_percent"
              type="number"
              value={formData.min_margin_percent}
              onChange={(e) => handleChange('min_margin_percent', e.target.value)}
              min="0"
              max="100"
              step="0.5"
              className="w-full max-w-xs px-3 py-2 border border-gray-300 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
            />
            {errorText('min_margin_percent')}
          </div>
        </Card>

        {/* Cooldown Settings */}
        <Card padding="md">
          <h2 className="text-lg font-semibold text-gray-900 mb-4">
            Cooldown Period
          </h2>

          <div>
            <label htmlFor="global_cooldown_hours" className="block text-sm font-medium text-gray-700 mb-1">
              Global Cooldown (hours)
            </label>
            <p className="text-sm text-gray-500 mb-2">
              After its price changes in ActualPrice, or you reject a recommendation for it, a product gets no automatic
              price change and no new recommendation for this long. You can still generate and approve recommendations yourself.
              0 turns it off.
            </p>
            <input
              id="global_cooldown_hours"
              type="number"
              value={formData.global_cooldown_hours}
              onChange={(e) => handleChange('global_cooldown_hours', e.target.value)}
              min="0"
              max="8760"
              step="1"
              className="w-full max-w-xs px-3 py-2 border border-gray-300 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
            />
            {errorText('global_cooldown_hours')}
          </div>
        </Card>
      </fieldset>
    </div>
  );
}

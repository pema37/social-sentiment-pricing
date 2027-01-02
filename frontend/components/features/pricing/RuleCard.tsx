// Rule Card Component
// Displays a single pricing rule with status, type, and actions

'use client';

import { ComponentType } from 'react';
import {
  TrendingUp,
  Users,
  Clock,
  Zap,
  Flame,
  Power,
  Pencil,
  Trash2,
  Copy,
  LucideProps,
} from 'lucide-react';
import { Card } from '@/components/ui/Card';
import { DEFAULT_MAX_CHANGE_PERCENT, ruleActionText, ruleConditionTexts } from '@/lib/domain/pricing';
import { cn, formatCurrency } from '@/lib/utils';
import type { PricingRule, RuleType } from '@/types';

// ============================================
// TYPES
// ============================================

interface RuleCardProps {
  rule: PricingRule;
  /** The names by id, undefined until they are loaded: an id that is not among them was deleted. */
  productNames?: Record<string, string>;
  competitorNames?: Record<string, string>;
  /** Of the rule's own prices: the one all stores sell in, when there is one. */
  currency?: string | null;
  onToggle?: (id: string, isActive: boolean) => void;
  onEdit?: (id: string) => void;
  onDelete?: (id: string) => void;
  onDuplicate?: (id: string) => void;
  isLoading?: boolean;
}

interface RuleTypeInfo {
  label: string;
  color: string;
  icon: ComponentType<LucideProps>;
}

// ============================================
// CONFIG
// ============================================

const ruleTypeConfig: { [key in RuleType]: RuleTypeInfo } = {
  sentiment_threshold: {
    label: 'Sentiment',
    color: 'bg-purple-100 text-purple-800',
    icon: TrendingUp,
  },
  competitor_relative: {
    label: 'Competitor',
    color: 'bg-blue-100 text-blue-800',
    icon: Users,
  },
  time_based: {
    label: 'Time-Based',
    color: 'bg-orange-100 text-orange-800',
    icon: Clock,
  },
  volume_surge: {
    label: 'Volume Surge',
    color: 'bg-green-100 text-green-800',
    icon: Zap,
  },
  viral_detection: {
    label: 'Viral Detection',
    color: 'bg-red-100 text-red-800',
    icon: Flame,
  },
};

// ============================================
// COMPONENT
// ============================================

export function RuleCard({
  rule,
  productNames,
  competitorNames,
  currency,
  onToggle,
  onEdit,
  onDelete,
  onDuplicate,
  isLoading = false,
}: RuleCardProps) {
  const {
    id,
    name,
    description,
    rule_type,
    is_active,
    priority,
    cooldown_hours,
    product_id,
    applies_to_all_products,
    applies_to_products,
    applies_to_categories,
    competitor_id,
    min_price,
    max_price,
    max_change_percent,
  } = rule;

  const typeInfo = ruleTypeConfig[rule_type];
  const TypeIcon = typeInfo.icon;

  // Build scope text — now shows actual names
  const shortId = (value: string) => value.slice(0, 8) + '…';
  const isDeleted = (names: Record<string, string> | undefined, value: string) => names !== undefined && !(value in names);
  const getScopeText = () => {
    if (applies_to_all_products) {
      return 'All products';
    }
    // A rule can have several (until 2026-12-24 an edit left the old one), and acts on the products of each.
    const productIds = [...new Set([...(applies_to_products ?? []), ...(product_id ? [product_id] : [])])];
    const kept = productIds.filter((pid) => !isDeleted(productNames, pid));
    const deleted = productIds.length - kept.length;
    const products = [
      kept.slice(0, 3).map((pid) => productNames?.[pid] || shortId(pid)).join(', ') +
        (kept.length > 3 ? ` +${kept.length - 3} more` : ''),
      deleted > 0 ? `${deleted} deleted ${deleted === 1 ? 'product' : 'products'}` : '',
    ].filter(Boolean).join(', ');
    const categories = applies_to_categories?.join(', ');
    if (products && categories) return `${products}; categories: ${categories}`;
    return products || categories || 'No products';
  };

  // Build condition details based on rule type
  const getConditionDetails = (): string[] => {
    const details = ruleConditionTexts(rule);
    if (rule_type === 'competitor_relative') {
      const deleted = competitor_id !== null && isDeleted(competitorNames, competitor_id);
      const competitor = competitor_id ? competitorNames?.[competitor_id] || shortId(competitor_id) : 'Any';
      details.unshift(deleted ? 'Its competitor was deleted: never acts' : `Competitor: ${competitor}`);
    }

    // Guardrails — show if set
    if (min_price) details.push(`Floor: ${formatCurrency(min_price, currency)}`);
    if (max_price) details.push(`Ceiling: ${formatCurrency(max_price, currency)}`);
    if (max_change_percent && Number(max_change_percent) !== Number(DEFAULT_MAX_CHANGE_PERCENT)) {
      details.push(`Max change: ${Number(max_change_percent)}%`);
    }

    return details;
  };

  const conditionDetails = getConditionDetails();

  return (
    <Card
      padding="sm"
      className={cn(
        'hover:shadow-md transition-shadow',
        !is_active && 'opacity-60'
      )}
    >
      {/* Header: Name + Type Badge + Menu */}
      <div className="flex items-start justify-between mb-3">
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 mb-1">
            <h3 className="font-medium text-gray-900 truncate">{name}</h3>
            {!is_active && (
              <span className="text-xs text-gray-500 bg-gray-100 px-2 py-0.5 rounded">
                Inactive
              </span>
            )}
          </div>
          {description && (
            <p className="text-sm text-gray-500 line-clamp-1">{description}</p>
          )}
        </div>

        {/* Type Badge */}
        <span
          className={cn(
            'inline-flex items-center gap-1 px-2 py-1 rounded-full text-xs font-medium ml-2',
            typeInfo.color
          )}
        >
          <TypeIcon className="h-3 w-3" />
          {typeInfo.label}
        </span>
      </div>

      {/* Rule Details */}
      <div className="grid grid-cols-2 gap-3 mb-3 text-sm">
        <div>
          <p className="text-gray-500 text-xs uppercase tracking-wide mb-1">Action</p>
          <p className="text-gray-900 font-medium">
            {ruleActionText(rule)}
          </p>
        </div>
        <div>
          <p className="text-gray-500 text-xs uppercase tracking-wide mb-1">Priority</p>
          <p className="text-gray-900 font-medium">{priority}</p>
        </div>
        <div>
          <p className="text-gray-500 text-xs uppercase tracking-wide mb-1">Scope</p>
          <p className="text-gray-900 font-medium">{getScopeText()}</p>
        </div>
        <div>
          <p className="text-gray-500 text-xs uppercase tracking-wide mb-1">Cooldown</p>
          <p className="text-gray-900 font-medium">{cooldown_hours}h</p>
        </div>
      </div>

      {/* Condition Details — NEW */}
      {conditionDetails.length > 0 && (
        <div className="flex flex-wrap gap-1.5 mb-4">
          {conditionDetails.map((detail, i) => (
            <span
              key={i}
              className="inline-flex items-center px-2 py-0.5 rounded-md text-xs font-medium bg-gray-100 text-gray-700"
            >
              {detail}
            </span>
          ))}
        </div>
      )}

      {/* Footer: Actions */}
      <div className="flex items-center justify-between pt-3 border-t border-gray-100">
        {/* Toggle */}
        {onToggle && (
          <button
            onClick={() => onToggle(id, !is_active)}
            disabled={isLoading}
            className={cn(
              'inline-flex items-center gap-1.5 px-3 py-1.5 text-sm font-medium rounded-lg transition-colors',
              is_active
                ? 'text-green-700 bg-green-50 hover:bg-green-100'
                : 'text-gray-600 bg-gray-50 hover:bg-gray-100',
              isLoading && 'opacity-50 cursor-not-allowed'
            )}
          >
            <Power className="h-4 w-4" />
            {is_active ? 'Active' : 'Inactive'}
          </button>
        )}

        {/* Action Buttons */}
        <div className="flex items-center gap-1">
          {onDuplicate && (
            <button
              onClick={() => onDuplicate(id)}
              disabled={isLoading}
              className="p-2 text-gray-500 hover:text-gray-700 hover:bg-gray-100 rounded-lg transition-colors disabled:opacity-50"
              title="Duplicate rule"
            >
              <Copy className="h-4 w-4" />
            </button>
          )}
          {onEdit && (
            <button
              onClick={() => onEdit(id)}
              disabled={isLoading}
              className="p-2 text-gray-500 hover:text-blue-600 hover:bg-blue-50 rounded-lg transition-colors disabled:opacity-50"
              title="Edit rule"
            >
              <Pencil className="h-4 w-4" />
            </button>
          )}
          {onDelete && (
            <button
              onClick={() => onDelete(id)}
              disabled={isLoading}
              className="p-2 text-gray-500 hover:text-red-600 hover:bg-red-50 rounded-lg transition-colors disabled:opacity-50"
              title="Delete rule"
            >
              <Trash2 className="h-4 w-4" />
            </button>
          )}
        </div>
      </div>
    </Card>
  );
}



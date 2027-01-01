// frontend/lib/domain/pricing.ts
// Domain layer: Transforms between form data and API shapes
// Single place to fix when API changes - components don't know API details

import { z } from 'zod';
import type {
  PricingRule,
  CreatePricingRuleRequest,
  UpdatePricingRuleRequest,
  RuleType,
  RuleAction,
  PriceRecommendation,
  PricingSettings,
  RecommendationStatus,
  UpdatePricingSettingsRequest,
} from '@/types';
import { confidenceLevel, confidenceValue, type ConfidenceLevel } from './confidence';
import { takesMoreThan, tooLong } from './field-limits';

// Import centralized error handling for API responses
export { parseApiError, getErrorMessage, isAuthError } from '@/lib/api/errors';

// ============================================
// ZOD SCHEMAS
// ============================================

/** Valid rule types */
const ruleTypes = [
  'sentiment_threshold',
  'competitor_relative',
  'time_based',
  'volume_surge',
  'viral_detection',
] as const;

/** Valid rule actions */
const ruleActions = [
  'increase_percent',
  'decrease_percent',
  'set_absolute',
  'match_competitor',
  'undercut_competitor',
] as const;

/** Actions that don't require a value input */
const ACTIONS_WITHOUT_VALUE: RuleAction[] = ['match_competitor'];

/** Actions whose price is the competitor's, whatever ours is. */
const ACTIONS_ON_THE_COMPETITOR_PRICE: RuleAction[] = ['match_competitor', 'undercut_competitor'];

/** The backend's default for a rule without one. */
export const DEFAULT_MAX_CHANGE_PERCENT = '15';

/** The largest price the backend stores: numeric(10, 2). */
const MAX_PRICE = 99_999_999.99;
/** A year, the longest cooldown. */
const MAX_HOURS = 8760;
/** The largest whole number the backend stores. */
const MAX_WHOLE_NUMBER = 2_147_483_647;
/** What a rule can name, and the length of all its categories together. */
const MAX_RULE_PRODUCTS = 3_000;
const MAX_RULE_CATEGORIES = 1_000;
const MAX_ALL_CATEGORIES = 50_000;

interface NumberField {
  min: number;
  max: number;
  /** min itself is refused. */
  aboveMin?: boolean;
  /** max itself is refused. */
  belowMax?: boolean;
  whole?: boolean;
  /** What to tell the merchant. */
  message: string;
}

const PERCENT: NumberField = {
  min: 0, max: 100, aboveMin: true, message: 'Enter a percentage above 0, at most 100',
};
/** A price lowered by 100% would be 0. */
const PERCENT_OFF: NumberField = { ...PERCENT, belowMax: true, message: 'Enter a percentage above 0 and below 100' };
const PRICE: NumberField = {
  min: 0, max: MAX_PRICE, aboveMin: true, message: 'Enter a price above 0, at most 99,999,999.99, like 1299.50',
};
/** Empty means no limit; the API takes none of 0. */
const PRICE_LIMIT: NumberField = { ...PRICE, message: `${PRICE.message}, or leave it empty` };
const COOLDOWN: NumberField = {
  min: 0, max: MAX_HOURS, whole: true, message: `Enter whole hours from 0 to ${MAX_HOURS}`,
};

/** What the backend goes by in a volume rule without a threshold: twice the usual mentions. */
const DEFAULT_VOLUME_PERCENT = 200;

/** What action_value is for each action. Match Competitor takes none. */
const ACTION_VALUES: Partial<Record<RuleAction, NumberField>> = {
  increase_percent: PERCENT,
  decrease_percent: PERCENT_OFF,
  set_absolute: PRICE,
  undercut_competitor: PERCENT_OFF,
};

/** Whether the text is a number the field takes. "29abc" and "$29.99" are none: parseFloat reads the first as 29. */
function isInField(text: string, { min, max, aboveMin, belowMax, whole }: NumberField): boolean {
  const cleaned = normalizeDecimal(text);
  if (cleaned === undefined || !(whole ? /^-?\d+$/ : /^-?\d+(\.\d*)?$/).test(cleaned)) return false;
  const value = Number(cleaned);
  return (aboveMin ? value > min : value >= min) && (belowMax ? value < max : value <= max);
}

/**
 * Form data schema - validates the raw form input, as the backend does
 * (schemas/pricing.py and services/pricing/rule_checks.py)
 */
export const ruleFormSchema = z.object({
  name: z.string().trim().min(1, 'Name is required').max(100, 'Use at most 100 characters'),
  description: z.string().max(500, 'Use at most 500 characters'),
  rule_type: z.enum(ruleTypes),
  is_active: z.boolean(),
  priority: z.number('Enter a whole number from 0 to 100')
    .int('Enter a whole number from 0 to 100')
    .min(0, 'Enter a whole number from 0 to 100')
    .max(100, 'Enter a whole number from 0 to 100'),
  scope_type: z.enum(['single', 'multiple', 'categories', 'all']),
  product_id: z.string(),
  applies_to_products: z.array(z.string()),
  applies_to_categories: z.array(z.string()),
  sentiment_threshold: z.string(),
  sentiment_direction: z.string(),
  competitor_id: z.string(),
  price_position: z.string(),
  time_days: z.string(),
  volume_threshold: z.string(),
  viral_threshold_engagement: z.string(),
  action: z.enum(ruleActions),
  action_value: z.string(),
  max_change_percent: z.string(),
  min_price: z.string(),
  max_price: z.string(),
  cooldown_hours: z.string(),
  /** The rule the form was filled from, for what the form does not show of it. */
  stored: z.custom<Partial<PricingRule>>().optional(),
  /** The merchant changed the scope, perhaps back to what it was (changeField, keepsStoredScopes). */
  scope_touched: z.boolean().optional(),
}).superRefine((data, ctx) => {
  const refuse = (field: keyof typeof data, message: string) =>
    ctx.addIssue({ code: z.ZodIssueCode.custom, message, path: [field] });

  if (data.scope_type === 'single' && !data.product_id) refuse('product_id', 'Select a product');
  if (data.scope_type === 'multiple' && data.applies_to_products.length === 0) {
    refuse('applies_to_products', 'Select at least one product');
  }
  if (data.scope_type === 'categories' && data.applies_to_categories.length === 0) {
    refuse('applies_to_categories', 'Select at least one category');
  }
  // A rule stored with more, before there were these limits, keeps it: an edit sends the scope only when it was
  // changed. A copy always sends it, and gets these words from the API.
  if (!keepsStoredScopes(data)) {
    if (data.scope_type === 'multiple' && data.applies_to_products.length > MAX_RULE_PRODUCTS) {
      refuse('applies_to_products', 'A rule can have at most 3,000 products. Choose fewer, or apply it by category or to all products.');
    }
    if (data.scope_type === 'categories' && data.applies_to_categories.length > MAX_RULE_CATEGORIES) {
      refuse('applies_to_categories', 'A rule can have at most 1,000 categories. Choose fewer, or apply it to all products.');
    }
    if (data.scope_type === 'categories' && takesMoreThan(MAX_ALL_CATEGORIES, data.applies_to_categories)) {
      refuse('applies_to_categories', tooLong('All categories together', MAX_ALL_CATEGORIES));
    }
  }

  switch (data.rule_type) {
    case 'sentiment_threshold':
      if (!isInField(data.sentiment_threshold, { min: -1, max: 1, message: '' })) {
        refuse('sentiment_threshold', 'Enter a number from -1 to 1');
      }
      break;
    case 'time_based':
      if (parseWeekdays(data.time_days).length === 0) refuse('time_days', 'Select at least one day');
      break;
    case 'volume_surge':
      // 100% is an ordinary day: a rule at or below it would always act.
      if (!isInField(data.volume_threshold, { min: 100, max: 100_000, aboveMin: true, whole: true, message: '' })) {
        refuse('volume_threshold', 'Enter a whole percentage above 100, at most 100000');
      }
      break;
    case 'viral_detection': {
      // A rule stored without a number goes by what is viral for every product, and can stay so.
      const { rule_type, viral_threshold_reach, viral_threshold_engagement } = data.stored ?? {};
      const canBeEmpty = rule_type === 'viral_detection' && !viral_threshold_reach && !viral_threshold_engagement;
      const engagement = data.viral_threshold_engagement.trim();
      if (
        (engagement || !canBeEmpty) &&
        !isInField(engagement, { min: 1, max: MAX_WHOLE_NUMBER, whole: true, message: '' })
      ) {
        refuse('viral_threshold_engagement', 'Enter a whole number above 0');
      }
      break;
    }
  }

  const actionValue = ACTION_VALUES[data.action];
  if (actionValue && !isInField(data.action_value, actionValue)) refuse('action_value', actionValue.message);

  // Optional: empty means no limit, or the default.
  const optional = [
    ['max_change_percent', PERCENT],
    ['min_price', PRICE_LIMIT],
    ['max_price', PRICE_LIMIT],
    ['cooldown_hours', COOLDOWN],
  ] as const;
  for (const [field, takes] of optional) {
    if (data[field].trim() && !isInField(data[field], takes)) refuse(field, takes.message);
  }
  const [lowest, highest] = [normalizeDecimal(data.min_price), normalizeDecimal(data.max_price)];
  if (lowest !== undefined && highest !== undefined && Number(lowest) > Number(highest)) {
    refuse('max_price', 'The maximum price is below the minimum price');
  }
});

// ============================================
// TYPES
// ============================================

export type ScopeType = 'single' | 'multiple' | 'categories' | 'all';

export type RuleFormData = z.input<typeof ruleFormSchema>;

export type RuleFormErrors = Partial<Record<keyof RuleFormData, string>>;

// ============================================
// DECIMAL HANDLING UTILITIES
// ============================================

export function normalizeDecimal(value: string | number | undefined | null): string | undefined {
  if (value === undefined || value === null || value === '') return undefined;
  if (typeof value === 'number') {
    if (isNaN(value)) return undefined;
    return value.toString();
  }
  let cleaned = value.toString().replace(/%/g, '').trim();
  if (cleaned.startsWith('.')) cleaned = '0' + cleaned;
  if (cleaned.startsWith('-.')) cleaned = '-0' + cleaned.substring(1);
  if (cleaned === '' || cleaned === '-') return undefined;
  const num = parseFloat(cleaned);
  return isNaN(num) ? undefined : cleaned;
}

export function isValidDecimal(value: string | number | undefined | null): boolean {
  return normalizeDecimal(value) !== undefined;
}

export function parseInteger(value: string | number | undefined | null): number | undefined {
  if (value === undefined || value === null || value === '') return undefined;
  if (typeof value === 'number') return isNaN(value) ? undefined : Math.floor(value);
  const num = parseInt(value.toString().trim(), 10);
  return isNaN(num) ? undefined : num;
}

export function decimalToFormString(value: string | number | null | undefined): string {
  if (value === null || value === undefined) return '';
  return value.toString();
}

// ============================================
// WEEKDAYS OF A TIME-BASED RULE
// ============================================

/** As the backend stores them, in this order. */
export const WEEKDAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'] as const;

/**
 * The days named in "monday,friday", each once and in the week's order. By their first three letters,
 * as the backend compares them: the form took any text until 2026-12-24, like "Tues, Thurs".
 */
export function parseWeekdays(days: string | null | undefined): string[] {
  const named = (days ?? '').split(',').map((day) => day.trim().toLowerCase().slice(0, 3));
  return WEEKDAYS.filter((day) => named.includes(day.slice(0, 3)));
}

/** `days` with `day` added, or without it when it was in. */
export function toggleWeekday(days: string, day: string): string {
  const chosen = parseWeekdays(days);
  return WEEKDAYS.filter((name) => chosen.includes(name) !== (name === day)).join(',');
}

const capitalize = (word: string) => word.charAt(0).toUpperCase() + word.slice(1);

/** "Monday, Friday". Stored without days the rule acts every day, with a text that names none ("weekends") never. */
function weekdaysText(days: string | null): string {
  if (!days) return 'Every day';
  return parseWeekdays(days).map(capitalize).join(', ') || `No day in "${days}": never acts`;
}

// ============================================
// TRANSFORMATIONS: API → Form
// ============================================

/** How far below the competitor an undercut rule goes, in percent: as the backend works it out. */
function undercutPercent(rule: Partial<PricingRule>): string {
  return [rule.competitor_margin_percent, rule.action_value].find((percent) => Number(percent)) ?? '5';
}

export const DEFAULT_FORM_DATA: RuleFormData = {
  name: '',
  description: '',
  rule_type: 'sentiment_threshold',
  is_active: true,
  priority: 10,
  scope_type: 'single',
  product_id: '',
  applies_to_products: [],
  applies_to_categories: [],
  sentiment_threshold: '',
  sentiment_direction: 'above',
  competitor_id: '',
  price_position: '',
  time_days: '',
  volume_threshold: '',
  viral_threshold_engagement: '',
  action: 'increase_percent',
  action_value: '',
  max_change_percent: '',
  min_price: '',
  max_price: '',
  cooldown_hours: '24',
};

export function ruleToFormData(rule: Partial<PricingRule>): RuleFormData {
  const scopeType: ScopeType = rule.applies_to_all_products
    ? 'all'
    : rule.applies_to_categories?.length
      ? 'categories'
      : rule.applies_to_products?.length
        ? 'multiple'
        : 'single';

  return {
    name: rule.name ?? '',
    description: rule.description ?? '',
    rule_type: rule.rule_type ?? 'sentiment_threshold',
    is_active: rule.is_active ?? true,
    priority: rule.priority ?? 10,
    scope_type: scopeType,
    product_id: rule.product_id ?? '',
    applies_to_products: rule.applies_to_products ?? [],
    applies_to_categories: rule.applies_to_categories ?? [],
    sentiment_threshold: decimalToFormString(rule.sentiment_threshold),
    sentiment_direction: rule.sentiment_direction ?? 'above',
    competitor_id: rule.competitor_id ?? '',
    price_position: rule.price_position ?? '',
    // Stored without days, a time-based rule acts every day.
    time_days: rule.rule_type === 'time_based' ? parseWeekdays(rule.time_days || WEEKDAYS.join(',')).join(',') : '',
    volume_threshold: decimalToFormString(
      rule.volume_threshold || (rule.rule_type === 'volume_surge' ? DEFAULT_VOLUME_PERCENT : null)
    ),
    // 0 is none, too.
    viral_threshold_engagement: decimalToFormString(rule.viral_threshold_engagement || null),
    action: rule.action ?? 'increase_percent',
    action_value: rule.action === 'undercut_competitor' ? undercutPercent(rule) : decimalToFormString(rule.action_value),
    max_change_percent: decimalToFormString(rule.max_change_percent),
    min_price: decimalToFormString(rule.min_price),
    max_price: decimalToFormString(rule.max_price),
    cooldown_hours: rule.cooldown_hours?.toString() ?? '24',
    stored: rule,
  };
}

// ============================================
// TRANSFORMATIONS: Form → API
// ============================================

const SCOPE_FIELDS: (keyof RuleFormData)[] = ['scope_type', 'product_id', 'applies_to_products', 'applies_to_categories'];

/** The form after the merchant changed a field. A click on the kind of scope chosen already changes nothing. */
export function changeField(
  form: RuleFormData,
  field: keyof RuleFormData,
  value: RuleFormData[keyof RuleFormData]
): RuleFormData {
  const touchesScope = SCOPE_FIELDS.includes(field) && value !== form[field];
  return { ...form, [field]: value, scope_touched: form.scope_touched || touchesScope };
}

/**
 * The form shows one scope. A stored rule can have more (until 2026-12-24 an edit left the old one), and
 * acts on the products of each: it keeps them until the merchant changes the scope, even if that is then
 * put back, as the form says (RuleFormScope). Beside all products they mean nothing.
 */
export const keepsStoredScopes = (form: RuleFormData) =>
  form.stored !== undefined && form.scope_type !== 'all' && !form.scope_touched;

const isHour = (time: string | null | undefined) => /^([01]\d|2[0-3]):[0-5]\d$/.test(time ?? '');

/**
 * The conditions of the stored rule for which the form has no field, as long as the rule keeps its
 * type. An edit would keep them without this; a copy would lose them. What the API refuses today
 * (stored before it was checked) stays out: sent, it would block every edit of the rule.
 */
function conditionsWithoutField({ stored, rule_type }: RuleFormData): Partial<CreatePricingRuleRequest> {
  if (!stored) return {};
  if (stored.rule_type !== rule_type) {
    return { time_start: null, time_end: null, viral_sentiment_min: null };
  }
  const { time_start, time_end, volume_window_hours, viral_sentiment_min } = stored;
  const fits = (value: string | number | null | undefined, field: Omit<NumberField, 'message'>) =>
    isInField(decimalToFormString(value), { ...field, message: '' });
  switch (rule_type) {
    case 'time_based': // the backend looks at the hours only when it has both
      return isHour(time_start) && isHour(time_end) ? { time_start, time_end } : {};
    case 'volume_surge':
      return fits(volume_window_hours, { min: 1, max: 720, whole: true }) ? { volume_window_hours } : {};
    case 'viral_detection':
      return fits(viral_sentiment_min, { min: -1, max: 1 }) ? { viral_sentiment_min } : {};
    default:
      return {};
  }
}

/**
 * The whole rule, as a new one is sent. An edit sends what differs from the loaded one
 * (formDataToChanges); the API keeps what it leaves out, so what the merchant cleared, and what
 * belongs to another scope or rule type, is null here.
 *
 * FIXED (2026-12-24): an edit left all of that out: a cleared limit stayed, and a rule moved
 * from chosen products to a category kept acting on both.
 */
export function formDataToRequest(form: RuleFormData): CreatePricingRuleRequest {
  const forType = <T>(type: RuleType, value: T): T | null => (form.rule_type === type ? value : null);
  const threshold = normalizeDecimal(form.sentiment_threshold);
  const asksForPosition = !ACTIONS_ON_THE_COMPETITOR_PRICE.includes(form.action);
  const keepsScopes = keepsStoredScopes(form);
  const forScope = <T>(scope: ScopeType, value: T): T | null => (keepsScopes || form.scope_type === scope ? value : null);
  const orNone = (list: string[]) => (list.length > 0 ? list : null);

  return {
    name: form.name.trim(),
    description: form.description.trim() || null,
    rule_type: form.rule_type,
    is_active: form.is_active,
    priority: form.priority,

    product_id: forScope('single', form.product_id || null),
    applies_to_all_products: form.scope_type === 'all',
    applies_to_products: forScope('multiple', orNone(form.applies_to_products)),
    applies_to_categories: forScope('categories', orNone(form.applies_to_categories)),

    sentiment_threshold: forType('sentiment_threshold', threshold ? parseFloat(threshold) : null),
    sentiment_direction: forType('sentiment_threshold', form.sentiment_direction || null),
    competitor_id: forType('competitor_relative', form.competitor_id || null),
    price_position: forType('competitor_relative', asksForPosition ? form.price_position || null : null),
    time_days: forType('time_based', parseWeekdays(form.time_days).join(',') || null),
    volume_threshold: forType('volume_surge', parseInteger(form.volume_threshold) ?? null),
    // A rule with a reach never acts: Reddit does not tell one. The form asked for it until 2026-12-31 (BUG-735).
    viral_threshold_reach: null,
    viral_threshold_engagement: forType('viral_detection', parseInteger(form.viral_threshold_engagement) ?? null),
    ...conditionsWithoutField(form),

    action: form.action,
    action_value: ACTIONS_WITHOUT_VALUE.includes(form.action) ? '0' : (normalizeDecimal(form.action_value) ?? '0'),
    // It would win over action_value, which holds what the merchant typed (undercutPercent).
    competitor_margin_percent: null,

    max_change_percent: normalizeDecimal(form.max_change_percent) ?? DEFAULT_MAX_CHANGE_PERCENT,
    min_price: normalizeDecimal(form.min_price) ?? null,
    max_price: normalizeDecimal(form.max_price) ?? null,
    cooldown_hours: parseInteger(form.cooldown_hours) ?? 24,
  };
}

/** Fields that say one thing together: when one of them changed, all are sent. */
const FIELDS_TOGETHER: string[][] = [
  ['product_id', 'applies_to_all_products', 'applies_to_products', 'applies_to_categories'],
  ['action', 'action_value', 'competitor_margin_percent'],
  [
    'rule_type', 'sentiment_threshold', 'sentiment_direction', 'competitor_id', 'price_position',
    'time_days', 'time_start', 'time_end', 'volume_threshold', 'volume_window_hours',
    'viral_threshold_reach', 'viral_threshold_engagement', 'viral_sentiment_min',
  ],
];

/**
 * What an edit changes: where the form differs from the one the loaded rule filled. Not from the rule
 * itself, which can say the same in another way (stored without days it acts every day). The API keeps
 * the rest. FIXED (2026-12-24): a save sent the whole rule, so a new description switched a rule on
 * again that had been switched off in another tab since.
 *
 * sentBefore: the fields that earlier saves of the form sent. A save that failed can be stored (its
 * answer was lost), so they are sent again, also where the merchant put back what was loaded.
 */
export function formDataToChanges(form: RuleFormData, sentBefore: string[] = []): UpdatePricingRuleRequest {
  const request = formDataToRequest(form);
  const { stored } = form;
  const loaded: Record<string, unknown> = stored ? { ...formDataToRequest(ruleToFormData(stored)) } : {};
  // Some actions take no position. With another one the stored position counts again.
  if (stored?.rule_type === 'competitor_relative' && stored.action !== form.action) {
    loaded.price_position = stored.price_position ?? null;
  }
  // An undercut stored without a percentage: the API refuses it once an edit changes a limit, so the 5% shown is sent.
  if (stored?.action === 'undercut_competitor' && !Number(stored.competitor_margin_percent) && !Number(stored.action_value)) {
    delete loaded.action_value;
  }
  // The form says that the rule waits for a reach and will go by the votes and comments: also when it has some already.
  if (stored?.rule_type === 'viral_detection' && stored.viral_threshold_reach) delete loaded.viral_threshold_reach;
  const changed = Object.entries(request)
    .filter(([field, value]) => sentBefore.includes(field) || JSON.stringify(value) !== JSON.stringify(loaded[field]))
    .flatMap(([field]) => FIELDS_TOGETHER.find((fields) => fields.includes(field)) ?? [field]);
  return Object.fromEntries(
    Object.entries(request).filter(([field]) => changed.includes(field))
  ) as UpdatePricingRuleRequest;
}

// ============================================
// VALIDATION
// ============================================

export function validateRuleForm(form: RuleFormData): RuleFormErrors {
  const result = ruleFormSchema.safeParse(form);
  if (result.success) return {};

  const errors: RuleFormErrors = {};
  for (const issue of result.error.issues) {
    const path = issue.path[0] as keyof RuleFormData;
    if (path && !errors[path]) {
      errors[path] = issue.message;
    }
  }
  return errors;
}

export function isFormValid(form: RuleFormData): boolean {
  return ruleFormSchema.safeParse(form).success;
}

export function validateAndTransform(form: RuleFormData):
  | { success: true; data: CreatePricingRuleRequest }
  | { success: false; errors: RuleFormErrors } {
  const validation = ruleFormSchema.safeParse(form);
  if (!validation.success) {
    const errors: RuleFormErrors = {};
    for (const issue of validation.error.issues) {
      const path = issue.path[0] as keyof RuleFormData;
      if (path && !errors[path]) {
        errors[path] = issue.message;
      }
    }
    return { success: false, errors };
  }
  return { success: true, data: formDataToRequest(form) };
}

// ============================================
// LABEL MAPS — single source for all UI labels
// ============================================

export const RULE_TYPE_LABELS: Record<RuleType, string> = {
  sentiment_threshold: 'Sentiment Threshold',
  competitor_relative: 'Competitor Relative',
  time_based: 'Time-Based',
  volume_surge: 'Volume Surge',
  viral_detection: 'Viral Detection',
};

export const RULE_ACTION_LABELS: Record<RuleAction, string> = {
  increase_percent: 'Increase %',
  decrease_percent: 'Decrease %',
  set_absolute: 'Set Price',
  match_competitor: 'Match Competitor',
  undercut_competitor: 'Undercut Competitor',
};

export const RECOMMENDATION_STATUS_LABELS: Record<RecommendationStatus, string> = {
  pending: 'Pending Review',
  auto_approved: 'Auto-Approved',
  approved: 'Approved',
  rejected: 'Rejected',
  applied: 'Applied',
  expired: 'Expired',
};

// ============================================
// DISPLAY TYPES — what list/card components consume
// ============================================

export interface RuleDisplay {
  id: string;
  name: string;
  description: string;
  ruleType: RuleType;
  ruleTypeLabel: string;
  isActive: boolean;
  priority: number;
  action: RuleAction;
  actionLabel: string;
  actionValue: string;
  summary: string;
  constraintsSummary: string;
  scopeSummary: string;
  cooldownHours: number;
  createdAt: Date;
  updatedAt: Date;
  _raw: PricingRule;
}

export interface RecommendationDisplay {
  id: string;
  productId: string;
  ruleId: string | null;
  currentPrice: number;
  recommendedPrice: number;
  changePercent: number;
  changeDirection: 'up' | 'down' | 'flat';
  isAggressive: boolean;
  confidenceScore: number;
  confidenceLabel: ConfidenceLevel;
  reasoning: string;
  factors: Record<string, unknown>;
  status: RecommendationStatus;
  statusLabel: string;
  requiresApproval: boolean;
  expiresAt: Date;
  createdAt: Date;
  _raw: PriceRecommendation;
}

// ============================================
// DISPLAY TRANSFORMS: API → Card/List props
// ============================================

export function toRuleDisplay(rule: PricingRule): RuleDisplay {
  return {
    id: rule.id,
    name: rule.name,
    description: rule.description ?? '',
    ruleType: rule.rule_type,
    ruleTypeLabel: RULE_TYPE_LABELS[rule.rule_type] ?? rule.rule_type,
    isActive: rule.is_active,
    priority: rule.priority,
    action: rule.action,
    actionLabel: RULE_ACTION_LABELS[rule.action] ?? rule.action,
    actionValue: rule.action_value,
    summary: buildRuleSummary(rule),
    constraintsSummary: buildConstraintsSummary(rule),
    scopeSummary: buildScopeSummary(rule),
    cooldownHours: rule.cooldown_hours,
    createdAt: new Date(rule.created_at),
    updatedAt: new Date(rule.updated_at),
    _raw: rule,
  };
}

export function toRecommendationDisplay(rec: PriceRecommendation): RecommendationDisplay {
  const current = parseFloat(rec.current_price);
  const recommended = parseFloat(rec.recommended_price);
  const pct = Number(rec.change_percent);

  return {
    id: rec.id,
    productId: rec.product_id,
    ruleId: rec.triggered_rule_id,
    currentPrice: current,
    recommendedPrice: recommended,
    changePercent: pct,
    changeDirection: pct > 0.1 ? 'up' : pct < -0.1 ? 'down' : 'flat',
    isAggressive: Math.abs(pct) > 10,
    confidenceScore: confidenceValue(rec.confidence_score),
    confidenceLabel: confidenceLevel(rec.confidence_score),
    reasoning: rec.reasoning,
    factors: rec.factors,
    status: rec.status,
    statusLabel: RECOMMENDATION_STATUS_LABELS[rec.status] ?? rec.status,
    requiresApproval: rec.requires_approval,
    expiresAt: new Date(rec.valid_until),
    createdAt: new Date(rec.created_at),
    _raw: rec,
  };
}

// ============================================
// PRICING SETTINGS PAGE: Form → API
// ============================================

/** What the settings page edits: the numbers as they are typed. */
export interface PricingSettingsForm {
  auto_approve_enabled: boolean;
  auto_approve_max_increase: string;
  auto_approve_max_decrease: string;
  auto_approve_min_confidence: string;
  min_margin_percent: string;
  global_cooldown_hours: string;
}

export type PricingSettingsErrors = Partial<Record<keyof PricingSettingsForm, string>>;

const SETTINGS_NUMBERS: Record<Exclude<keyof PricingSettingsForm, 'auto_approve_enabled'>, NumberField> = {
  auto_approve_max_increase: { min: 0, max: 100, message: 'Enter a percentage from 0 to 100' },
  auto_approve_max_decrease: { min: 0, max: 100, message: 'Enter a percentage from 0 to 100' },
  auto_approve_min_confidence: { min: 0, max: 1, message: 'Enter a number from 0 to 1' },
  min_margin_percent: { min: 0, max: 100, message: 'Enter a percentage from 0 to 100' },
  global_cooldown_hours: COOLDOWN,
};

/** Used, and their inputs enabled, only while automatic approval is on. */
const AUTO_APPROVE_LIMITS: readonly (keyof PricingSettingsForm)[] = ['auto_approve_max_increase', 'auto_approve_max_decrease'];

/**
 * What the merchant changed, or what is wrong with it by field. A value the page only shows is
 * neither checked nor sent. Switched off, automatic approval does not wait for its limits: a wrong
 * one is left out.
 */
export function readPricingSettings(form: PricingSettingsForm, saved: PricingSettingsForm):
  | { success: true; data: UpdatePricingSettingsRequest }
  | { success: false; errors: PricingSettingsErrors } {
  const data: UpdatePricingSettingsRequest = {};
  const errors: PricingSettingsErrors = {};
  if (form.auto_approve_enabled !== saved.auto_approve_enabled) data.auto_approve_enabled = form.auto_approve_enabled;
  for (const field of Object.keys(SETTINGS_NUMBERS) as (keyof typeof SETTINGS_NUMBERS)[]) {
    if (form[field] === saved[field]) continue;
    if (isInField(form[field], SETTINGS_NUMBERS[field])) data[field] = Number(normalizeDecimal(form[field]));
    else if (form.auto_approve_enabled || !AUTO_APPROVE_LIMITS.includes(field)) errors[field] = SETTINGS_NUMBERS[field].message;
  }
  return Object.keys(errors).length > 0 ? { success: false, errors } : { success: true, data };
}

// ============================================
// SETTINGS TRANSFORMS
// Matches actual PricingSettings type from types/pricing.ts
// ============================================

export interface SettingsFormValues {
  autoApproveEnabled: boolean;
  autoApproveMaxIncrease: number;
  autoApproveMaxDecrease: number;
  autoApproveMinConfidence: number;
  minMarginPercent: number;
  maxAutoChangesPerDay: number;
  globalCooldownHours: number;
  blackoutHoursStart: number | null;
  blackoutHoursEnd: number | null;
  requireApprovalAbovePrice: number | null;
  recommendationValidHours: number;
  notifyOnAutoApply: boolean;
  notifyOnPending: boolean;
  notificationEmail: string;
  notificationSlackWebhook: string;
}

export function settingsToForm(s: PricingSettings): SettingsFormValues {
  return {
    autoApproveEnabled: s.auto_approve_enabled,
    autoApproveMaxIncrease: s.auto_approve_max_increase,
    autoApproveMaxDecrease: s.auto_approve_max_decrease,
    autoApproveMinConfidence: s.auto_approve_min_confidence,
    minMarginPercent: s.min_margin_percent,
    maxAutoChangesPerDay: s.max_auto_changes_per_day,
    globalCooldownHours: s.global_cooldown_hours,
    blackoutHoursStart: s.blackout_hours_start,
    blackoutHoursEnd: s.blackout_hours_end,
    requireApprovalAbovePrice: s.require_approval_above_price,
    recommendationValidHours: s.recommendation_valid_hours,
    notifyOnAutoApply: s.notify_on_auto_apply,
    notifyOnPending: s.notify_on_pending,
    notificationEmail: s.notification_email ?? '',
    notificationSlackWebhook: s.notification_slack_webhook ?? '',
  };
}

export function formToSettingsPayload(form: SettingsFormValues) {
  return {
    auto_approve_enabled: form.autoApproveEnabled,
    auto_approve_max_increase: form.autoApproveMaxIncrease,
    auto_approve_max_decrease: form.autoApproveMaxDecrease,
    auto_approve_min_confidence: form.autoApproveMinConfidence,
    min_margin_percent: form.minMarginPercent,
    max_auto_changes_per_day: form.maxAutoChangesPerDay,
    global_cooldown_hours: form.globalCooldownHours,
    blackout_hours_start: form.blackoutHoursStart,
    blackout_hours_end: form.blackoutHoursEnd,
    require_approval_above_price: form.requireApprovalAbovePrice,
    recommendation_valid_hours: form.recommendationValidHours,
    notify_on_auto_apply: form.notifyOnAutoApply,
    notify_on_pending: form.notifyOnPending,
    notification_email: form.notificationEmail || null,
    notification_slack_webhook: form.notificationSlackWebhook || null,
  };
}

// ============================================
// PRIVATE HELPERS
// ============================================

/** "5.00" as "5": the API sends Decimals with their places. */
const plain = (value: string | number) => String(Number(value));

/** What the rule does to the price: "Increase by 5%", "Set to 29.99", "5% below the competitor". */
export function ruleActionText(rule: PricingRule): string {
  switch (rule.action) {
    case 'increase_percent':
      return `Increase by ${plain(rule.action_value)}%`;
    case 'decrease_percent':
      return `Decrease by ${plain(rule.action_value)}%`;
    case 'set_absolute':
      return `Set to ${rule.action_value}`;
    case 'match_competitor':
      return 'Match the competitor';
    case 'undercut_competitor':
      return `${plain(undercutPercent(rule))}% below the competitor`;
    default:
      return rule.action;
  }
}

const POSITION_TEXT: Record<string, string> = {
  below: "your price is below the competitor's",
  match: "your price is about the competitor's",
  above: "your price is above the competitor's",
};

/** When the rule acts, for each rule type: ["Monday, Friday", "09:00 to 17:00 UTC"]. */
export function ruleConditionTexts(rule: PricingRule): string[] {
  switch (rule.rule_type) {
    case 'sentiment_threshold':
      return rule.sentiment_threshold === null
        ? ['No threshold set: never acts']
        : [`Sentiment ${rule.sentiment_direction ?? 'above'} ${plain(rule.sentiment_threshold)}`];
    case 'competitor_relative':
      return rule.price_position && !ACTIONS_ON_THE_COMPETITOR_PRICE.includes(rule.action)
        ? [`Only when ${POSITION_TEXT[rule.price_position] ?? rule.price_position}`]
        : [];
    case 'time_based':
      return [
        weekdaysText(rule.time_days),
        ...(rule.time_start && rule.time_end ? [`${rule.time_start} to ${rule.time_end} UTC`] : []),
      ];
    case 'volume_surge':
      return [`${rule.volume_threshold || DEFAULT_VOLUME_PERCENT}% of the usual mentions`];
    case 'viral_detection': {
      const { viral_threshold_reach: reach, viral_threshold_engagement: engagement } = rule;
      return [
        ...(reach ? [`Waits for a reach of ${reach.toLocaleString()}, which Reddit does not tell: never acts`] : []),
        ...(engagement ? [`At least ${engagement.toLocaleString()} votes and comments in 24 hours`] : []),
        ...(!reach && !engagement ? ['More than 1,000 votes and comments in 24 hours'] : []), // the backend's
        ...(rule.viral_sentiment_min !== null ? [`Min sentiment: ${plain(rule.viral_sentiment_min)}`] : []),
      ];
    }
    default:
      return [];
  }
}

function buildRuleSummary(rule: PricingRule): string {
  return [ruleActionText(rule), ...ruleConditionTexts(rule)].join(' · ');
}

function buildConstraintsSummary(rule: PricingRule): string {
  const parts: string[] = [];
  if (rule.max_change_percent) parts.push(`Max ±${rule.max_change_percent}%`);
  if (rule.min_price) parts.push(`Floor $${rule.min_price}`);
  if (rule.max_price) parts.push(`Ceiling $${rule.max_price}`);
  if (rule.cooldown_hours > 0) parts.push(`${rule.cooldown_hours}h cooldown`);
  return parts.length > 0 ? parts.join(' · ') : 'No constraints';
}

function buildScopeSummary(rule: PricingRule): string {
  if (rule.applies_to_all_products) return 'All products';

  const products = rule.applies_to_products?.length ?? 0;
  const categories = rule.applies_to_categories?.length ?? 0;

  if (products === 0 && categories === 0) {
    return rule.product_id ? '1 product' : 'All products';
  }

  const parts: string[] = [];
  if (products > 0) parts.push(`${products} product${products > 1 ? 's' : ''}`);
  if (categories > 0) parts.push(`${categories} categor${categories > 1 ? 'ies' : 'y'}`);
  return parts.join(', ');
}


// The pricing rule form, 2026-12-24: what it sends, refuses and shows.
//
// An edit left out what the merchant had cleared and what belonged to another scope or rule type:
// a cleared limit stayed, and a rule moved from chosen products to a category kept acting on both.
// "$29.99" became 0, "29abc" 29. A rule for one product was shown as "All products".

import { describe, expect, it } from 'vitest';
import {
  DEFAULT_FORM_DATA,
  changeField,
  formDataToChanges,
  formDataToRequest,
  parseWeekdays,
  readPricingSettings,
  ruleActionText,
  ruleConditionTexts,
  ruleToFormData,
  toggleWeekday,
  validateAndTransform,
  validateRuleForm,
  type PricingSettingsForm,
  type RuleFormData,
} from '@/lib/domain/pricing';
import type { PricingRule } from '@/types';

/** As the API answers for a rule with nothing but its defaults: Decimals as text. */
const STORED: PricingRule = {
  id: 'rule-1',
  user_id: 'user-1',
  product_id: null,
  name: 'Cheer up',
  description: null,
  rule_type: 'sentiment_threshold',
  is_active: true,
  priority: 10,
  applies_to_all_products: true,
  applies_to_products: null,
  applies_to_categories: null,
  sentiment_threshold: '0.50',
  sentiment_direction: 'above',
  competitor_id: null,
  competitor_margin_percent: null,
  price_position: null,
  time_days: null,
  time_start: null,
  time_end: null,
  volume_threshold: null,
  volume_window_hours: 24,
  viral_threshold_reach: null,
  viral_threshold_engagement: null,
  viral_sentiment_min: null,
  action: 'increase_percent',
  action_value: '5.00',
  max_change_percent: '15.00',
  min_price: null,
  max_price: null,
  cooldown_hours: 24,
  created_at: '2026-12-24T10:00:00Z',
  updated_at: '2026-12-24T10:00:00Z',
};

/** The form after the merchant changed `values`, one after the other. */
const change = (form: RuleFormData, values: Partial<RuleFormData>): RuleFormData =>
  Object.entries(values).reduce((changed, [field, value]) => changeField(changed, field as keyof RuleFormData, value), form);
const form = (values: Partial<RuleFormData> = {}) => change(ruleToFormData(STORED), values);

/** The scopes and conditions the form knows, as an edit empties them. */
const NO_SCOPE = {
  product_id: null,
  applies_to_all_products: false,
  applies_to_products: null,
  applies_to_categories: null,
};
const NO_CONDITION = {
  sentiment_threshold: null,
  sentiment_direction: null,
  competitor_id: null,
  competitor_margin_percent: null,
  price_position: null,
  time_days: null,
  volume_threshold: null,
  viral_threshold_reach: null,
  viral_threshold_engagement: null,
};

describe('what the form sends', () => {
  it('is the rule as it was when nothing was changed', () => {
    expect(formDataToRequest(form())).toEqual({
      ...NO_SCOPE,
      ...NO_CONDITION,
      name: 'Cheer up',
      description: null,
      rule_type: 'sentiment_threshold',
      is_active: true,
      priority: 10,
      applies_to_all_products: true,
      sentiment_threshold: 0.5,
      sentiment_direction: 'above',
      action: 'increase_percent',
      action_value: '5.00',
      max_change_percent: '15.00',
      min_price: null,
      max_price: null,
      cooldown_hours: 24,
    });
  });

  it.each<[string, Partial<PricingRule>]>([
    ['one product', { product_id: 'p-1' }],
    ['chosen products', { applies_to_products: ['p-1'] }],
    ['categories', { applies_to_categories: ['Skin'] }],
  ])('is the rule as it was when nothing was changed, for %s', (_scope, scope) => {
    expect(formDataToRequest(ruleToFormData({ ...STORED, ...NO_SCOPE, ...scope }))).toMatchObject({ ...NO_SCOPE, ...scope });
  });

  it.each<[string, Partial<RuleFormData>, object]>([
    ['one product', { scope_type: 'single', product_id: 'p-1' }, { product_id: 'p-1' }],
    ['chosen products', { scope_type: 'multiple', applies_to_products: ['p-1'] }, { applies_to_products: ['p-1'] }],
    ['categories', { scope_type: 'categories', applies_to_categories: ['Skin'] }, { applies_to_categories: ['Skin'] }],
  ])('moves a rule from all products to %s', (_scope, values, sent) => {
    expect(formDataToRequest(form(values))).toMatchObject({ ...NO_SCOPE, ...sent });
  });

  it.each<[string, Partial<RuleFormData>, object]>([
    ['competitor_relative', { competitor_id: 'c-1', price_position: 'above' }, { competitor_id: 'c-1', price_position: 'above' }],
    ['time_based', { time_days: 'friday,monday' }, { time_days: 'monday,friday' }],
    ['volume_surge', { volume_threshold: '300' }, { volume_threshold: 300 }],
    ['viral_detection', { viral_threshold_engagement: '5000' }, { viral_threshold_engagement: 5000 }],
  ])('empties the old condition when the rule becomes a %s rule', (rule_type, values, sent) => {
    const request = formDataToRequest(form({ rule_type: rule_type as RuleFormData['rule_type'], ...values }));
    expect(request).toMatchObject({ rule_type, ...NO_CONDITION, ...sent });
  });

  it('takes back a limit, a description and a cooldown the merchant cleared', () => {
    const stored = ruleToFormData({ ...STORED, description: 'Old', min_price: '10.00', max_price: '90.00', max_change_percent: '40.00' });
    const cleared = { ...stored, description: ' ', min_price: '', max_price: '', max_change_percent: '', cooldown_hours: '' };
    expect(formDataToRequest(cleared)).toMatchObject({
      description: null, min_price: null, max_price: null, max_change_percent: '15', cooldown_hours: 24,
    });
  });

  it('leaves what the form does not show as it is', () => {
    const request = formDataToRequest(form());
    for (const field of ['time_start', 'time_end', 'volume_window_hours', 'viral_sentiment_min']) {
      expect(request).not.toHaveProperty(field);
    }
  });

  it('keeps an inactive rule inactive', () => {
    expect(formDataToRequest(ruleToFormData({ ...STORED, is_active: false })).is_active).toBe(false);
  });

  it.each(['match_competitor', 'undercut_competitor'] as const)('names no price position with %s', (action) => {
    const request = formDataToRequest(form({ rule_type: 'competitor_relative', price_position: 'below', action }));
    expect(request.price_position).toBeNull();
  });

  it('gives a new rule no price position the merchant did not choose', () => {
    expect(DEFAULT_FORM_DATA.price_position).toBe('');
    expect(ruleToFormData({ ...STORED, rule_type: 'competitor_relative' }).price_position).toBe('');
  });
});

// An edit before 2026-12-24 left the old scope stored, and a rule acts on the products of each it has.
describe('a rule stored with several scopes, of which the form shows one', () => {
  const MIXED: PricingRule = {
    ...STORED,
    applies_to_all_products: false,
    product_id: 'p-3',
    applies_to_products: ['p-1', 'p-2'],
    applies_to_categories: ['Shoes', 'Hats'],
  };
  const ALL_OF_THEM = {
    product_id: 'p-3',
    applies_to_all_products: false,
    applies_to_products: ['p-1', 'p-2'],
    applies_to_categories: ['Shoes', 'Hats'],
  };

  it('keeps them all when the merchant changes something else, or chooses the scope that is shown', () => {
    const stored = ruleToFormData(MIXED);
    expect(formDataToRequest(change(stored, { name: 'New name' }))).toMatchObject({ name: 'New name', ...ALL_OF_THEM });
    expect(formDataToRequest(change(stored, { scope_type: 'categories' }))).toMatchObject(ALL_OF_THEM);
  });

  // As the form says beside the scope. Until 2026-12-24 they came back with it, and nothing took them out.
  it.each<[string, Partial<RuleFormData>, Partial<RuleFormData>]>([
    ['a category', { applies_to_categories: ['Hats'] }, { applies_to_categories: ['Shoes', 'Hats'] }],
    ['the kind of scope', { scope_type: 'all' }, { scope_type: 'categories' }],
  ])('drops the others also when %s was changed and put back', (_what, changed, back) => {
    const same = change(change(ruleToFormData(MIXED), changed), back);
    expect(formDataToChanges(same)).toEqual({ ...NO_SCOPE, applies_to_categories: ['Shoes', 'Hats'] });
  });

  it('drops them beside all products, where they mean nothing', () => {
    const stored = ruleToFormData({ ...MIXED, applies_to_all_products: true });
    expect(formDataToRequest(stored)).toMatchObject({ ...NO_SCOPE, applies_to_all_products: true });
  });

  it.each<[string, Partial<RuleFormData>, object]>([
    ['fewer categories', { applies_to_categories: ['Shoes'] }, { applies_to_categories: ['Shoes'] }],
    ['the products taken out, the categories left', { applies_to_products: [] }, { applies_to_categories: ['Shoes', 'Hats'] }],
    ['the products', { scope_type: 'multiple' }, { applies_to_products: ['p-1', 'p-2'] }],
    ['one product', { scope_type: 'single' }, { product_id: 'p-3' }],
    ['all products', { scope_type: 'all' }, { applies_to_all_products: true }],
  ])('has only the scope the merchant chose: %s', (_choice, values, scope) => {
    expect(formDataToRequest(change(ruleToFormData(MIXED), values))).toMatchObject({ ...NO_SCOPE, ...scope });
  });
});

// It sent the whole rule until 2026-12-24, and undid what had been changed in another window since.
describe('what an edit sends', () => {
  const NO_THRESHOLD = { sentiment_threshold: null, sentiment_direction: null };

  // What the form shows of them is not what is stored. It was sent with every save, although nobody had touched it.
  it.each<[string, Partial<PricingRule>]>([
    ['every day, which is stored without days', { ...NO_THRESHOLD, rule_type: 'time_based' }],
    ['days in the words of the old form', { ...NO_THRESHOLD, rule_type: 'time_based', time_days: 'Mon, Fri' }],
    ['a sentiment, without a direction', { sentiment_direction: null }],
    ['a volume, without a threshold', { ...NO_THRESHOLD, rule_type: 'volume_surge' }],
    ['a viral post, with a reach of 0', { ...NO_THRESHOLD, rule_type: 'viral_detection', viral_threshold_reach: 0 }],
    ['a viral post, with 0 votes and comments', { ...NO_THRESHOLD, rule_type: 'viral_detection', viral_threshold_engagement: 0 }],
    ['an undercut with a margin', { action: 'undercut_competitor', action_value: '2.00', competitor_margin_percent: '8.00' }],
    ['an undercut with a value and no margin', { action: 'undercut_competitor', action_value: '7.00' }],
    ['an undercut with a margin and a value of 0', { action: 'undercut_competitor', action_value: '0.00', competitor_margin_percent: '8.00' }],
    ['a match with a value', { action: 'match_competitor' }],
    ['all products, with other scopes left behind', { product_id: 'p-1', applies_to_products: ['p-1'], applies_to_categories: ['Skin'] }],
  ])('is only what was changed, for a rule for %s', (_rule, values) => {
    const stored = ruleToFormData({ ...STORED, ...values });
    expect(formDataToChanges(stored)).toEqual({});
    expect(formDataToChanges(change(stored, { description: 'New words' }))).toEqual({ description: 'New words' });
  });

  // The API checks the stored 0 with the next limit, and refuses it.
  it('is also the 5 % the form shows for an undercut stored without a percentage', () => {
    const stored = ruleToFormData({ ...STORED, action: 'undercut_competitor', action_value: '0.00' });
    expect(formDataToChanges(change(stored, { min_price: '10' }))).toEqual({
      min_price: '10', action: 'undercut_competitor', action_value: '5', competitor_margin_percent: null,
    });
  });

  // The form does not ask for a position with Match Competitor, and the backend does not look at it.
  it('is also a position taken away together with the action that hid it', () => {
    const stored = ruleToFormData({ ...STORED, ...NO_THRESHOLD, rule_type: 'competitor_relative', action: 'match_competitor', price_position: 'below' });
    expect(formDataToChanges(change(stored, { description: 'New words' }))).toEqual({ description: 'New words' });
    expect(formDataToChanges(change(stored, { action: 'increase_percent', price_position: '' }))).toMatchObject({
      action: 'increase_percent', rule_type: 'competitor_relative', price_position: null,
    });

    // Left behind in a rule of another type it means nothing: the conditions stay as they are.
    const leftBehind = ruleToFormData({ ...STORED, price_position: 'below' });
    expect(formDataToChanges(change(leftBehind, { action: 'decrease_percent' }))).toEqual({
      action: 'decrease_percent', action_value: '5.00', competitor_margin_percent: null,
    });
  });

  it('is only the action when a competitor rule without a position gets another one', () => {
    const stored = ruleToFormData({ ...STORED, ...NO_THRESHOLD, rule_type: 'competitor_relative' });
    expect(formDataToChanges(change(stored, { action: 'decrease_percent' }))).toEqual({
      action: 'decrease_percent', action_value: '5.00', competitor_margin_percent: null,
    });
  });

  it('is a new name also when it is the same number', () => {
    expect(formDataToChanges(change(ruleToFormData({ ...STORED, name: '5.0' }), { name: '5' }))).toEqual({ name: '5' });
  });

  it('is the whole scope for another product', () => {
    const stored = ruleToFormData({ ...STORED, ...NO_SCOPE, product_id: 'p-1' });
    expect(formDataToChanges(change(stored, { product_id: 'p-2' }))).toEqual({ ...NO_SCOPE, product_id: 'p-2' });
  });

  it('is every condition for another type, also those without a field', () => {
    const viral = ruleToFormData({
      ...STORED, ...NO_THRESHOLD, rule_type: 'viral_detection',
      viral_threshold_reach: 5000, viral_threshold_engagement: 900, viral_sentiment_min: '0.50',
    });
    expect(formDataToChanges(change(viral, { rule_type: 'time_based', time_days: 'monday' }))).toEqual({
      rule_type: 'time_based', time_days: 'monday', time_start: null, time_end: null,
      sentiment_threshold: null, sentiment_direction: null, competitor_id: null, price_position: null, volume_threshold: null,
      viral_threshold_reach: null, viral_threshold_engagement: null, viral_sentiment_min: null,
    });
  });

  // An earlier save can be stored although it failed: its answer was lost.
  it('is again what was sent before, also when it was put back', () => {
    expect(formDataToChanges(form(), ['action', 'action_value', 'competitor_margin_percent'])).toEqual({
      action: 'increase_percent', action_value: '5.00', competitor_margin_percent: null,
    });
  });
});

describe('the conditions the form has no field for', () => {
  it.each<[string, Partial<PricingRule>, object]>([
    [
      'the hours',
      { rule_type: 'time_based', time_days: 'friday', time_start: '22:00', time_end: '23:30' },
      { time_days: 'friday', time_start: '22:00', time_end: '23:30' },
    ],
    ['the hours of a surge', { rule_type: 'volume_surge', volume_threshold: 300, volume_window_hours: 48 }, { volume_window_hours: 48 }],
    [
      'the sentiment of a viral post',
      { rule_type: 'viral_detection', viral_threshold_engagement: 900, viral_sentiment_min: '0.00' },
      { viral_threshold_engagement: 900, viral_sentiment_min: '0.00' },
    ],
  ])('go into a copy of the rule: %s', (_what, conditions, sent) => {
    // As the page for a copy fills the form (app/(dashboard)/pricing/rules/new/page.tsx).
    const copy = ruleToFormData({ ...STORED, ...conditions, name: 'Cheer up (Copy)' });
    expect(validateAndTransform(copy)).toMatchObject({ success: true, data: { name: 'Cheer up (Copy)', ...sent } });
  });

  it('do not go into a rule of another type', () => {
    const stored = ruleToFormData({ ...STORED, rule_type: 'time_based', time_start: '22:00', time_end: '23:30' });
    const request = formDataToRequest({ ...stored, rule_type: 'volume_surge', volume_threshold: '300' });
    expect(request).toMatchObject({ time_start: null, time_end: null });
    expect(request).not.toHaveProperty('volume_window_hours');
  });

  // Stored before the API checked them. Sent, they would block every edit of the rule.
  it.each<[string, Partial<PricingRule>, string[]]>([
    ['one hour alone', { rule_type: 'time_based', time_start: '22:00' }, ['time_start', 'time_end']],
    ['hours of another form', { rule_type: 'time_based', time_start: '9:00', time_end: '17:00' }, ['time_start', 'time_end']],
    ['a window of 1000 hours', { rule_type: 'volume_surge', volume_threshold: 300, volume_window_hours: 1000 }, ['volume_window_hours']],
    [
      'a sentiment above 1',
      { rule_type: 'viral_detection', viral_threshold_engagement: 900, viral_sentiment_min: '1.50' },
      ['viral_sentiment_min'],
    ],
  ])('stay out of the request when the API would refuse them: %s', (_what, conditions, fields) => {
    const result = validateAndTransform(ruleToFormData({ ...STORED, ...conditions }));
    expect(result.success).toBe(true);
    for (const field of fields) expect(result).not.toHaveProperty(['data', field]);
  });
});

describe('a rule stored without the number its type goes by', () => {
  const viral = (values: Partial<PricingRule>) => ruleToFormData({ ...STORED, rule_type: 'viral_detection', ...values });

  it.each([null, 0])('can stay without votes and comments (%s): it acts on what is viral for every product', (viral_threshold_engagement) => {
    const stored = viral({ viral_threshold_engagement });
    expect(stored.viral_threshold_engagement).toBe('');
    expect(validateAndTransform({ ...stored, name: 'New name' })).toMatchObject({
      success: true,
      data: { name: 'New name', viral_threshold_reach: null, viral_threshold_engagement: null },
    });
    expect(validateRuleForm({ ...stored, viral_threshold_engagement: '0' })).toHaveProperty('viral_threshold_engagement');
  });

  it('cannot lose the votes and comments it has', () => {
    const stored = viral({ viral_threshold_engagement: 900 });
    expect(stored.viral_threshold_engagement).toBe('900');
    expect(validateRuleForm({ ...stored, viral_threshold_engagement: '' })).toHaveProperty('viral_threshold_engagement');
  });

  // BUG-735: the form asked for a reach only, which Reddit does not tell. No such rule ever acted.
  it('has to go by votes and comments when it waited for a reach', () => {
    const waiting = viral({ viral_threshold_reach: 5000 });
    expect(validateRuleForm({ ...waiting, name: 'New name' })).toEqual({ viral_threshold_engagement: 'Enter a whole number above 0' });
    expect(formDataToChanges(change(waiting, { viral_threshold_engagement: '300' }))).toMatchObject({
      rule_type: 'viral_detection', viral_threshold_reach: null, viral_threshold_engagement: 300,
    });

    const both = viral({ viral_threshold_reach: 5000, viral_threshold_engagement: 900 }); // only the API could make one
    expect(formDataToChanges(both)).toMatchObject({ viral_threshold_reach: null, viral_threshold_engagement: 900 });
  });

  it.each([null, 0])('shows the 200% the backend takes for a volume threshold of %s', (volume_threshold) => {
    const stored = ruleToFormData({ ...STORED, rule_type: 'volume_surge', volume_threshold });
    expect(stored.volume_threshold).toBe('200');
    expect(ruleToFormData({ ...STORED, volume_threshold }).volume_threshold).not.toBe('200');
  });
});

describe('an undercut rule', () => {
  const undercut = { ...STORED, rule_type: 'competitor_relative', action: 'undercut_competitor' } as const;

  it.each([
    ['its margin, which wins in the backend', { competitor_margin_percent: '8.00', action_value: '2.00' }, '8.00'],
    ['what was typed in the form', { competitor_margin_percent: null, action_value: '2.00' }, '2.00'],
    ["the backend's 5% when it names none", { competitor_margin_percent: '0.00', action_value: '0.00' }, '5'],
    // The backend goes by both: a price 5% above the competitor's, and one 2% above.
    ['a margin below 0 as it is stored', { competitor_margin_percent: '-5.00', action_value: '0.00' }, '-5.00'],
    ['an action value below 0 as it is stored', { competitor_margin_percent: null, action_value: '-2.00' }, '-2.00'],
  ])('shows %s', (_what, stored, shown) => {
    expect(ruleToFormData({ ...undercut, ...stored }).action_value).toBe(shown);
    expect(ruleActionText({ ...undercut, ...stored })).toBe(`${Number(shown)}% below the competitor`);
  });

  it('goes by what is typed from then on', () => {
    const edited = { ...ruleToFormData({ ...undercut, competitor_margin_percent: '8.00' }), action_value: '3' };
    expect(formDataToRequest(edited)).toMatchObject({ action_value: '3', competitor_margin_percent: null });
  });
});

describe('what the form refuses', () => {
  const VALUE: [Partial<RuleFormData>, string[], string[]][] = [
    [{ action: 'increase_percent' }, ['', '0', '-5', '101', 'abc', '5 percent'], ['0.5', '100', '5%', ' 5 ', '5 %', ' 5 % ']],
    [{ action: 'decrease_percent' }, ['0', '100'], ['99.9']],
    [{ action: 'undercut_competitor' }, ['0', '100'], ['5']],
    [{ action: 'set_absolute' }, ['', '0', '$29.99', '29abc', '1,5', '100000000'], ['29.99', '.5', '99999999.99']],
    [{ action: 'match_competitor' }, [], ['', 'anything']],
  ];
  it.each(VALUE)('an action value %o does not take', (values, refused, taken) => {
    for (const action_value of refused) expect(validateRuleForm(form({ ...values, action_value })), action_value).toHaveProperty('action_value');
    for (const action_value of taken) expect(validateRuleForm(form({ ...values, action_value })), action_value).toEqual({});
  });

  it.each<[keyof RuleFormData, Partial<RuleFormData>, string[], string[]]>([
    ['sentiment_threshold', {}, ['', '1.5', '-2', '0,5'], ['-1', '0', '1']],
    ['volume_threshold', { rule_type: 'volume_surge' }, ['', '50', '100', '150.5', '100001'], ['101', '200']],
    ['viral_threshold_engagement', { rule_type: 'viral_detection' }, ['', '0', '2147483648', '1e4'], ['1', '10000']],
    ['time_days', { rule_type: 'time_based' }, ['', 'someday'], ['monday']],
    ['max_change_percent', {}, ['0', '101', 'x'], ['', '0.5', '100']],
    ['min_price', {}, ['0', '-1', '$5'], ['', '0.01']],
    ['max_price', {}, ['0', '100000000'], ['', '99999999.99']],
    ['cooldown_hours', {}, ['-1', '1.5', '8761'], ['', '0', '8760']],
    ['name', {}, ['', '   ', 'x'.repeat(101)], ['x'.repeat(100)]],
    ['description', {}, ['x'.repeat(501)], ['', 'x'.repeat(500)]],
  ])('a %s out of its range', (field, values, refused, taken) => {
    for (const value of refused) expect(validateRuleForm(form({ ...values, [field]: value })), value).toHaveProperty(field);
    for (const value of taken) expect(validateRuleForm(form({ ...values, [field]: value })), value).toEqual({});
  });

  it.each<[keyof RuleFormData, Partial<RuleFormData>, string]>([
    ['product_id', { scope_type: 'single', product_id: '' }, 'Select a product'],
    ['applies_to_products', { scope_type: 'multiple', applies_to_products: [] }, 'Select at least one product'],
    ['applies_to_categories', { scope_type: 'categories', applies_to_categories: [] }, 'Select at least one category'],
  ])('a scope without its %s', (field, values, text) => {
    expect(validateRuleForm(form(values))).toEqual({ [field]: text });
  });

  // What the API takes (backend/schemas/pricing.py): it counts the bytes of all categories together, an emoji is four.
  it.each<[string, Partial<PricingRule>, RegExp]>([
    ['products', { applies_to_products: Array.from({ length: 3_001 }, (_, n) => `p-${n}`) }, /^A rule can have at most 3,000 products\. Choose fewer, /],
    ['categories', { applies_to_categories: Array.from({ length: 1_001 }, (_, n) => `c-${n}`) }, /^A rule can have at most 1,000 categories\. Choose fewer, /],
    ['emoji in its categories', { applies_to_categories: Array(126).fill('\u{1F600}'.repeat(100)) }, /^All categories together can have at most 50,000 characters\. /],
  ])('too many %s, unless they are stored and were left alone', (_what, scope, message) => {
    const [[field, all]] = Object.entries(scope) as [keyof RuleFormData, string[]][];
    const scope_type = field === 'applies_to_products' ? 'multiple' : 'categories';
    expect(validateRuleForm(form({ scope_type, [field]: all.slice(1) }))).toEqual({});
    expect(validateRuleForm(form({ scope_type, [field]: all }))).toEqual({ [field]: expect.stringMatching(message) });

    // Stored with more before there were limits, the rule can still be changed in everything else (BUG-675).
    const stored = ruleToFormData({ ...STORED, applies_to_all_products: false, ...scope });
    const renamed = change(stored, { name: 'New name' });
    expect(validateRuleForm(renamed)).toEqual({});
    expect(formDataToChanges(renamed)).toEqual({ name: 'New name' });
    expect(validateRuleForm(change(stored, { [field]: [...all] }))).toHaveProperty(field);
  });

  it('a priority that is no whole number from 0 to 100', () => {
    for (const priority of [-1, 101, 1.5]) {
      expect(validateRuleForm(form({ priority })), String(priority)).toEqual({ priority: 'Enter a whole number from 0 to 100' });
    }
    for (const priority of [0, 100]) expect(validateRuleForm(form({ priority })), String(priority)).toEqual({});
  });

  // "Enter a price above 0" stood under each of these.
  it('a price, with a text that fits whatever is wrong with it', () => {
    const text = 'Enter a price above 0, at most 99,999,999.99, like 1299.50';
    for (const price of ['0', '100000000', '$29.99', '1,000']) {
      expect(validateRuleForm(form({ action: 'set_absolute', action_value: price })), price).toEqual({ action_value: text });
      expect(validateRuleForm(form({ min_price: price })), price).toEqual({ min_price: `${text}, or leave it empty` });
      expect(validateRuleForm(form({ max_price: price })), price).toEqual({ max_price: `${text}, or leave it empty` });
    }
  });

  it('a maximum price below the minimum', () => {
    expect(validateRuleForm(form({ min_price: '50', max_price: '40' }))).toHaveProperty('max_price');
    expect(validateRuleForm(form({ min_price: '40', max_price: '40' }))).toEqual({});
  });

  it('nothing for a value of another rule type, which it does not send', () => {
    const result = validateAndTransform(form({ rule_type: 'time_based', time_days: 'monday', volume_threshold: 'x', sentiment_threshold: '9' }));
    expect(result.success).toBe(true);
  });
});

describe('the days of a time-based rule', () => {
  it('are read however an older rule names them', () => {
    expect(parseWeekdays('Fri, monday,MON')).toEqual(['monday', 'friday']);
    expect(parseWeekdays(null)).toEqual([]);
  });

  // The old form took any text. The backend compares the first three letters of each part.
  it.each<[string, string[], string]>([
    ['Tues, Thurs', ['tuesday', 'thursday'], 'Tuesday, Thursday'],
    ['wed,thur,fri', ['wednesday', 'thursday', 'friday'], 'Wednesday, Thursday, Friday'],
    ['Mondays', ['monday'], 'Monday'],
    ['Mon-Fri', ['monday'], 'Monday'],
  ])('are the ones the backend acts on for "%s"', (time_days, days, text) => {
    const stored: PricingRule = { ...STORED, rule_type: 'time_based', time_days };
    expect(ruleToFormData(stored).time_days).toBe(days.join(','));
    expect(formDataToRequest(ruleToFormData(stored)).time_days).toBe(days.join(','));
    expect(ruleConditionTexts(stored)).toEqual([text]);
  });

  it.each(['weekends', 'daily'])('are none for "%s", with which the rule never acts', (time_days) => {
    const stored: PricingRule = { ...STORED, rule_type: 'time_based', time_days };
    expect(ruleToFormData(stored).time_days).toBe('');
    expect(validateRuleForm(ruleToFormData(stored))).toEqual({ time_days: 'Select at least one day' });
    expect(ruleConditionTexts(stored)).toEqual([`No day in "${time_days}": never acts`]);
  });

  it('can be switched one by one', () => {
    expect(toggleWeekday('', 'friday')).toBe('friday');
    expect(toggleWeekday('friday', 'monday')).toBe('monday,friday');
    expect(toggleWeekday('monday,friday', 'friday')).toBe('monday');
  });

  it('are all seven for a stored rule without days, which acts every day', () => {
    const stored = ruleToFormData({ ...STORED, rule_type: 'time_based', time_days: null });
    expect(stored.time_days.split(',')).toHaveLength(7);
    expect(ruleToFormData({}).time_days).toBe('');
  });
});

describe('what a rule card says', () => {
  it.each<[Partial<PricingRule>, string]>([
    [{ action: 'increase_percent' }, 'Increase by 5%'],
    [{ action: 'decrease_percent', action_value: '2.50' }, 'Decrease by 2.5%'],
    [{ action: 'set_absolute', action_value: '29.90' }, 'Set to 29.90'],
    [{ action: 'match_competitor', action_value: '0.00' }, 'Match the competitor'],
  ])('of the action of %o', (values, text) => {
    expect(ruleActionText({ ...STORED, ...values })).toBe(text);
  });

  it.each<[Partial<PricingRule>, string[]]>([
    [{}, ['Sentiment above 0.5']],
    [{ sentiment_threshold: '0.00', sentiment_direction: 'below' }, ['Sentiment below 0']],
    [{ sentiment_threshold: null }, ['No threshold set: never acts']],
    [{ rule_type: 'competitor_relative', price_position: 'above' }, ["Only when your price is above the competitor's"]],
    [{ rule_type: 'competitor_relative', price_position: 'below', action: 'match_competitor' }, []],
    [{ rule_type: 'time_based', time_days: 'mon,friday', time_start: '09:00', time_end: '17:00' }, ['Monday, Friday', '09:00 to 17:00 UTC']],
    [{ rule_type: 'time_based' }, ['Every day']],
    [{ rule_type: 'time_based', time_days: '' }, ['Every day']],
    [{ rule_type: 'volume_surge', volume_threshold: 150 }, ['150% of the usual mentions']],
    [{ rule_type: 'volume_surge', volume_threshold: 0 }, ['200% of the usual mentions']], // the backend's
    [{ rule_type: 'volume_surge', volume_threshold: null }, ['200% of the usual mentions']],
    [{ rule_type: 'viral_detection', viral_threshold_engagement: 900, viral_sentiment_min: '0.00' }, ['At least 900 votes and comments in 24 hours', 'Min sentiment: 0']],
    [{ rule_type: 'viral_detection', viral_threshold_reach: 5000 }, [`Waits for a reach of ${(5000).toLocaleString()}, which Reddit does not tell: never acts`]],
    [{ rule_type: 'viral_detection' }, ['More than 1,000 votes and comments in 24 hours']], // the backend's
  ])('of the conditions of %o', (values, texts) => {
    expect(ruleConditionTexts({ ...STORED, ...values })).toEqual(texts);
  });
});

describe('the numbers of the pricing settings page', () => {
  const saved: PricingSettingsForm = {
    auto_approve_enabled: true,
    auto_approve_max_increase: '5',
    auto_approve_max_decrease: '250', // stored before the bounds
    auto_approve_min_confidence: '0.7',
    min_margin_percent: '10',
    global_cooldown_hours: '24',
  };

  it('sends what was changed, as numbers', () => {
    const changed = { ...saved, auto_approve_enabled: false, auto_approve_max_increase: '7.5', global_cooldown_hours: '0' };
    expect(readPricingSettings(changed, saved)).toEqual({
      success: true,
      data: { auto_approve_enabled: false, auto_approve_max_increase: 7.5, global_cooldown_hours: 0 },
    });
    expect(readPricingSettings(saved, saved)).toEqual({ success: true, data: {} });
  });

  // Their inputs are disabled while automatic approval is off.
  it.each(['auto_approve_max_increase', 'auto_approve_max_decrease'] as const)(
    'lets automatic approval be switched off while %s is emptied',
    (field) => {
      const off = { ...saved, auto_approve_enabled: false, [field]: '' };
      expect(readPricingSettings(off, saved)).toEqual({ success: true, data: { auto_approve_enabled: false } });
      expect(readPricingSettings({ ...off, auto_approve_min_confidence: '70' }, saved)).toEqual({
        success: false,
        errors: { auto_approve_min_confidence: 'Enter a number from 0 to 1' },
      });
      // Switched on again, it counts.
      expect(readPricingSettings({ ...off, auto_approve_enabled: true }, saved)).toMatchObject({ success: false });
    }
  );

  it.each<[keyof PricingSettingsForm, string[]]>([
    ['auto_approve_max_increase', ['', '-1', '101', 'x']],
    ['auto_approve_max_decrease', ['', '101']],
    ['auto_approve_min_confidence', ['', '70', '-0.1']],
    ['min_margin_percent', ['', '-1', '100.5']],
    ['global_cooldown_hours', ['', '1.5', '-1', '8761']],
  ])('names the %s that is empty or out of range', (field, refused) => {
    for (const value of refused) {
      const result = readPricingSettings({ ...saved, [field]: value }, saved);
      expect(result, value).toMatchObject({ success: false, errors: { [field]: expect.any(String) } });
    }
  });
});

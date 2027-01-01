'use client';

// frontend/components/features/pricing/RuleForm.tsx

import { useState, useCallback, useMemo, useRef } from 'react';
import { Loader2 } from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/Button';
import { useCompetitors } from '@/lib/hooks/use-competitors';
import { useCreatePricingRule, useUpdatePricingRule } from '@/lib/hooks/use-pricing';
import { useProducts } from '@/lib/hooks/use-products';
import type { PricingRule } from '@/types';

// Domain layer - single source of truth for transformations
import {
  changeField,
  formDataToChanges,
  ruleToFormData,
  validateAndTransform,
  DEFAULT_FORM_DATA,
  type RuleFormData,
  type RuleFormErrors,
} from '@/lib/domain/pricing';

import {
  RuleFormBasic,
  RuleFormScope,
  RuleFormConditions,
  RuleFormActions,
} from './rule-form';

interface RuleFormProps {
  initialData?: Partial<PricingRule>;
  ruleId?: string;
  onSuccess?: () => void;
  onCancel?: () => void;
}

export function RuleForm({ initialData, ruleId, onSuccess, onCancel }: RuleFormProps) {
  const [formData, setFormData] = useState<RuleFormData>(() =>
    initialData ? ruleToFormData(initialData) : DEFAULT_FORM_DATA
  );
  const [errors, setErrors] = useState<RuleFormErrors>({});
  const sentBefore = useRef<string[]>([]); // for formDataToChanges

  const createMutation = useCreatePricingRule();
  const updateMutation = useUpdatePricingRule();
  const { data: productsData, isLoading: isLoadingProducts } = useProducts('all');
  const { data: competitorsData } = useCompetitors('all');

  const products = useMemo(() => productsData?.items ?? [], [productsData?.items]);
  const categories = useMemo(() => {
    const cats = new Set<string>();
    products.forEach(p => { if (p.category) cats.add(p.category); });
    // The rule's own too: one that no product has any more could not be taken out.
    initialData?.applies_to_categories?.forEach(cat => cats.add(cat));
    return Array.from(cats).sort();
  }, [products, initialData?.applies_to_categories]);

  const isEditing = !!ruleId;
  const isSubmitting = createMutation.isPending || updateMutation.isPending;

  // What is shown and sent. A copy goes without the products deleted since: the API refuses a new rule with one of them.
  const form = useMemo(() => {
    if (isEditing || !productsData) return formData;
    const existing = new Set(productsData.items.map(p => p.id));
    return { ...formData, applies_to_products: formData.applies_to_products.filter(id => existing.has(id)) };
  }, [formData, isEditing, productsData]);

  const handleChange = useCallback((field: keyof RuleFormData, value: string | boolean | number | string[]) => {
    setFormData(prev => changeField(prev, field, value));
    if (errors[field]) setErrors(prev => ({ ...prev, [field]: undefined }));
  }, [errors]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    
    const result = validateAndTransform(form);
    // The API refuses a new rule for a competitor deleted since its original was made. An edit may keep it.
    const isCompetitorGone =
      !isEditing &&
      form.rule_type === 'competitor_relative' &&
      form.competitor_id !== '' &&
      competitorsData !== undefined &&
      !competitorsData.items.some(c => c.id === form.competitor_id);

    if (!result.success || isCompetitorGone) {
      setErrors({
        ...(!result.success && result.errors),
        ...(isCompetitorGone && { competitor_id: 'This competitor was deleted. Choose another one.' }),
      });
      return toast.error('Please fix the errors before submitting');
    }

    try {
      if (isEditing) {
        const changes = formDataToChanges(form, sentBefore.current);
        sentBefore.current = Object.keys(changes);
        await updateMutation.mutateAsync({ id: ruleId, data: changes });
      } else {
        await createMutation.mutateAsync(result.data);
      }
      onSuccess?.();
    } catch {
      // The mutation hook already showed the server's message (use-pricing.ts); keep the form open.
    }
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-6">
      <RuleFormBasic data={form} errors={errors} onChange={handleChange} />
      <RuleFormScope data={form} errors={errors} onChange={handleChange} products={products} categories={categories} isLoading={isLoadingProducts} areProductsKnown={!!productsData} />
      <RuleFormConditions data={form} errors={errors} onChange={handleChange} />
      <RuleFormActions data={form} errors={errors} onChange={handleChange} />

      <div className="flex justify-end gap-3 pt-4">
        {onCancel && <Button type="button" variant="secondary" onClick={onCancel}>Cancel</Button>}
        <Button type="submit" variant="primary" disabled={isSubmitting}>
          {isSubmitting && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
          {isEditing ? 'Update Rule' : 'Create Rule'}
        </Button>
      </div>
    </form>
  );
}



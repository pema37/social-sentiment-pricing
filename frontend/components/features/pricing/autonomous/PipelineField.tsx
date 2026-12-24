// frontend/components/features/pricing/autonomous/PipelineField.tsx

import type { PipelineVariant } from './agents';

/** The classes of the field's parts on each page; the control adds `invalid` when the field has an error, else `valid`. */
const THEMES: Record<PipelineVariant, { label: string; control: string; valid: string; invalid: string; error: string }> = {
  demo: {
    label: 'text-xs text-zinc-500 block mb-1',
    control: 'w-full bg-zinc-800 border rounded px-3 py-2 text-sm disabled:opacity-50',
    valid: 'border-zinc-700',
    invalid: 'border-red-500',
    error: 'mt-1 text-xs text-red-400',
  },
  dashboard: {
    label: 'text-xs text-muted-foreground block mb-1',
    control:
      'w-full rounded-lg border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50',
    valid: '',
    invalid: 'border-red-500',
    error: 'mt-1 text-xs text-red-600',
  },
};

interface PipelineFieldErrorProps {
  /** The id the input names in aria-describedby. */
  id: string;
  /** The field's error (lib/domain/autonomous-inputs.ts); nothing is rendered without one. */
  message?: string;
  variant?: PipelineVariant;
}

/** The error of one pipeline input, shown under it. For a control this file does not draw. */
export function PipelineFieldError({ id, message, variant = 'dashboard' }: PipelineFieldErrorProps) {
  if (!message) return null;
  return (
    <p id={id} role="alert" className={THEMES[variant].error}>
      {message}
    </p>
  );
}

interface PipelineFieldProps {
  /** The input's id; its error's id is `${id}-error`. */
  id: string;
  label: string;
  /** The text of the input, as typed: lib/domain/autonomous-inputs.ts reads the number from it. */
  value: string;
  onChange: (value: string) => void;
  /** The field's error, from validateAutonomousInputs. */
  error?: string;
  type?: 'text' | 'number';
  step?: string;
  disabled?: boolean;
  variant?: PipelineVariant;
}

/**
 * One input of the pipeline form, with its label and its error.
 *
 * The form keeps what was typed. An input kept as `parseFloat(text) || 0` turns an emptied
 * field into 0 on the spot, and 0 is what is sent.
 */
export function PipelineField({
  id,
  label,
  value,
  onChange,
  error,
  type = 'number',
  step,
  disabled,
  variant = 'dashboard',
}: PipelineFieldProps) {
  const theme = THEMES[variant];
  const errorId = `${id}-error`;

  return (
    <div>
      <label htmlFor={id} className={theme.label}>
        {label}
      </label>
      <input
        id={id}
        type={type}
        step={step}
        value={value}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? errorId : undefined}
        className={[theme.control, 'font-mono', error ? theme.invalid : theme.valid].filter(Boolean).join(' ')}
      />
      <PipelineFieldError id={errorId} message={error} variant={variant} />
    </div>
  );
}

interface PipelineSelectProps {
  /** The select's id; its error's id is `${id}-error`. */
  id: string;
  label: string;
  /** The value of the option shown. It must have one: a select shows its first option otherwise. */
  value: string;
  onChange: (value: string) => void;
  options: readonly { value: string; label: string }[];
  /** The field's error, from validateAutonomousInputs. */
  error?: string;
  variant?: PipelineVariant;
}

/** One choice of the pipeline form, with its label and its error. */
export function PipelineSelect({
  id,
  label,
  value,
  onChange,
  options,
  error,
  variant = 'dashboard',
}: PipelineSelectProps) {
  const theme = THEMES[variant];
  const errorId = `${id}-error`;

  return (
    <div>
      <label htmlFor={id} className={theme.label}>
        {label}
      </label>
      <select
        id={id}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? errorId : undefined}
        className={[theme.control, error ? theme.invalid : theme.valid].filter(Boolean).join(' ')}
      >
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
      <PipelineFieldError id={errorId} message={error} variant={variant} />
    </div>
  );
}

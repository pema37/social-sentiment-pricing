// frontend/components/features/pricing/autonomous/__tests__/PipelineField.test.tsx

import { useState } from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { PipelineField, PipelineFieldError, PipelineSelect } from '@/components/features/pricing/autonomous';
import { validateAutonomousInputs, autonomousFormFrom } from '@/lib/domain/autonomous-inputs';

const PRICE_ERROR = 'The current price must be greater than 0.';

describe('PipelineField', () => {
  it('labels its input', () => {
    render(<PipelineField id="price" label="Current Price ($)" value="99.99" onChange={() => {}} />);

    const input = screen.getByLabelText('Current Price ($)') as HTMLInputElement;
    expect(input.id).toBe('price');
    expect(input.value).toBe('99.99');
  });

  it('is a number input unless told otherwise', () => {
    const { rerender } = render(<PipelineField id="f" label="Field" value="1" onChange={() => {}} step="0.5" />);
    const input = screen.getByLabelText('Field') as HTMLInputElement;
    expect([input.type, input.step]).toEqual(['number', '0.5']);

    rerender(<PipelineField id="f" label="Field" value="demo-product-001" onChange={() => {}} type="text" />);
    expect((screen.getByLabelText('Field') as HTMLInputElement).type).toBe('text');
  });

  it('hands on the text typed, not a number read from it', () => {
    const onChange = vi.fn();
    render(<PipelineField id="price" label="Price" value="99.99" onChange={onChange} />);

    fireEvent.change(screen.getByLabelText('Price'), { target: { value: '' } });
    fireEvent.change(screen.getByLabelText('Price'), { target: { value: '0' } });

    expect(onChange.mock.calls).toEqual([[''], ['0']]);
  });

  it('shows no error, and marks nothing invalid, while the field is valid', () => {
    render(<PipelineField id="price" label="Price" value="99.99" onChange={() => {}} />);

    const input = screen.getByLabelText('Price');
    expect(screen.queryByRole('alert')).toBeNull();
    expect(input.hasAttribute('aria-invalid')).toBe(false);
    expect(input.hasAttribute('aria-describedby')).toBe(false);
  });

  it.each(['demo', 'dashboard'] as const)('shows its error under the input and ties it to it on the %s page', (variant) => {
    render(<PipelineField id="price" label="Price" value="0" onChange={() => {}} error={PRICE_ERROR} variant={variant} />);

    const input = screen.getByLabelText('Price');
    const error = screen.getByRole('alert');
    expect(error.textContent).toBe(PRICE_ERROR);
    expect(error.id).toBe('price-error');
    expect(input.getAttribute('aria-invalid')).toBe('true');
    expect(input.getAttribute('aria-describedby')).toBe('price-error');
    expect(input.className).toContain('border-red-500');
    expect(error.className).toMatch(/text-red-/);
    expect(input.compareDocumentPosition(error) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('gives each field its own error id', () => {
    render(
      <>
        <PipelineField id="price" label="Price" value="0" onChange={() => {}} error="Price error" />
        <PipelineField id="cost" label="Cost" value="-1" onChange={() => {}} error="Cost error" />
      </>
    );

    expect(screen.getAllByRole('alert').map((error) => [error.id, error.textContent])).toEqual([
      ['price-error', 'Price error'],
      ['cost-error', 'Cost error'],
    ]);
  });

  it('can be disabled', () => {
    render(<PipelineField id="price" label="Price" value="1" onChange={() => {}} disabled />);

    expect((screen.getByLabelText('Price') as HTMLInputElement).disabled).toBe(true);
  });

  it('is drawn dark on the demo page and light on the dashboard page', () => {
    render(
      <>
        <PipelineField id="demo" label="Demo" value="1" onChange={() => {}} variant="demo" />
        <PipelineField id="dashboard" label="Dashboard" value="1" onChange={() => {}} />
      </>
    );

    expect(screen.getByLabelText('Demo').className).toContain('bg-zinc-800');
    expect(screen.getByLabelText('Dashboard').className).toContain('bg-background');
  });

  it('keeps what was typed and shows the error the rules give for it', () => {
    // The pipeline pages kept `parseFloat(text) || 0`: an emptied field turned into 0 at once.
    function PriceForm() {
      const [form, setForm] = useState(() =>
        autonomousFormFrom({
          product_id: 'p1',
          current_price: 99.99,
          product_category: 'electronics',
          cost_basis: 45,
          margin_floor_pct: 20,
        })
      );
      return (
        <PipelineField
          id="price"
          label="Price"
          value={form.current_price}
          onChange={(current_price) => setForm((f) => ({ ...f, current_price }))}
          error={validateAutonomousInputs(form).errors.current_price}
        />
      );
    }
    render(<PriceForm />);
    const input = screen.getByLabelText('Price') as HTMLInputElement;

    fireEvent.change(input, { target: { value: '' } });
    expect(input.value).toBe('');
    expect(screen.getByRole('alert').textContent).toBe('Enter the current price as a number.');

    fireEvent.change(input, { target: { value: '0' } });
    expect(input.value).toBe('0');
    expect(screen.getByRole('alert').textContent).toBe(PRICE_ERROR);

    fireEvent.change(input, { target: { value: '89.5' } });
    expect(input.value).toBe('89.5');
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('PipelineSelect', () => {
  const OPTIONS = [
    { value: '', label: 'No category' },
    { value: 'Snowboards', label: 'Snowboards (from the product)' },
    { value: 'fashion', label: 'Fashion' },
  ];
  const TOO_LONG = 'The category must be at most 100 characters.';
  const select = () => screen.getByLabelText('Category') as HTMLSelectElement;

  it('labels its select and shows the options in order, with the one of its value chosen', () => {
    render(<PipelineSelect id="category" label="Category" value="Snowboards" onChange={() => {}} options={OPTIONS} />);

    expect(select().id).toBe('category');
    expect(Array.from(select().options).map(({ value, textContent }) => [value, textContent])).toEqual([
      ['', 'No category'],
      ['Snowboards', 'Snowboards (from the product)'],
      ['fashion', 'Fashion'],
    ]);
    expect(select().options[select().selectedIndex].textContent).toBe('Snowboards (from the product)');
  });

  it('hands on the value of the option picked, the empty one too', () => {
    const onChange = vi.fn();
    render(<PipelineSelect id="category" label="Category" value="Snowboards" onChange={onChange} options={OPTIONS} />);

    fireEvent.change(select(), { target: { value: 'fashion' } });
    fireEvent.change(select(), { target: { value: '' } });

    expect(onChange.mock.calls).toEqual([['fashion'], ['']]);
  });

  it('shows no error, and marks nothing invalid, while the field is valid', () => {
    render(<PipelineSelect id="category" label="Category" value="" onChange={() => {}} options={OPTIONS} />);

    expect(screen.queryByRole('alert')).toBeNull();
    expect(select().hasAttribute('aria-invalid')).toBe(false);
    expect(select().hasAttribute('aria-describedby')).toBe(false);
  });

  it.each(['demo', 'dashboard'] as const)('shows its error under the select and ties it to it on the %s page', (variant) => {
    render(
      <PipelineSelect
        id="category"
        label="Category"
        value=""
        onChange={() => {}}
        options={OPTIONS}
        error={TOO_LONG}
        variant={variant}
      />
    );

    const error = screen.getByRole('alert');
    expect([error.id, error.textContent]).toEqual(['category-error', TOO_LONG]);
    expect(select().getAttribute('aria-invalid')).toBe('true');
    expect(select().getAttribute('aria-describedby')).toBe('category-error');
    expect(select().className).toContain('border-red-500');
    expect(select().compareDocumentPosition(error) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('is drawn like the inputs of its page, in the font of the text around it', () => {
    render(
      <>
        <PipelineSelect id="d" label="Demo" value="" onChange={() => {}} options={OPTIONS} variant="demo" />
        <PipelineSelect id="p" label="Dashboard" value="" onChange={() => {}} options={OPTIONS} />
        <PipelineField id="price" label="Price" value="1" onChange={() => {}} />
      </>
    );

    expect(screen.getByLabelText('Demo').className).toContain('bg-zinc-800');
    expect(screen.getByLabelText('Dashboard').className).toContain('bg-background');
    expect(screen.getByLabelText('Dashboard').className).not.toContain('font-mono');
    expect(screen.getByLabelText('Price').className).toContain('font-mono');
  });
});

describe('PipelineFieldError', () => {
  it('renders nothing without a message', () => {
    const { container } = render(<PipelineFieldError id="product-error" />);

    expect(container.innerHTML).toBe('');
  });

  it('renders nothing for an empty message', () => {
    const { container } = render(<PipelineFieldError id="product-error" message="" />);

    expect(container.innerHTML).toBe('');
  });

  it('announces a message under the id a control names', () => {
    render(<PipelineFieldError id="product-error" message="Enter a product ID." variant="demo" />);

    const error = screen.getByRole('alert');
    expect([error.id, error.textContent]).toEqual(['product-error', 'Enter a product ID.']);
  });
});

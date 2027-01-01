// frontend/components/features/alerts/__tests__/AlertConfigurationForm.test.tsx
//
// An alert for chosen products (2026-12-24). "Selected products only" had no state of its own: the
// two radios and the product checkboxes read the list of picked products. While it was empty, "All
// products" stayed chosen and every checkbox was disabled, so a first product could not be picked.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import type { AlertConfiguration } from '@/types/alert';

const { toast, useProducts } = vi.hoisted(() => ({ toast: { error: vi.fn() }, useProducts: vi.fn() }));
vi.mock('sonner', () => ({ toast }));
vi.mock('@/lib/hooks/use-products', () => ({ useProducts }));

const PRODUCTS = [
  { id: 'p1', name: 'Lamp', sku: 'L-1', current_price: 20 },
  { id: 'p2', name: 'Board', sku: null, current_price: 35 },
];

import { AlertConfigurationForm } from '../AlertConfigurationForm';

const FOR_THE_BOARD: AlertConfiguration = {
  id: 'config-1',
  user_id: 'user-1',
  name: 'Competitor moves',
  description: null,
  alert_type: 'competitor_price_change',
  is_active: true,
  product_ids: ['p2'],
  conditions: {},
  channels: ['in_app'],
  channel_settings: {},
  cooldown_minutes: 60,
  max_per_day: 10,
  created_at: '2026-12-01T09:00:00Z',
  updated_at: '2026-12-01T09:00:00Z',
  last_triggered_at: null,
};

const onSubmit = vi.fn();

function openForm(configuration: AlertConfiguration | null = null) {
  const { container } = render(
    <AlertConfigurationForm configuration={configuration} onSubmit={onSubmit} onCancel={vi.fn()} />
  );
  if (!configuration) {
    fireEvent.change(screen.getByPlaceholderText('e.g., Critical Sentiment Alerts'), {
      target: { value: 'Competitor moves' },
    });
  }
  return { save: () => fireEvent.submit(container.querySelector('form')!) };
}

const input = (label: string | RegExp) => screen.getByLabelText<HTMLInputElement>(label);
const allProducts = () => input('All products');
const selectedOnly = () => input('Selected products only');

beforeEach(() => {
  onSubmit.mockReset();
  toast.error.mockReset();
  useProducts.mockReset().mockReturnValue({ data: { items: PRODUCTS }, isLoading: false, isError: false });
});

describe('AlertConfigurationForm: the products of an alert', () => {
  it('is for all products by default', () => {
    const { save } = openForm();

    expect(allProducts().checked).toBe(true);
    expect(selectedOnly().checked).toBe(false);
    expect(input(/Lamp/).disabled).toBe(true);
    save();

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].product_ids).toBeUndefined();
  });

  it('lets the merchant pick a first product', () => {
    const { save } = openForm();

    fireEvent.click(selectedOnly());
    expect(selectedOnly().checked).toBe(true);
    expect(allProducts().checked).toBe(false);
    expect(input(/Lamp/).disabled).toBe(false);

    fireEvent.click(input(/Lamp/));
    expect(input(/Lamp/).checked).toBe(true);
    save();

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].product_ids).toEqual(['p1']);
  });

  it('does not save "Selected products only" without a product as an alert for all', () => {
    const { save } = openForm();
    fireEvent.click(selectedOnly());

    save();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText('Select at least one product')).toBeTruthy();

    fireEvent.click(allProducts());
    expect(screen.queryByText('Select at least one product')).toBeNull();
    save();
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it('opens a saved alert with its products, and stays on the choice when the last one is taken out', () => {
    const { save } = openForm(FOR_THE_BOARD);
    expect(selectedOnly().checked).toBe(true);
    expect(input(/Board/).checked).toBe(true);

    fireEvent.click(input(/Board/));
    expect(selectedOnly().checked).toBe(true);
    expect(input(/Lamp/).disabled).toBe(false);

    fireEvent.click(input(/Lamp/));
    save();
    expect(onSubmit.mock.calls[0][0].product_ids).toEqual(['p1']);
  });

  // It listed the 100 newest products, and nothing said that there were more (BUG-658).
  it('offers every product of the merchant', () => {
    openForm();

    expect(useProducts).toHaveBeenCalledWith('all');
  });

  it('does not take a list that could not be loaded for an empty store', () => {
    const refetch = vi.fn();
    useProducts.mockReturnValue({ data: undefined, isLoading: false, isError: true, refetch });
    openForm(FOR_THE_BOARD);

    expect(screen.getByRole('alert').textContent).toBe('Your products could not be loaded. Try again');
    expect(screen.queryByText('No products found')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledOnce();
  });

  it('goes back to all products', () => {
    const { save } = openForm(FOR_THE_BOARD);

    fireEvent.click(allProducts());
    expect(input(/Board/).checked).toBe(false);
    expect(input(/Board/).disabled).toBe(true);
    save();

    expect(onSubmit.mock.calls[0][0].product_ids).toBeNull();
  });
});

const save = (configuration: AlertConfiguration | null, change: () => void) => {
  const form = openForm(configuration);
  change();
  form.save();
  return onSubmit.mock.calls[0]?.[0];
};
const type = (label: string | RegExp, value: string) => fireEvent.change(input(label), { target: { value } });
const chooseType = (value: string) => fireEvent.change(input('Alert Type *'), { target: { value } });

describe('AlertConfigurationForm: the thresholds of an alert (BUG-919)', () => {
  it('asks for an amount when the alert is about prices', () => {
    const data = save(null, () => {
      chooseType('competitor_price_change');
      const amount = input('Smallest Change (amount)');
      expect([amount.min, amount.max]).toEqual(['0', '']);
      type('Smallest Change (amount)', '5');
      type('Smallest Change (%)', '2.5');
    });

    expect(data).toMatchObject({
      alert_type: 'competitor_price_change',
      conditions: { threshold_value: 5, threshold_percent: 2.5 },
    });
  });

  it('asks for a number of mentions, and for a level of sentiment', () => {
    openForm();
    const level = input('Sentiment Level');
    expect([level.min, level.max]).toEqual(['-1', '1']);

    chooseType('volume_surge');
    const mentions = input('Smallest Number of Mentions');
    expect([mentions.min, mentions.max, mentions.step]).toEqual(['0', '', '1']);
  });

  it('sends no threshold that was typed for another type', () => {
    const data = save(null, () => {
      type('Sentiment Level', '-0.3');
      chooseType('price_recommendation');
    });

    expect(data.alert_type).toBe('price_recommendation');
    expect(data.conditions).toBeUndefined();
  });
});

describe('AlertConfigurationForm: what an edit cannot change', () => {
  it('says that the type stays', () => {
    openForm(FOR_THE_BOARD);

    expect(input('Alert Type *').disabled).toBe(true);
    expect(screen.getByText(/The type cannot be changed/)).toBeTruthy();
  });

  it('leaves a setting that has no field here as it is', () => {
    const saved = {
      ...FOR_THE_BOARD,
      channels: ['webhook'],
      channel_settings: { webhook_url: 'https://example.com/old', webhook_secret: 'made-up' },
    } as AlertConfiguration;
    const data = save(saved, () =>
      fireEvent.change(screen.getByPlaceholderText('https://your-server.com/webhook'), {
        target: { value: 'https://example.com/new' },
      })
    );

    expect(data.channel_settings).toEqual({ webhook_url: 'https://example.com/new', webhook_secret: 'made-up' });
  });
});

it('says beside the field why a cooldown is refused', () => {
  expect(save(FOR_THE_BOARD, () => type('Cooldown (minutes)', '20000'))).toBeUndefined();
  expect(screen.getByText('Must be between 1 and 10080 minutes (a week)')).toBeTruthy();
});

// Since 2026-12-30. The form counted a deleted product, showed no box for it and saved it again.
describe('AlertConfigurationForm: products that were deleted', () => {
  const FOR_A_DELETED_ONE = { ...FOR_THE_BOARD, product_ids: ['gone', 'p2'] };

  it('leaves them out', () => {
    expect(save(FOR_A_DELETED_ONE, () => expect(screen.getByText('1 product selected')).toBeTruthy()).product_ids)
      .toEqual(['p2']);
  });

  it('keeps them while the list of products is not known', () => {
    useProducts.mockReturnValue({ data: { items: PRODUCTS }, isLoading: false, isError: true });
    expect(save(FOR_A_DELETED_ONE, () => type('Max Per Day', '5'))).toEqual({ max_per_day: 5 });
  });

  it.each([
    ['none of its products exists', ['gone']],
    ['the backend took the last one out', []],
  ])('says so when %s, and does not take it for an alert on every product', (_case, product_ids) => {
    const { save } = openForm({ ...FOR_THE_BOARD, is_active: false, product_ids });
    expect(selectedOnly().checked).toBe(true);
    expect(screen.getByText(/The products of this alert were deleted/)).toBeTruthy();

    save();
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.click(allProducts());
    expect(screen.queryByText(/The products of this alert were deleted/)).toBeNull();
    save();
    expect(onSubmit.mock.calls).toEqual([[{ product_ids: null }]]);
  });
});

describe('AlertConfigurationForm: the address of a Slack webhook', () => {
  const FOR_SLACK = { ...FOR_THE_BOARD, channels: ['in_app', 'slack'], channel_settings: {} } as AlertConfiguration;
  const withAddress = (address: string) =>
    save(FOR_SLACK, () =>
      fireEvent.change(screen.getByPlaceholderText('https://hooks.slack.com/services/...'), { target: { value: address } })
    );

  it('refuses one that Slack never takes, beside the field', () => {
    expect(withAddress('https://team.slack.com/archives/C0123')).toBeUndefined();
    expect(screen.getByText(/This is not a Slack webhook/)).toBeTruthy();
  });

  it('takes a webhook', () => {
    const slack_webhook_url = 'https://hooks.slack.com/services/T0/B0/made-up';
    expect(withAddress(slack_webhook_url)).toEqual({ channel_settings: { slack_webhook_url } });
  });
});

it('sends the fields of a save that failed again, also where the old value is back', () => {
  const { save } = openForm(FOR_THE_BOARD);
  type('Max Per Day', '5');
  save(); // its answer was lost: it can be stored
  type('Max Per Day', '10');
  save();
  expect(onSubmit.mock.calls).toEqual([[{ max_per_day: 5 }], [{ max_per_day: 10 }]]);
});

it('says what the pause and the daily limit do with a change, for the alerts that are sent today', () => {
  openForm(FOR_THE_BOARD);
  expect(screen.getByText('What changes in between comes with the next alert.')).toBeTruthy();
});

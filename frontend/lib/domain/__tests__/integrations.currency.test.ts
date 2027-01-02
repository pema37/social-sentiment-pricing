// frontend/lib/domain/__tests__/integrations.currency.test.ts
//
// BUG-687: the currency of a price that belongs to no store yet (a new product, a CSV file, a rule).

import { describe, it, expect } from 'vitest';
import { currencyOfStores } from '@/lib/domain/integrations';
import type { IntegrationStatus } from '@/types/integration';

const store = (currency?: string | null, status: IntegrationStatus = 'active') => ({ currency, status });

describe('currencyOfStores', () => {
  it.each([
    ['one store', [store('EUR')], 'EUR'],
    ['two stores that sell in the same', [store('EUR'), store('EUR', 'paused')], 'EUR'],
    ['a store that has not said its own yet', [store('EUR', 'error'), store(null), store()], 'EUR'],
    ['a disconnected store', [store('EUR'), store('CAD', 'disconnected')], 'EUR'],
    ['stores that sell in different ones', [store('EUR'), store('CAD')], null],
    ['disconnected stores only', [store('EUR', 'disconnected')], null],
    ['no store', [], null],
  ])('with %s', (_name, stores, currency) => {
    expect(currencyOfStores(stores)).toBe(currency);
  });
});

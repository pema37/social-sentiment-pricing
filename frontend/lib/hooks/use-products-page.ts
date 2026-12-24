// frontend/lib/hooks/use-products-page.ts

'use client';

import { useEffect, useState } from 'react';
import { useProducts } from '@/lib/hooks/use-products';
import { pageIndexDecision } from '@/lib/domain/pagination';
import type { PaginatedProducts, ProductPlatformFilter, ProductSortField } from '@/types';

/** The store filter as the page has it. */
export type ProductPlatformChoice = ProductPlatformFilter | 'all';

/** The order of the list: a column, and its direction. */
export interface ProductSort {
  field: ProductSortField;
  order: 'asc' | 'desc';
}

/** The products list: its search, store filter and order, the page shown, and the answer for it. */
export interface ProductsPageState {
  /** The page shown, from 1. */
  page: number;
  pageSize: number;
  setPage: (page: number) => void;
  /** What is typed in the search field; the API is asked once the merchant stops typing. */
  search: string;
  setSearch: (search: string) => void;
  platform: ProductPlatformChoice;
  /** Changes the store filter, back to the first page. */
  setPlatform: (platform: ProductPlatformChoice) => void;
  sort: ProductSort;
  /** Orders by the column, ascending; the column it is ordered by already turns round. Back to the first page. */
  toggleSort: (field: ProductSortField) => void;
  /** The answer for what is asked; the one before it while it loads (isUpdating). */
  data: PaginatedProducts | undefined;
  /** Nothing to show yet. */
  isLoading: boolean;
  /** `data` is the answer for what was asked before. */
  isUpdating: boolean;
  error: Error | null;
  refetch: () => void;
}

/** How long the search field rests before the API is asked. */
const SEARCH_REST_MS = 300;

/**
 * The state of the products page (app/(dashboard)/products/page.tsx arranges what it shows).
 *
 * BUG-966 (2026-12-23): the store filter and the order were applied in the browser, to the 20
 * products of the page the API had sent. With more products the filter showed the matches of that
 * page only, sometimes none, with the page count of all products, and "sorted by name" ordered
 * the 20 newest. The API is asked for both, so they hold for the whole list.
 *
 * Deleting the last products of the last page empties it: the page then goes to the new last page,
 * by the rules of the alerts inbox (pageIndexDecision; see useAlertsPage).
 */
export function useProductsPage(pageSize = 20): ProductsPageState {
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState('');
  const [restedSearch, setRestedSearch] = useState('');
  const [platform, setPlatform] = useState<ProductPlatformChoice>('all');
  const [sort, setSort] = useState<ProductSort>({ field: 'name', order: 'asc' });

  // Nothing to wait for while the field holds what was asked for: a timer started when the page
  // opens would send a merchant who already went to page 2 back to the first one.
  useEffect(() => {
    if (search === restedSearch) return;
    const timer = setTimeout(() => {
      setRestedSearch(search);
      setPage(1);
    }, SEARCH_REST_MS);
    return () => clearTimeout(timer);
  }, [search, restedSearch]);

  const query = useProducts(
    {
      page,
      page_size: pageSize,
      search: restedSearch || undefined,
      platform: platform === 'all' ? undefined : platform,
      sort_by: sort.field,
      sort_order: sort.order,
    },
    { keepPrevious: true }
  );
  const { data, isPlaceholderData, isFetchedAfterMount, isFetching, isError, refetch } = query;

  // An answer for other parameters says nothing about this page.
  const decision =
    data && !isPlaceholderData ? pageIndexDecision(page - 1, data.total_pages, isFetchedAfterMount && !isError) : null;
  if (decision?.action === 'move') {
    setPage(decision.page + 1);
  }

  // Only a cached answer says the page is gone: ask again, and wait for that answer.
  const mustConfirm = decision?.action === 'confirm';
  useEffect(() => {
    if (mustConfirm && !isFetching && !isError) {
      void refetch();
    }
  }, [mustConfirm, isFetching, isError, refetch]);

  return {
    page,
    pageSize,
    setPage,
    search,
    setSearch,
    platform,
    setPlatform: (choice) => {
      setPlatform(choice);
      setPage(1);
    },
    sort,
    toggleSort: (field) => {
      setSort((current) =>
        current.field === field
          ? { field, order: current.order === 'asc' ? 'desc' : 'asc' }
          : { field, order: 'asc' }
      );
      setPage(1);
    },
    data: mustConfirm ? undefined : data,
    isLoading: query.isLoading || (mustConfirm && !isError),
    isUpdating: isPlaceholderData,
    error: query.error,
    refetch: () => void refetch(),
  };
}

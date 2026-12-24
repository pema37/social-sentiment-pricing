// components/features/products/ProductsFilterBar.tsx
'use client';

import { Filter, Search } from 'lucide-react';
import { Card } from '@/components/ui/Card';
import { Input } from '@/components/ui/Input';
import type { ProductPlatformChoice, ProductSort } from '@/lib/hooks/use-products-page';

interface ProductsFilterBarProps {
  search: string;
  onSearch: (search: string) => void;
  platform: ProductPlatformChoice;
  onPlatform: (platform: ProductPlatformChoice) => void;
  sort: ProductSort;
}

/** The products list's search and store filter, and what it is ordered by. */
export function ProductsFilterBar({ search, onSearch, platform, onPlatform, sort }: ProductsFilterBarProps) {
  return (
    <Card className="p-4">
      <div className="flex items-center gap-4">
        <div className="relative flex-1">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-5 h-5 text-gray-400" />
          <Input
            placeholder="Search products..."
            value={search}
            onChange={(e) => onSearch(e.target.value)}
            className="pl-10"
          />
        </div>
        <div className="flex items-center gap-1">
          <Filter className="w-4 h-4 text-gray-400" />
          <select
            aria-label="Filter by platform"
            value={platform}
            onChange={(e) => onPlatform(e.target.value as ProductPlatformChoice)}
            className="text-sm border border-gray-200 rounded-md px-2 py-1.5 text-gray-700 bg-white focus:outline-none focus:ring-2 focus:ring-blue-500"
          >
            <option value="all">All Platforms</option>
            <option value="shopify">Shopify</option>
            <option value="woocommerce">WooCommerce</option>
            <option value="unlinked">Unlinked</option>
          </select>
        </div>
        <div className="text-sm text-gray-500 flex items-center gap-1">
          <span>Sorted by:</span>
          <span className="font-medium text-gray-700 capitalize">
            {sort.field === 'current_price' ? 'SSP Price' : sort.field.replace('_', ' ')}
          </span>
          <span className="text-gray-400">({sort.order === 'asc' ? '↑' : '↓'})</span>
        </div>
      </div>
    </Card>
  );
}

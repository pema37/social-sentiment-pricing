'use client';

// app/(dashboard)/products/page.tsx
import { useState } from 'react';
import Link from 'next/link';
import { Plus, Upload } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Pagination } from '@/components/ui/Pagination';
import {
  ProductsFilterBar,
  ProductsTable,
  PriceSuggestionModal,
  DeleteProductModal,
  ImportCSVModal,
} from '@/components/features/products';
import { productsEmptyMessage } from '@/lib/domain/products';
import type { Product } from '@/lib/hooks/use-products';
import { useProductsPage } from '@/lib/hooks/use-products-page';

export default function ProductsPage() {
  // The search, the store filter, the order and the page shown; the API applies them to the whole list
  const list = useProductsPage();

  const [suggestionProduct, setSuggestionProduct] = useState<Product | null>(null);
  const [deleteProduct, setDeleteProduct] = useState<Product | null>(null);
  const [showImportModal, setShowImportModal] = useState(false);

  return (
    <div className="space-y-6">
      {/* Header - Responsive */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Products</h1>
          <p className="text-gray-500 mt-1">Manage your products and pricing</p>
        </div>
        <div className="flex gap-2">
          <Button variant="secondary" onClick={() => setShowImportModal(true)} className="flex-1 sm:flex-none">
            <Upload className="w-4 h-4 sm:mr-2" />
            <span className="hidden sm:inline">Import CSV</span>
          </Button>
          <Link href="/products/new" className="flex-1 sm:flex-none">
            <Button className="w-full">
              <Plus className="w-4 h-4 sm:mr-2" />
              <span className="hidden sm:inline">Add Product</span>
            </Button>
          </Link>
        </div>
      </div>

      <ProductsFilterBar
        search={list.search}
        onSearch={list.setSearch}
        platform={list.platform}
        onPlatform={list.setPlatform}
        sort={list.sort}
      />

      <div aria-busy={list.isUpdating} className={list.isUpdating ? 'opacity-60 transition-opacity' : undefined}>
        <ProductsTable
          products={list.data?.items ?? []}
          isLoading={list.isLoading}
          error={list.error}
          emptyMessage={productsEmptyMessage(list.search, list.platform)}
          onPriceSuggestion={setSuggestionProduct}
          onDelete={setDeleteProduct}
          onRetry={list.refetch}
          sortConfig={list.sort}
          onSort={list.toggleSort}
        />
      </div>

      {list.data && (
        <Pagination
          page={list.page}
          totalPages={list.data.total_pages ?? 1}
          total={list.data.total}
          pageSize={list.pageSize}
          onPageChange={list.setPage}
        />
      )}

      {suggestionProduct && (
        <PriceSuggestionModal product={suggestionProduct} onClose={() => setSuggestionProduct(null)} />
      )}
      {deleteProduct && (
        <DeleteProductModal
          productId={deleteProduct.id}
          productName={deleteProduct.name}
          isOpen={true}
          onClose={() => setDeleteProduct(null)}
          onSuccess={() => setDeleteProduct(null)}
        />
      )}
      {showImportModal && (
        <ImportCSVModal
          isOpen={showImportModal}
          onClose={() => setShowImportModal(false)}
          onSuccess={() => {
            setShowImportModal(false);
            list.refetch();
          }}
        />
      )}
    </div>
  );
}

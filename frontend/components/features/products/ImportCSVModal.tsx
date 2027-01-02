'use client';

// components/features/products/ImportCSVModal.tsx
import { useState, useCallback, useRef } from 'react';
import { Upload, X, FileText, AlertCircle, CheckCircle2, Info } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { useStoresCurrency } from '@/lib/hooks/use-integrations';
import { useImportProducts } from '@/lib/hooks/use-products';
import { decodeCsv, readProductFile, type ProductFile } from '@/lib/domain/product-csv';
import { formatCurrency } from '@/lib/utils';

// ─────────────────────────────────────────────────────────────────────────────
// Types
// ─────────────────────────────────────────────────────────────────────────────

interface ImportCSVModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: () => void;
}

// ─────────────────────────────────────────────────────────────────────────────
// Component
// ─────────────────────────────────────────────────────────────────────────────

export function ImportCSVModal({ isOpen, onClose, onSuccess }: ImportCSVModalProps) {
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<ProductFile | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);
  const [isDragging, setIsDragging] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  
  const importProducts = useImportProducts();
  const currency = useStoresCurrency();

  const processFile = useCallback(async (selectedFile: File) => {
    // By its name: Windows gives a .csv file the type of Excel.
    if (!selectedFile.name.toLowerCase().endsWith('.csv')) {
      setFileError(`"${selectedFile.name}" is not a CSV file. Save your list as CSV and choose that file.`);
      return;
    }
    try {
      const text = decodeCsv(await selectedFile.arrayBuffer());
      setFile(selectedFile);
      setPreview(readProductFile(text));
      setFileError(null);
    } catch {
      setFileError(`"${selectedFile.name}" could not be read. Try again.`);
    }
  }, []);

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    const selectedFile = e.target.files?.[0];
    if (selectedFile) processFile(selectedFile);
    e.target.value = ''; // the same file can be chosen again
  };

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);

    const droppedFile = e.dataTransfer.files[0];
    if (droppedFile) processFile(droppedFile);
  }, [processFile]);

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(true);
  };

  const handleDragLeave = () => {
    setIsDragging(false);
  };

  const handleBrowseClick = () => {
    fileInputRef.current?.click();
  };

  const handleImport = () => {
    if (!preview || preview.products.length === 0) return;
    
    importProducts.mutate(
      { products: preview.products },
      {
        onSuccess: (result) => {
          // FIX BUG-001: Only trigger parent refresh if products were actually created
          if (result.created > 0) {
            onSuccess();
          }
        },
      }
    );
  };

  const handleReset = () => {
    setFile(null);
    setPreview(null);
    setFileError(null);
    importProducts.reset();
  };

  if (!isOpen) return null;

  // FIX BUG-001: Determine if the import "succeeded" but created nothing
  const importDone = importProducts.isSuccess;
  const createdCount = importProducts.data?.created ?? 0;
  const skippedCount = importProducts.data?.skipped ?? 0;
  const failedCount = importProducts.data?.failed ?? 0;
  const hasRealSuccess = importDone && createdCount > 0;
  const hasZeroCreated = importDone && createdCount === 0;
  const hasCosts = preview?.products.some((product) => product.cost !== undefined) ?? false;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center">
      {/* Backdrop */}
      <div className="absolute inset-0 bg-black/50" onClick={onClose} />
      
      {/* Modal */}
      <div className="relative bg-white rounded-lg shadow-xl max-w-2xl w-full mx-4 max-h-[90vh] overflow-hidden flex flex-col">
        {/* Header */}
        <div className="flex items-center justify-between p-4 border-b">
          <h2 className="text-lg font-semibold text-gray-900">Import Products from CSV</h2>
          <button
            type="button"
            onClick={onClose}
            className="p-1 hover:bg-gray-100 rounded-full transition-colors"
          >
            <X className="w-5 h-5 text-gray-500" />
          </button>
        </div>

        {/* Content */}
        <div className="p-4 overflow-y-auto flex-1">

          {/* ═══════════════════════════════════════════════════════════════ */}
          {/* FIX BUG-001: Separate success vs zero-created states          */}
          {/* ═══════════════════════════════════════════════════════════════ */}

          {/* Success State — products were actually created */}
          {hasRealSuccess && (
            <div className="text-center py-8">
              <CheckCircle2 className="w-16 h-16 text-green-500 mx-auto mb-4" />
              <h3 className="text-lg font-medium text-gray-900 mb-2">Import Complete!</h3>
              <p className="text-gray-600 mb-1">
                Successfully imported {createdCount} product{createdCount !== 1 ? 's' : ''}.
              </p>
              {skippedCount > 0 && (
                <p className="text-amber-600 text-sm mb-1">
                  {skippedCount} skipped — SKU{skippedCount !== 1 ? 's' : ''} already exist in your catalog.
                </p>
              )}
              {failedCount > 0 && (
                <p className="text-red-600 text-sm mb-1">
                  {failedCount} failed to import.
                </p>
              )}
              {/* Show individual errors if any */}
              {(importProducts.data?.errors?.length ?? 0) > 0 && (
                <div className="mt-3 text-left bg-red-50 rounded-lg p-3 max-h-32 overflow-y-auto">
                  <ul className="text-sm text-red-700 space-y-0.5">
                    {importProducts.data!.errors.slice(0, 5).map((err, i) => (
                      <li key={i}>{err}</li>
                    ))}
                  </ul>
                </div>
              )}
              <div className="flex gap-2 justify-center mt-4">
                <Button variant="secondary" onClick={handleReset}>
                  Import More
                </Button>
                <Button onClick={onClose}>
                  Done
                </Button>
              </div>
            </div>
          )}

          {/* Zero Created State — import ran but nothing was added */}
          {hasZeroCreated && (
            <div className="text-center py-8">
              <AlertCircle className="w-16 h-16 text-amber-500 mx-auto mb-4" />
              <h3 className="text-lg font-medium text-gray-900 mb-2">No New Products Imported</h3>
              {skippedCount > 0 ? (
                <p className="text-amber-600 mb-1">
                  {skippedCount} product{skippedCount !== 1 ? 's' : ''} skipped — SKU{skippedCount !== 1 ? 's' : ''} already exist in your catalog.
                </p>
              ) : failedCount > 0 ? (
                <p className="text-red-600 mb-1">
                  {failedCount} product{failedCount !== 1 ? 's' : ''} failed to import.
                </p>
              ) : (
                <p className="text-gray-600 mb-1">
                  No products were added. The file may be empty or all rows were invalid.
                </p>
              )}
              {/* Show individual errors if any */}
              {(importProducts.data?.errors?.length ?? 0) > 0 && (
                <div className="mt-3 text-left bg-red-50 rounded-lg p-3 max-h-32 overflow-y-auto">
                  <ul className="text-sm text-red-700 space-y-0.5">
                    {importProducts.data!.errors.slice(0, 5).map((err, i) => (
                      <li key={i}>{err}</li>
                    ))}
                  </ul>
                </div>
              )}
              <p className="text-gray-500 text-sm mt-3">
                To update existing products, re-import with different SKUs or edit them from the Products page.
              </p>
              <div className="flex gap-2 justify-center mt-4">
                <Button variant="secondary" onClick={handleReset}>
                  Try Again
                </Button>
                <Button onClick={onClose}>
                  Done
                </Button>
              </div>
            </div>
          )}

          {/* Upload State */}
          {!importDone && !preview && (
            <div
              className={`border-2 border-dashed rounded-lg p-8 text-center transition-colors ${
                isDragging
                  ? 'border-blue-500 bg-blue-50'
                  : 'border-gray-300 hover:border-gray-400'
              }`}
              onDrop={handleDrop}
              onDragOver={handleDragOver}
              onDragLeave={handleDragLeave}
            >
              <Upload className="w-12 h-12 text-gray-400 mx-auto mb-4" />
              <p className="text-gray-600 mb-2">
                Drag and drop your CSV file here, or
              </p>
              <input
                ref={fileInputRef}
                type="file"
                accept=".csv"
                onChange={handleFileSelect}
                className="hidden"
              />
              <Button variant="secondary" onClick={handleBrowseClick}>
                Browse Files
              </Button>
              {fileError && (
                <p role="alert" className="mt-3 text-sm text-red-600">{fileError}</p>
              )}
              
              <div className="mt-6 text-left bg-gray-50 rounded-lg p-4">
                <p className="text-sm font-medium text-gray-700 mb-2">
                  Supported columns:
                </p>
                <p className="text-xs text-gray-500">
                  name, sku, price/regular_price, cost, description, category, image_url
                </p>
                <p className="text-xs text-gray-500 mt-2">
                  Compatible with WooCommerce and Shopify CSV exports.
                </p>
              </div>
            </div>
          )}

          {/* Preview State */}
          {!importDone && preview && (
            <div className="space-y-4">
              {/* File Info */}
              <div className="flex items-center gap-3 p-3 bg-gray-50 rounded-lg">
                <FileText className="w-8 h-8 text-gray-400" />
                <div className="flex-1 min-w-0">
                  <p className="font-medium text-gray-900 truncate">{file?.name}</p>
                  <p className="text-sm text-gray-500">
                    {preview.products.length} product{preview.products.length !== 1 ? 's' : ''} ready to import
                  </p>
                </div>
                <Button variant="ghost" size="sm" onClick={handleReset}>
                  Change
                </Button>
              </div>

              {/* ═══════════════════════════════════════════════════════════ */}
              {/* FIX BUG-007: Show unmapped columns warning                */}
              {/* ═══════════════════════════════════════════════════════════ */}
              {preview.ignoredColumns.length > 0 && (
                <div className="bg-blue-50 border border-blue-200 rounded-lg p-3">
                  <div className="flex items-start gap-2">
                    <Info className="w-5 h-5 text-blue-500 shrink-0 mt-0.5" />
                    <div>
                      <p className="font-medium text-blue-800">
                        {preview.ignoredColumns.length} column{preview.ignoredColumns.length !== 1 ? 's' : ''} will be ignored
                      </p>
                      <p className="text-sm text-blue-700 mt-1">
                        {preview.ignoredColumns.join(', ')}
                      </p>
                      <p className="text-xs text-blue-600 mt-1">
                        These columns don&apos;t match any supported product fields and will not be imported.
                      </p>
                    </div>
                  </div>
                </div>
              )}

              {/* About the file as a whole */}
              {preview.notes.length > 0 && (
                <div className="bg-amber-50 border border-amber-200 rounded-lg p-3">
                  <div className="flex items-start gap-2">
                    <Info className="w-5 h-5 text-amber-500 shrink-0 mt-0.5" />
                    <ul className="text-sm text-amber-800 space-y-1">
                      {preview.notes.map((note) => (
                        <li key={note}>{note}</li>
                      ))}
                    </ul>
                  </div>
                </div>
              )}

              {/* Row Errors */}
              {preview.errors.length > 0 && (
                <div className="bg-amber-50 border border-amber-200 rounded-lg p-3">
                  <div className="flex items-start gap-2">
                    <AlertCircle className="w-5 h-5 text-amber-500 shrink-0 mt-0.5" />
                    <div>
                      <p className="font-medium text-amber-800">
                        {preview.errors.length} row{preview.errors.length !== 1 ? 's' : ''} skipped
                      </p>
                      <ul className="text-sm text-amber-700 mt-1 space-y-0.5">
                        {preview.errors.slice(0, 3).map((error, i) => (
                          <li key={i}>{error}</li>
                        ))}
                        {preview.errors.length > 3 && (
                          <li>...and {preview.errors.length - 3} more</li>
                        )}
                      </ul>
                    </div>
                  </div>
                </div>
              )}

              {/* Preview Table */}
              <div>
                <p className="text-sm font-medium text-gray-700 mb-2">Preview</p>
                <div className="border rounded-lg overflow-hidden">
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead className="bg-gray-50 border-b">
                        <tr>
                          <th className="px-3 py-2 text-left font-medium text-gray-700">Name</th>
                          <th className="px-3 py-2 text-left font-medium text-gray-700">SKU</th>
                          <th className="px-3 py-2 text-left font-medium text-gray-700">Price</th>
                          {hasCosts && <th className="px-3 py-2 text-left font-medium text-gray-700">Cost</th>}
                          <th className="px-3 py-2 text-left font-medium text-gray-700">Category</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y">
                        {preview.products.slice(0, 5).map((product, i) => (
                          <tr key={i}>
                            <td className="px-3 py-2 text-gray-900">{product.name}</td>
                            <td className="px-3 py-2 text-gray-500">{product.sku || '-'}</td>
                            <td className="px-3 py-2 text-gray-900">{formatCurrency(product.base_price, currency)}</td>
                            {hasCosts && (
                              <td className="px-3 py-2 text-gray-500">
                                {product.cost === undefined ? '-' : formatCurrency(product.cost, currency)}
                              </td>
                            )}
                            <td className="px-3 py-2 text-gray-500">{product.category || '-'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {preview.products.length > 5 && (
                    <div className="px-3 py-2 bg-gray-50 text-sm text-gray-500 text-center border-t">
                      ...and {preview.products.length - 5} more products
                    </div>
                  )}
                </div>
              </div>
            </div>
          )}
        </div>

        {/* Footer */}
        {!importDone && preview && preview.products.length > 0 && (
          <div className="flex justify-end gap-2 p-4 border-t bg-gray-50">
            <Button variant="secondary" onClick={onClose}>
              Cancel
            </Button>
            <Button
              onClick={handleImport}
              isLoading={importProducts.isPending}
              disabled={importProducts.isPending}
            >
              Import {preview.products.length} Product{preview.products.length !== 1 ? 's' : ''}
            </Button>
          </div>
        )}
      </div>
    </div>
  );
}

export default ImportCSVModal;




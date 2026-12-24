"use client";

// frontend/components/features/competitors/launches/LaunchImagePicker.tsx

import { useEffect, useId, useRef, useState } from "react";
import Image from "next/image";

interface LaunchImagePickerProps {
  /** The chosen screenshot, or null. */
  image: File | null;
  /** Shows the preview: false while the file is one the route would refuse. */
  showPreview: boolean;
  disabled: boolean;
  onChange: (image: File | null) => void;
}

/** The optional competitor screenshot, with a preview and a button to remove it. */
export function LaunchImagePicker({ image, showPreview, disabled, onChange }: LaunchImagePickerProps) {
  const inputId = useId();
  const inputRef = useRef<HTMLInputElement | null>(null);
  // The preview, with the file it was read from: one read for another file is not shown.
  const [read, setRead] = useState<{ file: File; url: string } | null>(null);
  const preview = image && showPreview && read?.file === image ? read.url : null;

  useEffect(() => {
    if (!image || !showPreview) return;
    let current = true;
    const reader = new FileReader();
    reader.onloadend = () => {
      if (current && typeof reader.result === "string") setRead({ file: image, url: reader.result });
    };
    reader.readAsDataURL(image);
    return () => {
      current = false;
      reader.abort();
    };
  }, [image, showPreview]);

  const clear = () => {
    onChange(null);
    if (inputRef.current) inputRef.current.value = "";
  };

  return (
    <div className="mb-4">
      <label htmlFor={inputId} className="block text-sm font-medium mb-2">
        Product Screenshot <span className="text-muted-foreground font-normal">(optional)</span>
      </label>
      <div className="flex gap-4 items-start">
        <div className="flex-1">
          <input
            id={inputId}
            ref={inputRef}
            type="file"
            accept="image/png,image/jpeg,image/webp,image/gif"
            onChange={(e) => onChange(e.target.files?.[0] ?? null)}
            className="w-full rounded-lg border bg-background px-4 py-2 text-sm text-muted-foreground disabled:opacity-50"
            disabled={disabled}
          />
        </div>
        {image && (
          <div className="relative h-20 w-20 shrink-0">
            {preview && (
              <Image src={preview} alt="Screenshot preview" fill className="object-cover rounded border" unoptimized />
            )}
            <button
              type="button"
              onClick={clear}
              aria-label="Remove screenshot"
              className="absolute -top-2 -right-2 bg-destructive hover:bg-destructive/90 rounded-full w-5 h-5 text-xs text-white z-10 transition-colors"
              disabled={disabled}
            >
              ✕
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

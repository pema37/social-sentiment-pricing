// frontend/components/features/products/__tests__/GenerateDescriptionModal.test.tsx

/**
 * What the dialog takes over of the generated texts (BUG-737): the description, nothing else. "Apply All" also
 * put search phrases in the place of the product's keywords, which are what Reddit is searched for, and called
 * the SEO texts applied, for which a product has no field. All of it before anything was saved.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { GenerateDescriptionModal } from '@/components/features/products/GenerateDescriptionModal';

const API = 'http://localhost:8000';

const TEXTS = {
  description: 'A mug for every morning.',
  seo_title: 'Blue Mug for Coffee',
  meta_description: 'Buy the Blue Mug today.',
  suggested_keywords: ['buy blue mug online', 'best coffee mug'],
};

type Apply = (description: string) => void | Promise<unknown>;

const button = (name: string | RegExp) => screen.getByRole<HTMLButtonElement>('button', { name });

async function generate(onApply: Apply) {
  render(<GenerateDescriptionModal isOpen onClose={vi.fn()} productId="p-1" productName="Blue Mug" onApply={onApply} />);
  fireEvent.click(button('Generate'));
  await screen.findByText(TEXTS.description);
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  server.use(http.post(`${API}/api/v1/products/p-1/generate-description`, () => HttpResponse.json(TEXTS)));
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe('GenerateDescriptionModal', () => {
  it('hands over the description and nothing else, and calls it applied only once it is saved', async () => {
    let saved: (product: unknown) => void = () => undefined;
    const onApply = vi.fn<Apply>(() => new Promise((resolve) => { saved = resolve; }));
    await generate(onApply);

    fireEvent.click(button('Apply Description'));
    expect(button('Applying...').disabled).toBe(true);
    expect(screen.queryByText('Applied')).toBeNull();

    saved({});
    expect((await screen.findByRole<HTMLButtonElement>('button', { name: 'Description Applied' })).disabled).toBe(true);
    expect(screen.getAllByText('Applied')).toHaveLength(1); // beside the description, not beside the other texts
    expect(onApply.mock.calls).toEqual([[TEXTS.description]]);
  });

  it('offers the description again when it was not saved', async () => {
    const onApply = vi.fn<Apply>().mockRejectedValueOnce(new Error('503')).mockResolvedValueOnce({});
    await generate(onApply);

    fireEvent.click(button('Apply Description'));
    await waitFor(() => expect(button('Apply Description').disabled).toBe(false));
    expect(screen.queryByText('Applied')).toBeNull();

    fireEvent.click(button('Apply Description'));
    expect(await screen.findByRole('button', { name: 'Description Applied' })).toBeTruthy();
  });

  it('says that a form which saves later has it, and not that it is applied', async () => {
    render(
      <GenerateDescriptionModal isOpen onClose={vi.fn()} productId="p-1" productName="Blue Mug" onApply={vi.fn()} savesLater />
    );
    fireEvent.click(button('Generate'));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply Description' }));

    expect((await screen.findByRole<HTMLButtonElement>('button', { name: 'Put into the Form' })).disabled).toBe(true);
    expect(screen.getByText('In the form, not saved yet')).toBeTruthy();
    expect(screen.queryByText(/Applied/)).toBeNull();
  });

  it('only copies the other texts, and says why', async () => {
    const writeText = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined);
    await generate(vi.fn());

    expect(screen.getAllByRole('button', { name: /apply/i })).toHaveLength(1); // the description's
    expect(screen.getByText(/ActualPrice does not save them, and this product's own\s+keywords stay as they are/)).toBeTruthy();
    const copies = screen.getAllByRole('button', { name: 'Copy' });
    expect(copies).toHaveLength(4);
    fireEvent.click(copies[3]);

    expect(await screen.findByRole('button', { name: 'Copied!' })).toBeTruthy();
    expect(writeText.mock.calls).toEqual([['buy blue mug online, best coffee mug']]);
  });

  it('can apply the next text after one was applied', async () => {
    await generate(vi.fn());
    fireEvent.click(button('Apply Description'));
    await screen.findByRole('button', { name: 'Description Applied' });

    fireEvent.click(button('Regenerate'));
    fireEvent.click(button('Generate'));

    expect((await screen.findByRole<HTMLButtonElement>('button', { name: 'Apply Description' })).disabled).toBe(false);
  });
});

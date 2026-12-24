// frontend/lib/api/__tests__/all-pages.test.ts
//
// BUG-658 (2026-12-23): a select listed the first page of a merchant's products, and the rest could
// not be chosen.

import { describe, it, expect } from 'vitest';
import { allPages } from '../all-pages';

const PAGE_SIZE = 100;

const row = (number: number) => ({ id: String(number) });
const rows = (first: number, last: number) => Array.from({ length: last - first + 1 }, (_, index) => row(first + index));

/** A list route with the rows 1 to `total`; `asked` and `most` say how it was asked. */
function listOf(total: number) {
  const route = { asked: [] as number[], most: 0 };
  let running = 0;
  const getPage = async ({ page, page_size }: { page: number; page_size: number }) => {
    route.asked.push(page);
    running += 1;
    route.most = Math.max(route.most, running);
    // The later pages answer first.
    await new Promise((resolve) => setTimeout(resolve, page === 1 ? 0 : 10 - (page % 5)));
    running -= 1;
    const first = (page - 1) * page_size;
    const items = rows(first + 1, Math.min(first + page_size, total));
    return { items, total, page, page_size, total_pages: Math.ceil(total / page_size) };
  };
  return { route, getPage };
}

describe('allPages', () => {
  it.each([
    [0, 1],
    [7, 1],
    [100, 1],
    [101, 2],
    [490, 5],
    [1130, 12],
  ])('gives all of %i rows in their order, with %i requests', async (total, requests) => {
    const { route, getPage } = listOf(total);

    const answer = await allPages(getPage);

    expect(answer.items).toEqual(rows(1, total));
    expect(answer).toMatchObject({ total, page: 1, total_pages: 1 });
    expect(route.asked.sort((a, b) => a - b)).toEqual(Array.from({ length: requests }, (_, index) => index + 1));
    expect(route.most).toBeLessThanOrEqual(4);
  });

  /** A list whose rows change after the first page has been read, `times` times over. */
  function changing(before: { id: string }[], change: (list: { id: string }[]) => { id: string }[], times = 1) {
    const route = { list: before, asked: 0 };
    const getPage = async ({ page, page_size }: { page: number; page_size: number }) => {
      route.asked += 1;
      const { list } = route;
      if (page === 1 && times > 0) {
        times -= 1;
        route.list = change(list);
      }
      const items = list.slice((page - 1) * page_size, page * page_size);
      return { items, total: list.length, page, page_size, total_pages: Math.ceil(list.length / page_size) };
    };
    return { route, getPage };
  }

  it('leaves out no row when one before it was deleted meanwhile', async () => {
    const { getPage } = changing(rows(1, 230), (list) => list.slice(1));

    // Row 101 had moved to the first page, which was read already.
    expect((await allPages(getPage)).items).toEqual(rows(2, 230));
  });

  it('gives no row twice when one was added before it meanwhile', async () => {
    const { getPage } = changing(rows(1, 230), (list) => [row(0), ...list]);

    expect((await allPages(getPage)).items).toEqual(rows(0, 230));
  });

  it('is read twice at most, and gives each row once then too', async () => {
    let added = 0;
    const { route, getPage } = changing(rows(1, 230), (list) => [row((added -= 1)), ...list], 100);

    const { items } = await allPages(getPage);

    expect(route.asked).toBe(6);
    expect(new Set(items.map(({ id }) => id)).size).toBe(items.length);
  });

  it('fails when a page fails: a shorter list would read as the whole one', async () => {
    const { getPage } = listOf(3 * PAGE_SIZE);
    const failing = (params: { page: number; page_size: number }) =>
      params.page === 3 ? Promise.reject(new Error('503')) : getPage(params);

    await expect(allPages(failing)).rejects.toThrow('503');
  });
});

// lib/api/all-pages.ts

/** What a list route answers (backend: schemas/common.py, PaginatedResponse), as far as it matters here. */
interface Paged {
  items: { id: string }[];
  total: number;
  total_pages: number;
}

type GetPage<Answer> = (params: { page: number; page_size: number }) => Promise<Answer>;

/** The most a list route gives in one page. */
const PAGE_SIZE = 100;
/** How many pages are asked for side by side, after the first. */
const AT_ONCE = 4;

/**
 * Every page of a list as one answer, for what has no pages of its own: a select, a map of names, a
 * short list (BUG-658: a merchant with 490 products could choose only 20 or 100 of them).
 *
 * A row added or deleted meanwhile moves the rows behind it to another page: one of them is then in no
 * page, or in two. The list is then read once more, and not again: a sync can go on adding products.
 */
export async function allPages<Answer extends Paged>(getPage: GetPage<Answer>): Promise<Answer> {
  const list = await readPages(getPage);
  return (list.isWhole ? list : await readPages(getPage)).answer;
}

async function readPages<Answer extends Paged>(getPage: GetPage<Answer>) {
  const first = await getPage({ page: 1, page_size: PAGE_SIZE });
  const pages = [first];
  for (let next = 2; next <= first.total_pages; next += AT_ONCE) {
    const count = Math.min(AT_ONCE, first.total_pages - next + 1);
    pages.push(
      ...(await Promise.all(
        Array.from({ length: count }, (_, index) => getPage({ page: next + index, page_size: PAGE_SIZE }))
      ))
    );
  }
  const items = [...new Map(pages.flatMap((page) => page.items).map((row) => [row.id, row])).values()];
  return {
    answer: { ...first, items, page_size: items.length, total_pages: 1 },
    isWhole: items.length === first.total && pages.every((page) => page.total === first.total),
  };
}

/* Cursor pagination, shared by the three list pages (release ledger / runs / credentials).

   A keyset cursor only says where the *next* page starts — there is no pointer back to the
   previous one. The pages kept a single "current cursor" and implemented "Previous" by clearing
   it, and an empty cursor means page 1: stepping back from page 3 skipped page 2 and looked like
   the list had reset itself. The cursors of the pages already visited are kept in a stack here
   instead — Next pushes, Previous pops.

   Three more things the pager lacked, all of them answers to "where am I": the page number (with
   the rows it covers), a rows-per-page choice, and a record in the URL so a refresh or a pasted
   link lands where the reader was. A page number cannot be turned back into a cursor, so a
   restore walks forward from the first page — bounded, because the URL is user input.

   One rule holds it together: while a request is in flight the pager is `busy` and ignores
   clicks. Two quick clicks on Next used to fire two requests with the *same* cursor (the cursor
   only moved once the first response came back), so the list advanced one page and the second
   answer — for the same page — repainted over it. */

/* Ten is first because the release ledger is read a row at a time: a long strip of releases is
   easier to scan in short pages, and a short page is also what a reviewer wants while comparing
   two of them. */
export const PAGE_SIZES = [10, 20, 50, 100];
const DEFAULT_SIZE = 20;
/* A pasted `?page=999` must not turn into 999 sequential requests. Past this the reader lands on
   the last page we were willing to walk to, with Next still available. */
const MAX_RESTORE_PAGES = 25;

/**
 * @param {object} opts  initial page / size, normally from the URL query.
 */
export function createPager({ page = 1, size = DEFAULT_SIZE } = {}) {
  const want = Math.max(1, Number(page) || 1);
  return {
    size: PAGE_SIZES.includes(Number(size)) ? Number(size) : DEFAULT_SIZE,
    page: 1,                                  // the page on screen
    target: Math.min(want, MAX_RESTORE_PAGES),// the page a link asked for; load() walks there
    stack: [''],                              // stack[i] is the cursor that opens page i+1
    nextCursor: '',
    hasMore: false,
    busy: false,                              // Next/Previous are dead while a request is in flight
    ticket: 0,                                // ...and only the newest request may settle it
  };
}

/** The cursor that opens the current page. */
export function pagerCursor(p) {
  return p.stack[p.page - 1] || '';
}

/** Back to page 1 with the current filters (used when a filter changes). */
export function pagerReset(p) {
  p.page = 1;
  p.target = 1;
  p.stack = [''];
  p.nextCursor = '';
  p.busy = true;
}

/** Adopt a page/size pair from the URL (a refresh, a pasted link, the back button). */
export function pagerRestore(p, { page, size } = {}) {
  const n = Number(page);
  const s = Number(size);
  p.size = PAGE_SIZES.includes(s) ? s : DEFAULT_SIZE;
  p.page = 1;
  p.target = Math.min(Math.max(Number.isFinite(n) && n >= 1 ? Math.floor(n) : 1, 1), MAX_RESTORE_PAGES);
  p.stack = [''];
  p.nextCursor = '';
  p.hasMore = false;
  p.busy = true;
}

/** One page forward. Returns false when there is nowhere to go — or a request is already out. */
export function pagerNext(p) {
  if (p.busy || !p.hasMore || !p.nextCursor) return false;
  p.busy = true;
  p.stack[p.page] = p.nextCursor;
  p.page += 1;
  p.target = p.page;
  return true;
}

/** One page back — the page that was on screen before, not the first one. */
export function pagerPrev(p) {
  if (p.busy || p.page <= 1) return false;
  p.busy = true;
  p.page -= 1;
  p.target = p.page;
  return true;
}

/** Change rows per page: a different page size has a different page 1, so start over. */
export function pagerSetSize(p, size) {
  const n = Number(size);
  if (p.busy || !PAGE_SIZES.includes(n) || n === p.size) return false;
  p.size = n;
  pagerReset(p);
  return true;
}

/** Start a load: every later settle that does not carry this token is a stale answer. */
export function pagerBegin(p) {
  p.ticket += 1;
  return p.ticket;
}

/** Take the response for the current page (only if it is still the newest request). */
export function pagerSettle(p, token, data) {
  if (token !== p.ticket) return false;
  p.nextCursor = (data && data.next_cursor) || '';
  p.hasMore = !!(data && data.has_more);
  p.busy = false;
  p.target = p.page;
  return true;
}

/** The request failed: let the reader try again instead of leaving the pager frozen. */
export function pagerFail(p, token) {
  if (token === p.ticket) p.busy = false;
}

/**
 * Take `first` (page 1, already requested) as the answer for the page we want, walking forward
 * when the URL asked for a later one. `fetchPage(cursor, size)` must return the list response.
 */
export async function pagerWalk(p, token, first, fetchPage) {
  let data = first;
  let guard = 0;
  while (token === p.ticket && p.page < p.target && data && data.has_more && data.next_cursor
    && guard < MAX_RESTORE_PAGES) {
    p.stack[p.page] = data.next_cursor;
    p.page += 1;
    data = await fetchPage(pagerCursor(p), p.size);
    guard += 1;
  }
  pagerSettle(p, token, data);
  return data;
}

/** The query patch that records the pager in the URL — page 1 at the default size stays clean. */
export function pagerQuery(p) {
  return {
    page: p.page > 1 ? String(p.page) : '',
    size: p.size !== DEFAULT_SIZE ? String(p.size) : '',
  };
}

/** Row range covered by this page, 1-based, for "21–40 of 78". */
export function pagerRange(p, itemCount) {
  if (!itemCount) return { from: 0, to: 0 };
  const from = (p.page - 1) * p.size + 1;
  return { from, to: from + itemCount - 1 };
}

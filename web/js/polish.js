/* Post-render polish: the problems that a template cannot fix by itself.
 *
 * UI-08 — truncated text had no `title`, so an ellipsised audit detail or step description was
 * simply unreadable: 24 clipped elements on desktop and 133 on a phone, none of them recoverable.
 * A single pass after render finds anything whose content is wider than its box and gives it the
 * full text as a tooltip. Doing it centrally means a new table cell or chip is covered without
 * anyone remembering to add `title` at the call site.
 *
 * UI-03 — a table wider than the phone screen shows two columns and hides the rest, including the
 * buttons. `.table-wrap` can scroll, but nothing said so. When it actually overflows we add a
 * one-line hint above it ("swipe to see more") and an inset edge shadow, both of which disappear
 * as soon as the table fits.
 *
 * Both run from one debounced MutationObserver on the page container, so they also cover content
 * that arrives after the first paint (data loads, SSE updates, modals injected into body). The same
 * pass sizes the page's fill box (`data-fill`), which has to be measured for the same reason.
 */

import { h } from './dom.js';
import { t } from './i18n/index.js';

const HINT_FLAG = 'tableHint';

const SKIP_TAGS = new Set(['INPUT', 'SELECT', 'TEXTAREA', 'svg', 'SVG', 'CANVAS', 'IMG']);

function truncationTargets(root) {
  // Every leaf that carries text: a selector list only covers the components that existed when
  // it was written (`.card__sub` was missing and stayed tooltip-less), while the rule itself is
  // universal — if the text is wider than its box, the rest of it is unreachable.
  const out = [];
  for (const el of root.querySelectorAll('*')) {
    if (el.childElementCount !== 0) continue;      // only the text node's own box
    if (SKIP_TAGS.has(el.tagName)) continue;
    if (el.dataset.noTitle === '1') continue;
    out.push(el);
  }
  return out;
}

function decorateTruncation(root) {
  for (const el of truncationTargets(root)) {
    if (el.title) continue;
    // scrollWidth > clientWidth means the box clips the text; +1 absorbs sub-pixel rounding
    if (el.scrollWidth > el.clientWidth + 1 && el.clientWidth > 0) {
      const text = (el.textContent || '').trim();
      if (text) el.title = text;
    }
  }
}

/* The right edge shadow means "there is more this way". It used to be decided once, from
 * scrollWidth alone, so it stayed after the user had swiped to the end — a grey band along the last
 * column that read as a rendering fault (reported from a phone screenshot of the release ledger,
 * where it sits right next to the Actions buttons). Same for the hint above the table: it kept
 * telling the user to swipe right after there was nothing left. Both now follow the scroll position.
 */
function syncEdges(wrap) {
  const max = wrap.scrollWidth - wrap.clientWidth;
  const atEnd = max <= 1 || wrap.scrollLeft >= max - 1;
  wrap.classList.toggle('is-at-end', atEnd);
  const prev = wrap.previousElementSibling;
  if (prev && prev.dataset[HINT_FLAG] === '1') prev.classList.toggle('is-done', atEnd);
}

function decorateTables(root) {
  for (const wrap of root.querySelectorAll('.table-wrap')) {
    const overflows = wrap.scrollWidth > wrap.clientWidth + 1 && wrap.clientWidth > 0;
    wrap.classList.toggle('is-scrollable', overflows);
    const prev = wrap.previousElementSibling;
    const hasHint = prev && prev.dataset[HINT_FLAG] === '1';
    if (overflows && !hasHint) {
      wrap.parentNode.insertBefore(
        h('div.table-hint', { dataset: { [HINT_FLAG]: '1' } },
          h('span', t('Scroll sideways for the rest of the columns')),
          h('span.table-hint__arrow', '→')),
        wrap);
    } else if (!overflows && hasHint) {
      prev.remove();
    }
    if (overflows) {
      // Bound once per element: this pass runs on every mutation, and the listener would pile up.
      if (wrap.dataset.edgeSync !== '1') {
        wrap.dataset.edgeSync = '1';
        wrap.addEventListener('scroll', () => syncEdges(wrap), { passive: true });
      }
      syncEdges(wrap);
    } else {
      wrap.classList.remove('is-at-end');
    }
  }
}

/* A list page can own the rest of the window (3.2.4).
 *
 * A twenty-row table is ~1,200px tall, so the page scrolled, the toolbar and the header row went
 * with it -- you could not see the column titles and the row you were reading at the same time.
 * `[data-fill="1"]` marks the one box on a page that should take the height left below it instead
 * of growing with its content: the box scrolls internally, its `th` stays pinned, and whatever
 * follows it (a pager, a footer note) is reserved so it stays on screen.
 *
 * `[data-fill="stretch"]` is the same measurement with a different intent: the box is given that
 * height outright rather than being capped at it. A table wants the cap -- three rows should stay
 * three rows tall -- but the run page's tab body is a frame around one pane (a console, a grid),
 * and a frame that stops at its content leaves the rest of the window blank underneath.
 *
 * Measured rather than expressed in CSS: the height that is left depends on how many filters,
 * tabs and stat cards the page happens to have above the table, and a `calc(100dvh - 320px)`
 * guessed per page would be wrong on every page that gained a row. Recomputed on resize and after
 * every render, both of which polish already watches.
 *
 * Deliberately not applied to a list of cards or to the run feed: those are read by scrolling the
 * page, and a nested scroll box there means the wheel stops moving the page under the pointer.
 */
function fitFills(root) {
  const boxes = root.querySelectorAll('[data-fill]');
  if (!boxes.length) return;
  const clear = (box) => {
    box.style.maxHeight = '';
    box.style.height = '';
    delete box.dataset.filled;
  };
  // Below the desktop breakpoint the page is the scroll container, and it should stay that way: a
  // phone shows a 340px window onto fifteen wrapped rows, so the wheel scrolls a slit instead of
  // the page. Clear whatever a wider window set.
  if (window.innerWidth < 901) {
    for (const box of boxes) clear(box);
    return;
  }
  for (const box of boxes) {
    const stretch = box.dataset.fill === 'stretch';
    // Measured against the scroll container, not the window: `.app__main` sits under the top bar,
    // and using `innerHeight` left the page scrolling by exactly the height of that bar.
    const main = box.closest('.app__main');
    const top = main ? main.getBoundingClientRect().top : 0;
    const scroll = main ? main.scrollTop : 0;
    const room = main ? main.clientHeight : window.innerHeight;
    const padding = main ? parseFloat(getComputedStyle(main).paddingBottom) || 0 : 0;
    // The box's own top does not depend on its own height, so this reads cleanly without first
    // clearing the height set last time -- which would flash the table at full height on every
    // live update.
    const inMain = box.getBoundingClientRect().top - top + scroll;
    // Content that already runs past the fold (a small window, or a page with a long preamble):
    // leave it alone -- and drop any height set while the window was taller. Filling here would
    // produce a 200px scroll box inside a scrolling page.
    if (inMain >= room - 200) {
      clear(box);
      continue;
    }
    let reserve = padding + 12;
    for (let sib = box.nextElementSibling; sib; sib = sib.nextElementSibling) {
      reserve += sib.getBoundingClientRect().height + 12;
    }
    const set = (height) => {
      const px = `${Math.max(200, Math.round(height))}px`;
      if (stretch) {
        box.style.height = px;
        // Told to CSS, not only inline: a pane inside the box may grow into the height, and it has
        // to know the height is real (see `.run-tabpanel[data-filled]`). The cap case has no need.
        box.dataset.filled = '1';
      } else {
        box.style.maxHeight = px;
      }
    };
    set(room - inMain - reserve);
    // The arithmetic above cannot know the last few pixels (a sibling's margin, a hint line added
    // after this pass). Ask the container instead: whatever it still overflows by comes off the box.
    if (main) {
      const over = main.scrollHeight - main.clientHeight;
      if (over > 0) set(box.getBoundingClientRect().height - over - 1);
    }
  }
}

let scheduled = false;
let observed = null;
let observer = null;
let resizeBound = false;

function run() {
  scheduled = false;
  const root = observed;
  if (!root || !root.isConnected) return;
  try {
    decorateTables(root);
    fitFills(root);
    decorateTruncation(root);
  } catch (err) {
    // Decoration is cosmetic: never let it break the page it decorates
    console.warn('[clearflight] polish failed', err);
  }
}

function schedule() {
  if (scheduled) return;
  scheduled = true;
  requestAnimationFrame(run);
}

/** Watch one container (the page outlet) and keep its decorations current. */
export function installPolish(outlet) {
  if (!outlet) return;
  // buildShell() replaces the whole .app after login / locale switch, so the outlet is a new
  // node each time. Watching only the first one left every later page undecorated.
  if (observed === outlet) { schedule(); return; }
  observed = outlet;
  if (observer) observer.disconnect();

  if (typeof MutationObserver === 'undefined') {
    schedule();
  } else {
    observer = new MutationObserver(schedule);
    observer.observe(outlet, { childList: true, subtree: true, characterData: true });
  }
  // Rotation / window resize changes what fits without any DOM mutation. Web fonts as well: a
  // fallback font is a few pixels narrower, so a box that fit at first paint can clip afterwards.
  if (!resizeBound) {
    addEventListener('resize', schedule);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(schedule).catch(() => {});
    resizeBound = true;
  }
  schedule();
}

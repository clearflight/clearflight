/* Release flow page: the release ledger (default landing page).
   UI-P1-6: this page used to have an "all runs" tab that rendered the very same mountRunsPage as
   #/runs — same content, two routes. The tab is gone: runs live only at #/runs, a ledger row jumps to its run. */

import { api, subscribeEvents } from '../api.js';
import {
  EmptyState, ErrorAlert, Modal, PageIntro, Pager, ReleaseRow, SkeletonRows, StatCard,
  WelcomeGuide, confirmDialog, stageLabel, toast, updateReleaseRow,
} from '../components.js';
import { clear, h, mount, renderList, throttle } from '../dom.js';
import { openLabelDialog } from '../label-dialog.js';
import {
  createPager, pagerBegin, pagerCursor, pagerFail, pagerNext, pagerPrev, pagerQuery, pagerRange,
  pagerReset, pagerRestore, pagerSetSize, pagerWalk,
} from '../pagination.js';
import { setQuery } from '../router.js';
import { setBadge, state } from '../store.js';
import { isAdmin } from '../auth.js';
import { t } from '../i18n/index.js';

let root = null;
let stopEvents = null;
let pollTimer = null;
/* Stage columns are server-side configuration (m0003), shared by everyone in the application:
   the header used to be derived from the current page's rows, so paging changed it. */
let ledgerColumns = [];

/* Selected release ids. Like the component list, selection lives outside the table so that
   typing in the label search does not silently drop what was already picked. */
const selected = new Set();
/* Labels used anywhere in this ledger (GET /releases/tags), for the search suggestions.
   Refreshed after a write; the 5s poll does not re-read it. */
let tagUsage = [];
let tagUsageLoaded = false;
let tagTimer = null;
let searchTimer = null;

/* UI-P1-2: filters sync both ways with the URL query (#/releases?component=x&status=failed&tag=prod).
   No env: this tool has no environment dimension — where it deploys is up to the workflow. */
const FILTER_KEYS = ['component', 'status', 'tag', 'q'];

/* Cursor stack, page number, page size and the in-flight guard: pagination.js. */
const pager = createPager();

export function releasesFilterFromQuery(query = {}) {
  const f = state.releasesFilter;
  for (const k of FILTER_KEYS) f[k] = query[k] || '';
  pagerRestore(pager, { page: query.page, size: query.size });
}

function writeQuery() {
  const f = state.releasesFilter;
  setQuery({ ...Object.fromEntries(FILTER_KEYS.map((k) => [k, f[k] || ''])), ...pagerQuery(pager) });
}

export function mountReleases(el) {
  root = el;
  releasesFilterFromQuery((state.route && state.route.query) || {});
  render();   // render() handles the first load
  stopEvents = subscribeEvents(null, {
    onEvent: (ev) => {
      if (ev.type === 'run' || ev.type === 'done') refreshSoon();
    },
  });
  pollTimer = setInterval(() => {
    if (document.hidden) return;
    const active = (state.releases.items || []).some((r) => ['running', 'pending', 'waiting'].includes(r.status));
    if (active) refreshSoon();
  }, 5000);
}

export function unmountReleases() {
  if (stopEvents) stopEvents();
  stopEvents = null;
  clearInterval(pollTimer);
  pollTimer = null;
  clearTimeout(tagTimer);
  // Leaving the page drops the selection: coming back to a bulk bar full of rows that are no
  // longer on screen is worse than starting over.
  selected.clear();
  root = null;
}

const refreshSoon = throttle(() => load({ silent: true }), 900);

/* ---------------------------------------------------------------- skeleton */

function skeleton() {
  return h('div.stack--lg',
    h('div.stats', ...Array.from({ length: 5 }, () => h('div.skeleton.skeleton--block', { style: { height: '68px' } }))),
    SkeletonRows(4));
}

function render() {
  const head = h('div.page-head',
    h('div',
      h('div.page-head__title', h('h2', t('Releases'))),
      PageIntro({
        desc: t('Each release is one evidence sheet and one pipeline run. Open "Details" for stages, logs and artifacts.'),
        details: t('The daily view: who released which version where, when, and how it went.') +
          t('Click "Details" on a row for stage progress, live logs, artifacts and variables;') +
          t('For every pipeline execution (not just releases), use Runs in the sidebar.'),
      })),
    // Keep only the toolbar refresh button (the header has no tabs to fill, two would look redundant)
    h('div.page-head__actions'));

  const body = h('div', { dataset: { role: 'tab-body' } }, skeleton());
  mount(root, head, body);
  load();
}

/* ---------------------------------------------------------------- data */

async function load({ silent = false } = {}) {
  if (!root) return;
  const token = pagerBegin(pager);
  const query = {
    limit: pager.size, cursor: pagerCursor(pager), component: state.releasesFilter.component,
    status: state.releasesFilter.status, tags: state.releasesFilter.tag, q: state.releasesFilter.q,
  };
  try {
    const [first, stats, components, cols, tags] = await Promise.all([
      api.releases(query),
      api.releaseStats(),
      state.components.length ? Promise.resolve(state.components) : api.components(),
      // A failing column endpoint must not blank the ledger: fall back to the headerless table
      api.releaseColumns().catch(() => ({ columns: [] })),
      // Suggestions for the label search. A failure must not block the ledger either.
      tagUsageLoaded ? Promise.resolve({ tags: tagUsage }) : api.releaseTags().catch(() => ({ tags: [] })),
    ]);
    ledgerColumns = cols.columns || [];
    tagUsage = tags.tags || [];
    tagUsageLoaded = true;
    // `?page=3` cannot be turned back into a cursor: walk forward from page 1 (bounded).
    const releases = await pagerWalk(pager, token, first,
      (cursor, size) => api.releases({ ...query, limit: size, cursor }));
    state.releases.items = releases.items;
    // A row that is no longer on screen (page turn / filter) must not stay in the Set: the bulk
    // label dialog could not show its labels, and "remove from 6" would quietly mean "remove from
    // the 3 I can see plus 3 I have forgotten about".
    const alive = new Set((releases.items || []).map((r) => r.id));
    for (const id of [...selected]) if (!alive.has(id)) selected.delete(id);
    state.releaseStats = stats;
    state.components = components;
    setBadge('active', stats?.active ?? 0);
    repaint();
  } catch (err) {
    pagerFail(pager, token);
    if (!silent) toast(err.message, { title: t('Failed to load releases'), kind: 'error' });
    // The response may arrive after we navigated away (unmount nulls root), do not write to the old node
    if (!root) return;
    const body = root.querySelector('[data-role="tab-body"]');
    if (body) mount(body, ErrorAlert(err, { onRetry: () => load() }));
  }
}

function paint() {
  // An async save can land after the user navigated away (unmount nulls root)
  if (!root) return;
  const body = root.querySelector('[data-role="tab-body"]');
  if (!body) return;

  const stats = state.releaseStats || { counts: {}, active: 0, total: 0, success_rate: 0 };
  const f = state.releasesFilter;
  const items = state.releases.items || [];

  const toolbar = h('div.toolbar',
    h('label.field', { style: { minWidth: '220px' } },
      h('span.field__label', t('Search')),
      h('input.input.input--sm', {
        type: 'search',
        value: f.q || '',
        placeholder: t('Version, component or release ID'),
        title: t('Matches the version, component, pipeline or release ID'),
        oninput: (e) => scheduleSearch(e.target.value),
        // Enter is an explicit "now": do not make a reader wait out the debounce.
        onkeydown: (e) => {
          if (e.key !== 'Enter') return;
          e.preventDefault();
          applySearch(e.target.value);
        },
      })),
    h('label.field', { style: { minWidth: '150px' } },
      h('span.field__label', t('Components')),
      select((v) => { f.component = v; pagerReset(pager); writeQuery(); load(); },
        option('', t('All'), f.component),
        ...state.components.map((c) => option(c.name, c.display || c.name, f.component)))),
    h('label.field', { style: { minWidth: '130px' } },
      h('span.field__label', t('Status')),
      select((v) => { f.status = v; pagerReset(pager); writeQuery(); load(); },
        option('', t('All'), f.status),
        option('running', t('Running'), f.status),
        option('pending', t('Queued'), f.status),
        option('waiting', t('Waiting'), f.status),
        option('success', t('Success'), f.status),
        option('failed', t('Failed'), f.status),
        option('canceled', t('Canceled'), f.status))),
    h('label.field', { style: { minWidth: '190px' } },
      h('span.field__label', t('Labels')),
      h('input.input.input--sm', {
        list: 'release-tag-options',
        placeholder: t('e.g. prod hotfix'),
        value: f.tag || '',
        title: t('Space-separated labels; a release must carry all of them'),
        oninput: (e) => scheduleTagSearch(e.target.value),
      }),
      h('datalist', { id: 'release-tag-options' },
        ...tagUsage.map((u) => h('option', { value: u.tag },
          t('{p0} releases', { p0: u.count }))))),
    h('div.toolbar__spacer'),
    // UI-14: "Columns 1/2" read like a pagination step. Name the action, keep the count as detail.
    h('button.btn.btn--sm', {
      title: t('Choose stage columns to show'),
      onclick: () => showColumnPicker(),
    }, t('Show columns ({p0}/{p1})', {
      p0: visibleColumns().length,
      p1: ledgerColumns.length,
    })),
    h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')),
    h('a.btn.btn--sm', { href: '#/', title: t('Go to Components to start a release') }, t('+ New release')));

  const statsRow = h('div.stats',
    StatCard({ label: t('Components'), value: stats.components ?? (state.components || []).length }),
    StatCard({ label: t('Total releases'), value: stats.total }),
    StatCard({ label: t('In progress'), value: stats.active, tone: 'running' }),
    StatCard({ label: t('Success'), value: stats.counts.success || 0, tone: 'success' }),
    StatCard({ label: t('Success rate'), value: `${stats.success_rate ?? 0}%` }));

  const list = releaseTable(items);

  // The rows live in their own node: a background refresh (poll, debounced label search) redraws
  // them without replacing the toolbar, which is what blurred the label box after every keystroke.
  const listHost = h('div', { dataset: { role: 'ledger-list' } }, list, pagerFor(items));

  mount(body, toolbar, statsRow, listHost);
  pinLedgerColumns(list);
}

/** No pager under an empty ledger (see credentials.js): "0 items" between two dead buttons is noise. */
function pagerFor(items) {
  if (!items.length && pager.page === 1) return null;
  const f = state.releasesFilter;
  const stats = state.releaseStats || {};
  // The stats row above is unfiltered, so a total only means something while no filter is on.
  const filtered = Boolean(f.component || f.status || f.tag || f.q);
  return Pager({
    page: pager.page,
    size: pager.size,
    hasMore: pager.hasMore,
    busy: pager.busy,
    ...pagerRange(pager, items.length),
    total: filtered ? 0 : (stats.total || 0),
    onPrev: () => { if (pagerPrev(pager)) { writeQuery(); load(); } },
    onNext: () => { if (pagerNext(pager)) { writeQuery(); load(); } },
    onSize: (n) => { if (pagerSetSize(pager, n)) { writeQuery(); load(); } },
  });
}

/** True while the caret sits in one of the toolbar's inputs (the label search is the only one). */
function filterHasFocus() {
  const el = document.activeElement;
  return Boolean(el && root && root.contains(el) && el.tagName === 'INPUT' && el.closest('.toolbar'));
}

/**
 * Redraw the rows only. The label search fires a reload 350ms after the last keystroke; rebuilding
 * the toolbar then would replace the input the user is still typing into, and the browser blurs it.
 */
function paintResults() {
  const body = root && root.querySelector('[data-role="tab-body"]');
  const host = body && body.querySelector('[data-role="ledger-list"]');
  if (!host) { paint(); return; }
  const items = state.releases.items || [];
  const list = releaseTable(items);
  host.replaceChildren(list, ...[pagerFor(items)].filter(Boolean));
  pinLedgerColumns(list);
}

/** A background refresh must not steal the caret from the search box. */
function repaint() {
  if (filterHasFocus()) paintResults(); else paint();
}

/* Eight stage columns of ~176px push the table past 1.6k, so the checkbox / status / component
   columns are sticky (see components.css). Their left offsets are the rendered widths of the
   columns before them, which CSS cannot know — the badge is wider in English than in Chinese. */
function pinLedgerColumns(wrap) {
  const ths = wrap.querySelectorAll('thead th');
  if (ths.length < 3) return;
  const first = Math.round(ths[0].getBoundingClientRect().width);
  const second = first + Math.round(ths[1].getBoundingClientRect().width);
  if (first > 0) wrap.style.setProperty('--rel-col1', `${first}px`);
  if (second > 0) wrap.style.setProperty('--rel-col2', `${second}px`);
}

/* Stage columns: order, display name and visibility are per-application configuration
   (GET/PUT /releases/columns). The picker edits a draft and saves the whole list in one call. */
function visibleColumns() {
  return ledgerColumns.filter((c) => c.visible);
}

/** Config label > the workflow's display name > built-in translation > raw stage name. */
function columnLabel(c) {
  return c.label || c.display || stageLabel(c.name) || c.name;
}

/** "Columns…" modal: reorder / rename / hide stage columns. */
function showColumnPicker() {
  if (!ledgerColumns.length) {
    toast(t('No configurable stage columns'), { kind: 'info' });
    return;
  }
  const canEdit = isAdmin();
  const draft = ledgerColumns.map((c) => ({
    name: c.name, label: c.label || '', display: c.display || '',
    visible: c.visible, standard: c.standard, seen: c.seen,
  }));
  const list = h('div.col-pick__list');
  let dragFrom = -1;

  const renderRows = () => {
    clear(list);
    draft.forEach((c, i) => {
      const handle = h('span.col-pick__handle', {
        title: canEdit ? t('Drag to reorder') : '',
        draggable: canEdit,
      }, '⋮⋮');
      handle.addEventListener('dragstart', (e) => {
        dragFrom = i;
        if (e.dataTransfer) {
          e.dataTransfer.effectAllowed = 'move';
          e.dataTransfer.setData('text/plain', String(i));
        }
      });
      handle.addEventListener('dragend', () => { dragFrom = -1; });

      const row = h('div.col-pick__row', { dataset: { idx: String(i) } },
        handle,
        h('input', {
          type: 'checkbox', checked: c.visible, disabled: !canEdit,
          title: t('Show this column'),
          onchange: (e) => { c.visible = e.target.checked; },
        }),
        h('span.col-pick__name', { title: c.name }, columnLabel(c)),
        h(`span.chip${c.standard ? '.chip--accent' : ''}`,
          c.standard ? t('Standard') : t('Non-standard')),
        h('input.input.input--sm.col-pick__label', {
          type: 'text', value: c.label, maxlength: 64, disabled: !canEdit,
          placeholder: c.display || stageLabel(c.name) || c.name,
          title: t('Leave empty to use the stage name'),
          oninput: (e) => { c.label = e.target.value; },
        }),
        h('button.btn.btn--icon.btn--sm', {
          type: 'button', disabled: !canEdit || i === 0, title: t('Move up'),
          onclick: () => { const [x] = draft.splice(i, 1); draft.splice(i - 1, 0, x); renderRows(); },
        }, '↑'),
        h('button.btn.btn--icon.btn--sm', {
          type: 'button', disabled: !canEdit || i === draft.length - 1, title: t('Move down'),
          onclick: () => { const [x] = draft.splice(i, 1); draft.splice(i + 1, 0, x); renderRows(); },
        }, '↓'));

      row.addEventListener('dragover', (e) => { if (canEdit) e.preventDefault(); });
      row.addEventListener('drop', (e) => {
        if (!canEdit) return;
        e.preventDefault();
        const raw = e.dataTransfer ? e.dataTransfer.getData('text/plain') : '';
        const from = dragFrom >= 0 ? dragFrom : Number(raw);
        if (!Number.isInteger(from) || from < 0 || from === i) return;
        const [x] = draft.splice(from, 1);
        draft.splice(i, 0, x);
        dragFrom = -1;
        renderRows();
      });
      list.appendChild(row);
    });
  };
  renderRows();

  const setAll = (fn) => { draft.forEach(fn); renderRows(); };

  const body = h('div.col-pick',
    h('div.subtle.mb-3', canEdit
      ? t('Shared by everyone in this application: drag to reorder, edit a display name, or uncheck to hide.')
      : t('Only an administrator of this application can change the columns.')),
    list,
    h('div.col-pick__quick',
      h('button.btn.btn--sm', { disabled: !canEdit, onclick: () => setAll((c) => { c.visible = true; }) },
        t('Show all columns')),
      h('button.btn.btn--sm', { disabled: !canEdit, onclick: () => setAll((c) => { c.visible = !!c.standard; }) },
        t('Standard columns only'))));

  const persist = async (columns) => {
    const saved = await api.saveReleaseColumns(columns);
    ledgerColumns = saved.columns || [];
    paint();
  };

  const actions = canEdit
    ? [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Reset to default'),
        onClick: async ({ close }) => {
          await persist([]);
          close();
          toast(t('Columns reset to default'), { kind: 'success' });
        },
      },
      {
        label: t('Save'),
        kind: 'primary',
        onClick: async ({ close }) => {
          await persist(draft.map((c) => ({
            name: c.name, label: c.label || '', visible: !!c.visible,
          })));
          close();
          toast(t('Columns saved'), { kind: 'success' });
        },
      },
    ]
    // Read-only for non-admins: no buttons that could only end in a 403
    : [{ label: t('Close'), kind: 'primary', onClick: ({ close }) => close() }];

  Modal({
    title: t('Stage columns shown'),
    body,
    width: '760px',
    actions,
  });
}


/* Present run records as a table: one row = one release, each configured stage takes a column.
   The header comes from the server-side layout, never from the rows currently on screen.

   Selection + bulk bar mirror the component list (2.17.0): that page exists to label a batch,
   this one to label the release you just had to hot-fix at 2am. */
function releaseTable(items) {
  const f = state.releasesFilter;
  if (!items.length) {
    // Brand-new environment (UI-P0-1): releases is the default landing page, an empty one is a good onboarding spot
    const blank = !(state.components || []).length && !(state.workflows || []).length;
    if (blank) {
      return h('div.table-wrap.table-wrap--list',
        WelcomeGuide({ compact: true }));
    }
    return h('div.table-wrap.table-wrap--list', EmptyState({
      icon: '🚀',
      title: f.component || f.status || f.tag ? t('No matching releases') : t('No release records yet'),
      desc: f.component || f.status || f.tag
        ? t('Try adjusting the filters.')
        : t('Open Components and click any card to start a release.'),
      action: h('a.btn.btn--primary', { href: '#/' }, t('Go to Components')),
    }));
  }
  const columns = visibleColumns();
  const visibleIds = items.map((r) => r.id);
  const rows = new Map();
  const bar = h('div.bulkbar');
  bar.hidden = true;

  const master = h('input', {
    type: 'checkbox',
    class: 'comp-check',
    'aria-label': t('Select every release in this view'),
    onchange: (e) => {
      for (const id of visibleIds) {
        if (e.target.checked) selected.add(id); else selected.delete(id);
      }
      syncSelection();
    },
  });

  function bulkBarChildren() {
    return [
      h('span.bulkbar__count', t('{p0} selected', { p0: selected.size })),
      h('button.btn.btn--sm.btn--primary', {
        type: 'button',
        onclick: () => openBulkLabels('add'),
      }, t('+ Add labels')),
      h('button.btn.btn--sm', {
        type: 'button',
        onclick: () => openBulkLabels('remove'),
      }, t('− Remove labels')),
      h('button.btn.btn--sm', {
        type: 'button',
        onclick: () => { selected.clear(); syncSelection(); },
      }, t('Clear selection')),
      h('span.bulkbar__hint', t('Labels apply to every selected release.')),
    ];
  }

  function syncSelection() {
    for (const [id, tr] of rows) {
      const on = selected.has(id);
      tr.classList.toggle('is-selected', on);
      // "Select all" only touched the Set, so the row checkboxes kept their old paint:
      // the bar said "6 selected" while every row still looked unticked.
      const box = tr.querySelector('input.comp-check');
      if (box && box.checked !== on) box.checked = on;
    }
    const picked = visibleIds.filter((id) => selected.has(id)).length;
    master.checked = picked > 0 && picked === visibleIds.length;
    // Half-checked header: "select all" must not look off while rows are visibly selected.
    master.indeterminate = picked > 0 && picked < visibleIds.length;
    bar.hidden = selected.size === 0;
    if (selected.size) bar.replaceChildren(...bulkBarChildren());
  }

  const optsFor = (r) => ({
    columns,
    onCancel: askCancel,
    selected: selected.has(r.id),
    onSelect: (rel, on) => {
      if (on) selected.add(rel.id); else selected.delete(rel.id);
      syncSelection();
    },
  });

  const table = h('table.table.release-table',
    h('thead', h('tr',
      h('th.rel-col-check', master),
      h('th.rel-col-status', t('Status')),
      h('th', t('Component / version')),
      // No "environment" column: this tool has no such dimension, where it deploys is defined by the workflow
      // (a workflow expresses environments itself: e.g. staging and production as two step groups)
      h('th', t('Pipeline')),
      ...columns.map((c) => h('th.stage-col', {
        class: c.standard ? '' : 'stage-col--extra',
        title: c.standard ? `stage: ${c.name}` : t('Non-standard stage: {p0}', { p0: c.name }),
      }, columnLabel(c))),
      h('th.num', t('Duration')),
      h('th.ops-col', t('Actions')))),
    h('tbody'));
  renderList(table.querySelector('tbody'), items, {
    key: (r) => r.id,
    create: (r) => {
      const tr = ReleaseRow(r, optsFor(r));
      rows.set(r.id, tr);
      return tr;
    },
    update: (node, r) => {
      updateReleaseRow(node, r, optsFor(r));
      rows.set(r.id, node);
    },
  });
  const host = h('div.comp-list', bar,
    h('div.table-wrap.table-wrap--list', { dataset: { fill: '1' } }, table));
  syncSelection();
  return host;
}

function option(value, text, current) {
  const el = h('option', { value }, text);
  if (value === current) el.selected = true;
  return el;
}

function select(onchange, ...options) {
  return h('select.select.select--sm', { onchange: (e) => onchange(e.target.value) }, ...options);
}

/* ---------------------------------------------------------------- labels */

/* Debounced: typing "pro" must not fire three queries, and the URL query has to stay in sync
   so a refresh keeps the filter (same rule as the component / status selects). */
function scheduleTagSearch(value) {
  clearTimeout(tagTimer);
  tagTimer = setTimeout(() => applyFilter('tag', value), 350);
}

/* The search box matches what a reader remembers about a release: the version they shipped, the
   component, the pipeline that ran it, or the id from a link. Same debounce and the same redraw
   path as the label box -- the list is replaced underneath while the caret stays in the input. */
function scheduleSearch(value) {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => applyFilter('q', value), 350);
}

function applySearch(value) {
  clearTimeout(searchTimer);
  applyFilter('q', value);
}

/** One write path for both text filters: value, cursor, URL, reload. */
function applyFilter(key, value) {
  const f = state.releasesFilter;
  const next = String(value || '').trim();
  if ((f[key] || '') === next) return;
  f[key] = next;
  pagerReset(pager);
  writeQuery();
  load({ silent: true });
}

/**
 * Bulk label dialog for the selected releases (add or remove).
 *
 * Add: existing labels are offered as chips — the point of a label is reuse, and typing
 * "hot-fix" next to a dozen "hotfix" chips creates a second taxonomy nobody asked for.
 * Remove: the chips are the labels these releases actually carry, most common first, so the
 * one shared by the whole selection is one click away.
 */
function openBulkLabels(mode = 'add') {
  const ids = [...selected];
  if (!ids.length) return;
  const targets = (state.releases.items || [])
    .filter((r) => selected.has(r.id))
    .map((r) => ({ key: r.id, label: `${r.component} ${r.version}`.trim(), tags: r.tags || [] }));

  openLabelDialog({
    mode,
    scope: 'release',
    targets,
    suggestions: tagUsage.map((x) => ({ tag: x.tag, n: x.count })),
    submit: ({ add, remove }) => api.addReleaseTags({
      ids,
      ...(add.length ? { add } : {}),
      ...(remove.length ? { remove } : {}),
    }),
    onDone: () => {
      selected.clear();
      tagUsageLoaded = false;
      load({ silent: true });
    },
  });
}

/* ---------------------------------------------------------------- actions */

/* UI-P1-3: for irreversible operations the request runs inside the dialog's confirm button — while it is
   in flight the button shows loading and cannot be clicked twice; on failure the dialog stays and shows the error. */


async function askCancel(rel) {
  const ok = await confirmDialog({
    title: t('Cancel release'),
    message: t('Cancel {p0} {p1}? The running step will be interrupted.', { p0: rel.component, p1: rel.version }),
    confirmLabel: t('Cancel release'),
    onConfirm: () => api.cancelRelease(rel.id),
  });
  if (!ok) return;
  toast(t('Cancellation requested'), { kind: 'success' });
  load({ silent: true });
}

export { load as reloadReleases };

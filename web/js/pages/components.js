/* Home page: the component grid. Every card carries version info; clicking one starts a release flow. */

import { api } from '../api.js';
import {
  ComponentIcon, EmptyState, EnvChip, ErrorAlert, Modal, SkeletonRows, StatCard,
  PageIntro, StatusBadge, TimeText, VersionBadge, WelcomeGuide, confirmDialog, toast,
  FieldHint,
} from '../components.js';
import { h, mount, clear, renderList, throttle } from '../dom.js';
import { openLabelDialog } from '../label-dialog.js';
import { ParamsForm, paramFieldErrors } from '../params-form.js';
import { SchemaForm, schemaFieldErrors } from '../schema-form.js';
import { navigate } from '../router.js';
import { setBadge, state } from '../store.js';
import { isAdmin } from '../auth.js';
import { t } from '../i18n/index.js';

let root = null;
let pollTimer = null;
let keyword = '';
let templateFilter = '';

/* Two ways to look at the same list: cards (default, one component at a time) and the table,
   which exists for bulk work — select several components and label them in one go. */
const VIEW_KEY = 'clearflight.components.view';
let viewMode = (() => {
  try { return localStorage.getItem(VIEW_KEY) === 'list' ? 'list' : 'cards'; } catch { return 'cards'; }
})();

/* Columns of the list view a reader may turn off, in display order.
 *
 * The checkbox, the component name and the action are not in this list on purpose: a row without a
 * name cannot be identified, and a row without "Release" is a dead end. Everything else is either
 * about a single component (version, last release, owner) or noise for the task at hand (labels),
 * and which of those matters depends on why someone opened the list.
 *
 * This is a reading preference, not application configuration: the columns are the product's, the
 * same for everyone, so it lives in localStorage next to the card/list choice -- unlike the release
 * ledger, whose stage columns belong to the workflow and are therefore stored server-side. */
const LIST_COLUMNS = [
  { key: 'tags', label: 'Labels' },
  { key: 'version', label: 'Version' },
  { key: 'last', label: 'Last release' },
  { key: 'owner', label: 'Owner' },
];
const COLUMNS_KEY = 'clearflight.components.columns';
let hiddenColumns = readHiddenColumns();

function readHiddenColumns() {
  try {
    const raw = JSON.parse(localStorage.getItem(COLUMNS_KEY) || '[]');
    const known = new Set(LIST_COLUMNS.map((c) => c.key));
    return new Set(Array.isArray(raw) ? raw.filter((k) => known.has(k)) : []);
  } catch { return new Set(); }
}

function saveHiddenColumns() {
  try { localStorage.setItem(COLUMNS_KEY, JSON.stringify([...hiddenColumns])); } catch { /* private mode */ }
}

/** "Show columns (3/4)": the picker never lets the last one go — a table with no columns is not a
 *  preference anyone meant to express. */
function showColumnPicker() {
  const draft = new Set(hiddenColumns);
  const list = h('div.col-pick__list');

  const renderRows = () => {
    clear(list);
    for (const col of LIST_COLUMNS) {
      const on = !draft.has(col.key);
      const onlyOne = on && draft.size === LIST_COLUMNS.length - 1;
      list.appendChild(h('div.col-pick__row',
        h('input', {
          type: 'checkbox', checked: on,
          disabled: onlyOne,
          title: onlyOne ? t('At least one column has to stay') : t('Show this column'),
          onchange: (e) => {
            if (e.target.checked) draft.delete(col.key); else draft.add(col.key);
            renderRows();
          },
        }),
        h('span.col-pick__name', t(col.label))));
    }
  };
  renderRows();

  const body = h('div.col-pick',
    h('div.subtle.mb-3',
      t('Saved in this browser. The name, the selection box and the release button always stay.')),
    list,
    h('div.col-pick__quick',
      h('button.btn.btn--sm', {
        type: 'button',
        onclick: () => { draft.clear(); renderRows(); },
      }, t('Show all columns'))));

  Modal({
    title: t('Columns of the component list'),
    body,
    width: '440px',
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Apply'),
        kind: 'primary',
        onClick: ({ close }) => {
          hiddenColumns = draft;
          saveHiddenColumns();
          close();
          paint();
        },
      },
    ],
  });
}

/** Selected component names (survives search filtering on purpose: "select 3, search, select 3 more"). */
const selected = new Set();

/** Names of workflows known to contain step.inputs gates (checked while rendering cards, so no card makes a request). */
const GATED_WORKFLOWS = new Set();
/** Workflow summaries used by the binding modal (name / declared vars), fetched along with the list. */
const ALL_WORKFLOWS = [];

/* Same rule as VERSION_RE in clearflight/services/releases.py:
   ^[0-9A-Za-z._+-]{1,64}$ — catch it in the frontend first, so nobody only gets a 400 after clicking "start release". */
const VERSION_RE = /^[0-9A-Za-z._+-]{1,64}$/;

export function mountComponents(el) {
  root = el;
  root.appendChild(skeleton());
  load();
  // The "last release" on a component card changes as flows advance: refresh slowly while a release is active
  pollTimer = setInterval(() => {
    if (document.hidden) return;
    const active = (state.components || []).some((c) => {
      const s = c.last_release?.status;
      return ['running', 'pending', 'waiting'].includes(s);
    });
    if (active) refreshSoon();
  }, 5000);
}

export function unmountComponents() {
  clearInterval(pollTimer);
  pollTimer = null;
  root = null;
}

const refreshSoon = throttle(() => load({ silent: true }), 1200);

function skeleton() {
  return h('div.stack--lg',
    h('div.stats', ...Array.from({ length: 5 }, () => h('div.skeleton.skeleton--block', { style: { height: '68px' } }))),
    h('div.comp-grid', ...Array.from({ length: 3 }, () => h('div.skeleton.skeleton--block', { style: { height: '168px' } }))));
}

async function load({ silent = false } = {}) {
  try {
    const [components, stats, wfs, templates] = await Promise.all([
      api.components(), api.releaseStats(), api.workflows().catch(() => null),
      // The schema is fetched once for the whole page; each card renders its own values, and
      // repeating the field definitions in every component row would be six copies of one list
      api.componentTemplates().catch(() => []),
    ]);
    state.components = components;
    state.componentTemplates = templates;
    // Selection is held by name; drop names that disappeared (deleted / renamed elsewhere), so
    // the bulk action never targets a component the table cannot show.
    if (selected.size) {
      const alive = new Set(components.map((c) => c.name));
      for (const name of [...selected]) if (!alive.has(name)) selected.delete(name);
    }
    state.releaseStats = stats;
    // Which workflows have form gates — marked on the card + reused by the release modal
    GATED_WORKFLOWS.clear();
    ALL_WORKFLOWS.length = 0;
    for (const wf of ((wfs && (wfs.items || wfs)) || [])) {
      const gated = (wf.stages || []).some((s) =>
        (s.steps || []).some((st) => (st.inputs || []).length));
      if (gated) GATED_WORKFLOWS.add(wf.name);
      ALL_WORKFLOWS.push(wf);
    }
    ALL_WORKFLOWS.sort((a, b) => String(a.name || '').localeCompare(String(b.name || '')));
    setBadge('active', stats?.active ?? 0);
    repaint();
  } catch (err) {
    if (!silent) toast(err.message, { title: t('Failed to load components'), kind: 'error' });
    if (root) mount(root, ErrorAlert(err, { onRetry: () => load() }));
  }
}

/** Brand-new environment check (UI-P0-1): neither components nor workflows — onboarding is needed, not an empty state. */
function isBlankSlate() {
  return !(state.components || []).length && !(state.workflows || []).length;
}

function visible() {
  const q = keyword.trim().toLowerCase();
  let items = state.components || [];
  if (templateFilter) items = items.filter((c) => (c.template?.id || '') === templateFilter);
  if (!q) return items;
  return items.filter((c) => [
    c.name, c.display, c.owner, ...(c.tags || []),
    // Values typed into a template's fields are part of "find this component": searching
    // "jdk17" should not require remembering that it lives under a custom field
    ...Object.values(c.custom || {}).map((v) => (Array.isArray(v) ? v.join(' ') : v)),
  ].some((v) => String(v || '').toLowerCase().includes(q)));
}

function paint() {
  const items = visible();
  const stats = state.releaseStats || { counts: {}, active: 0, total: 0, success_rate: 0 };

  const toolbar = h('div.toolbar',
    h('input.input.input--sm', {
      style: { minWidth: '220px', width: '240px' },
      placeholder: t('Search components / tags / owner'),
      value: keyword,
      oninput: (e) => { keyword = e.target.value; paintResults(); },
    }),
    (state.componentTemplates || []).length
      ? h('select.select.select--sm', {
        style: { minWidth: '150px' },
        'aria-label': t('Filter by template'),
        onchange: (e) => { templateFilter = e.target.value; paintResults(); },
      },
        h('option', { value: '' }, t('All templates')),
        ...(state.componentTemplates || []).map((tpl) => h('option', {
          value: tpl.id, selected: tpl.id === templateFilter,
        }, tpl.display || tpl.name)))
      : null,
    h('div.toolbar__spacer'),
    // Only the table has columns to choose; on cards the button would open a list of nothing.
    viewMode === 'list' && items.length
      ? h('button.btn.btn--sm', {
        type: 'button',
        title: t('Choose which columns the list shows'),
        dataset: { role: 'columns-btn' },
        onclick: () => showColumnPicker(),
      }, t('Show columns ({p0}/{p1})', {
        p0: LIST_COLUMNS.length - hiddenColumns.size,
        p1: LIST_COLUMNS.length,
      }))
      : null,
    // Layout switch. Cards are for "open one component"; the list is for bulk work (select → label).
    h('div.seg', { role: 'group', 'aria-label': t('Layout') },
      layoutButton('cards', t('Cards')),
      layoutButton('list', t('List'))),
    h('span.subtle', { style: { fontSize: '12px' }, dataset: { role: 'component-count' } },
      t('{p0} components', { p0: items.length })),
    // Writing a component = changing the release definition: only application admins see it (the backend blocks it too)
    ...(isAdmin() ? [h('button.btn.btn--sm.btn--primary', {
      onclick: () => openCreateComponent(),
      title: t('Add a component'),
    }, t('+ New component'))] : []),
    items.length
      ? h('button.btn.btn--sm', {
        type: 'button',
        dataset: { role: 'export-components' },
        title: t('Export all components'),
        onclick: () => openExportDialog(),
      }, t('Export'))
      : null,
    h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')));

  const statsRow = h('div.stats',
    StatCard({ label: t('Components'), value: (state.components || []).length }),
    StatCard({ label: t('Total releases'), value: stats.total }),
    StatCard({ label: t('In progress'), value: stats.active, tone: 'running' }),
    StatCard({ label: t('Success'), value: stats.counts.success || 0, tone: 'success' }),
    StatCard({ label: t('Failed'), value: stats.counts.failed || 0, tone: 'failed' }));

  // Empty state wins over the layout: "no components yet" is the same message in both views.
  const listView = viewMode === 'list' && items.length > 0;
  // The results live in their own node so a keystroke can redraw them without touching the
  // toolbar: replacing the box the caret sits in is what made every letter blur the search field.
  const bodyHost = h('div', { dataset: { role: 'component-body' } },
    listView ? componentTable(items) : componentGrid(items));

  mount(root,
    h('div.page-head',
      h('div',
        h('div.page-head__title', h('h2', t('Components'))),
        PageIntro({
          desc: t('Each component binds one or more pipelines; click a card to start a release'),
          details: t('A component is what you ship: a service or a site. It says which pipelines release it, where it deploys, and its current and next version. What you save here is what the next release uses.') +
            t('Click a card → fill version and parameters → start a release, which equals one evidence sheet plus one pipeline run.'),
        })),
      h('div.page-head__actions',
        h('span', { class: 'live-dot' }, h('i.dot'), t('Registry')))),
    toolbar,
    statsRow,
    bodyHost);
  // The component list is not paginated (everything at once), so no pager here —
  // it used to be a permanently grey "previous / N components / next" row that took a line and did nothing.
  // The count is already shown on the right of the toolbar as "N components".
  // Both views take the wide tier (like the release ledger): the grid turns the extra width into
  // more columns, and the table into room for its six columns.
}

/** True while the caret sits in one of the toolbar's inputs. */
function filterHasFocus() {
  const el = document.activeElement;
  return Boolean(el && root && root.contains(el) && el.tagName === 'INPUT' && el.closest('.toolbar'));
}

/**
 * Redraw the results without rebuilding the toolbar.
 *
 * Typing used to call `paint()`, which replaced the whole page — including the input being typed
 * into. The browser blurs a node removed from the document, so every keystroke landed in a field
 * that was gone by the time it arrived: the third letter went nowhere, and the list reloaded on
 * each key. Only the results depend on the keyword; the toolbar does not.
 */
function paintResults() {
  const host = root && root.querySelector('[data-role="component-body"]');
  if (!host) { paint(); return; }        // first paint / after an error: build the shell
  const items = visible();
  const listView = viewMode === 'list' && items.length > 0;
  host.replaceChildren(listView ? componentTable(items) : componentGrid(items));
  const count = root.querySelector('[data-role="component-count"]');
  if (count) count.textContent = t('{p0} components', { p0: items.length });
  // The column picker only means something with rows on screen; hiding it here keeps the toolbar
  // honest without a full repaint.
  const cols = root.querySelector('[data-role="columns-btn"]');
  if (cols) cols.style.display = (viewMode === 'list' && items.length) ? '' : 'none';
}

/** A background refresh (poll, silent reload) must not steal the caret from the search box. */
function repaint() {
  if (filterHasFocus()) paintResults(); else paint();
}

/** One item of the card/list switch; `aria-pressed` keeps it honest for screen readers. */
function layoutButton(mode, label) {
  return h('button.seg__item', {
    type: 'button',
    class: viewMode === mode ? 'seg__item is-active' : 'seg__item',
    'aria-pressed': viewMode === mode ? 'true' : 'false',
    onclick: () => setViewMode(mode),
  }, label);
}

function setViewMode(mode) {
  if (viewMode === mode) return;
  viewMode = mode;
  // A selection you cannot see (cards show no checkboxes) is a trap: drop it on the way out.
  selected.clear();
  try { localStorage.setItem(VIEW_KEY, mode); } catch { /* private mode: the toggle still works for this session */ }
  paint();
}

function componentGrid(items) {
  const grid = h('div.comp-grid');
  if (!items.length) {
    // New user "first mile" (UI-P0-1): with zero components and zero workflows, do not show a dry empty state,
    // but explain "component → workflow → run" and offer one-click example loading.
    grid.appendChild(keyword ? EmptyState({
      icon: '🧩',
      title: t('No matching components'),
      desc: t('Try a different keyword.'),
    }) : isBlankSlate()
      ? WelcomeGuide()
      : EmptyState({
      icon: '🧩',
      title: t('No components yet'),
      desc: t('Use "+ New component" to add one; a workflow from examples/ shows how they fit together.'),
    }));
  } else {
    renderList(grid, items, {
      key: (c) => c.name,
      create: (c) => ComponentCard(c),
      update: (node, c) => updateComponentCard(node, c),
    });
  }
  // Measure once the grid is in the document: line-clamp only reports an overflow after layout.
  requestAnimationFrame(() => markClampedDescriptions(grid));
  return grid;
}

/** Show "Show more" only where the two-line clamp actually cuts something. */
function markClampedDescriptions(host) {
  for (const desc of host.querySelectorAll('.comp-card__desc')) {
    const wrap = desc.parentElement;
    const btn = wrap && wrap.querySelector('.comp-card__more');
    if (!btn || wrap.classList.contains('is-open')) continue;
    btn.hidden = desc.scrollHeight <= desc.clientHeight + 2;
  }
}

/* ---------------------------------------------------------------- list view */

/**
 * Table layout: one row per component, a checkbox, inline actions.
 *
 * The only reason this view exists is bulk labelling, so selection is first-class: clicking a
 * row opens a release (same as a card), but the checkbox cell and the buttons stop the event.
 * Selection lives outside the table, so searching in the middle of picking does not lose it.
 */
function componentTable(items) {
  const visibleNames = items.map((c) => c.name);
  const rows = new Map();
  const bar = h('div.bulkbar');
  bar.hidden = true;

  const master = h('input', {
    type: 'checkbox',
    class: 'comp-check',
    'aria-label': t('Select every component in this view'),
    onchange: (e) => {
      for (const name of visibleNames) {
        if (e.target.checked) selected.add(name); else selected.delete(name);
      }
      syncSelection();
    },
  });

  function bulkBarChildren() {
    return [
      h('span.bulkbar__count', t('{p0} selected', { p0: selected.size })),
      isAdmin()
        ? h('button.btn.btn--sm.btn--primary', {
          type: 'button',
          onclick: () => openBulkLabels('add'),
        }, t('+ Add labels'))
        : h('span.subtle', { style: { fontSize: '12px' } },
          t('Labels are maintained by application admins.')),
      isAdmin()
        ? h('button.btn.btn--sm', {
          type: 'button',
          onclick: () => openBulkLabels('remove'),
        }, t('− Remove labels'))
        : null,
      h('button.btn.btn--sm', {
        type: 'button',
        onclick: () => { selected.clear(); syncSelection(); },
      }, t('Clear selection')),
      h('span.bulkbar__hint', t('Labels apply to every selected component.')),
    ];
  }

  function syncSelection() {
    for (const [name, tr] of rows) {
      const on = selected.has(name);
      tr.classList.toggle('is-selected', on);
      // Same trap as the release ledger: the header checkbox has to drive the row checkboxes,
      // not just the Set — otherwise the count says "6 selected" and the rows look untouched.
      const box = tr.querySelector('input.comp-check');
      if (box && box.checked !== on) box.checked = on;
    }
    const picked = visibleNames.filter((n) => selected.has(n)).length;
    master.checked = picked > 0 && picked === visibleNames.length;
    // Half-checked header: without it, "select all" looks off while rows are visibly selected.
    master.indeterminate = picked > 0 && picked < visibleNames.length;
    bar.hidden = selected.size === 0;
    if (selected.size) bar.replaceChildren(...bulkBarChildren());
  }

  const rowFor = (c) => {
    const last = c.last_release;
    const tags = c.tags || [];
    const tr = h('tr.comp-row', {
      'data-key': c.name,
      onclick: () => openRelease(c),
      title: t('Start a release for {p0}', { p0: c.display || c.name }),
    },
      h('td.comp-col-check',
        h('input.comp-check', {
          type: 'checkbox',
          checked: selected.has(c.name),
          'aria-label': t('Select {p0}', { p0: c.display || c.name }),
          onclick: (e) => e.stopPropagation(),
          onchange: (e) => {
            if (e.target.checked) selected.add(c.name); else selected.delete(c.name);
            syncSelection();
          },
        })),
      h('td',
        h('div.comp-row__ident',
          ComponentIcon(c, { size: 28 }),
          h('div.comp-row__names',
            h('div.comp-row__title', c.display || c.name),
            h('div.comp-row__name', c.name),
            c.template
              ? h('span.chip.chip--muted', { title: t('Component template: {p0}', { p0: c.template.name }) },
                  c.template.display || c.template.name)
              : null,
            // Narrow screens drop the labels column; the same chips live here (CSS shows one or the other)
            tags.length
              ? h('div.comp-row__tags.comp-row__tags--compact',
                ...tags.map((tag) => h('span.chip', `#${tag}`)))
              : null))),
      h('td.comp-col-tags',
        tags.length
          ? h('div.comp-row__tags', ...tags.map((tag) => h('span.chip', `#${tag}`)))
          : h('span.subtle', '—')),
      h('td.comp-col-version',
        h('span.mono', c.last_version || '—'),
        h('span.comp-row__next', `→ ${c.next_version || '—'}`)),
      h('td.comp-col-last',
        last?.status
          ? h('div.comp-row__last',
            StatusBadge(last.status, { compact: true }),
            h('span.mono', { style: { fontSize: '12px' } }, last.version || ''),
            EnvChip(last.env),
            TimeText(last.created_at))
          : h('span.chip', t('Not released'))),
      h('td.comp-col-owner.subtle', c.owner || '—'),
      h('td.comp-col-acts',
        h('button.btn.btn--sm', {
          type: 'button',
          onclick: (e) => { e.stopPropagation(); openRelease(c); },
        }, t('Release'))));
    rows.set(c.name, tr);
    return tr;
  };

  const table = h('table.table.comp-table',
    h('thead', h('tr',
      h('th.comp-col-check', master),
      h('th', t('Component')),
      h('th.comp-col-tags', t('Labels')),
      h('th.comp-col-version', t('Version')),
      h('th.comp-col-last', t('Last release')),
      h('th.comp-col-owner', t('Owner')),
      h('th.comp-col-acts', ''))),
    h('tbody', ...items.map(rowFor)));
  // The reader's column choice, one class per hidden column: a class rather than inline
  // `display:none` so the narrow-screen rules below still win, and a column hidden by a
  // breakpoint stays hidden no matter what the preference says.
  for (const key of hiddenColumns) table.classList.add(`is-off-${key}`);

  const host = h('div.comp-list',
    bar,
    h('div.table-wrap.table-wrap--list', { dataset: { fill: '1' } }, table));
  syncSelection();
  return host;
}

/**
 * Bulk label dialog for the current selection (add or remove).
 *
 * Existing labels across the registry are offered as chips: the whole point of labels is reuse,
 * and typing "production" next to a dozen "prod" chips creates a second taxonomy nobody asked for.
 * Removal is the mirror image — the chips are what the selection actually carries.
 */
function openBulkLabels(mode = 'add') {
  const targets = (state.components || []).filter((c) => selected.has(c.name));
  if (!targets.length) return;

  /** Labels already in use anywhere, most used first. */
  const usage = new Map();
  for (const c of state.components || []) {
    for (const tag of c.tags || []) {
      const key = String(tag).toLowerCase();
      const hit = usage.get(key);
      if (hit) hit.n += 1;
      else usage.set(key, { tag, n: 1 });
    }
  }
  const suggestions = [...usage.values()].sort((a, b) => b.n - a.n).slice(0, 12);

  openLabelDialog({
    mode,
    scope: 'component',
    targets: targets.map((c) => ({ key: c.name, label: c.display || c.name, tags: c.tags || [] })),
    suggestions,
    submit: ({ add, remove }) => api.componentTags({
      names: targets.map((c) => c.name),
      ...(add.length ? { add } : {}),
      ...(remove.length ? { remove } : {}),
    }),
    onDone: async () => {
      selected.clear();
      try { state.components = await api.components(); } catch { /* keep the current list */ }
      paint();
    },
  });
}



/* ---------------------------------------------------------------- cards */

/** Description with an explicit "Show more": two clamped lines left touch users no way to read the
 *  rest (a hover title is not available on a phone). The button exists in the DOM so keyboard users
 *  can reach it, but stays hidden until the measure after paint proves the text is cut. */
function descriptionBlock(description) {
  const wrap = h('div.comp-card__descwrap');
  const desc = h('div.comp-card__desc', { title: description }, description);
  const btn = h('button.comp-card__more', {
    type: 'button',
    hidden: true,
    'aria-expanded': 'false',
    onclick: (e) => {
      e.stopPropagation();               // the card itself opens the release dialog
      const open = wrap.classList.toggle('is-open');
      btn.textContent = open ? t('Show less') : t('Show more');
      btn.setAttribute('aria-expanded', String(open));
    },
    onkeydown: (e) => e.stopPropagation(),
  }, t('Show more'));
  wrap.append(desc, btn);
  return wrap;
}

function isEmptyValue(value) {
  return value === null || value === undefined || value === ''
    || (Array.isArray(value) && !value.length)
    || (typeof value === 'object' && !Array.isArray(value) && !Object.keys(value).length);
}

/** The template a component follows, from the page-level cache (no per-card request). */
function templateOf(comp) {
  const id = comp?.template?.id;
  if (!id) return null;
  return (state.componentTemplates || []).find((tpl) => tpl.id === id) || null;
}

/** How a stored value reads on a card: option labels for selects, not raw values. */
function displayValue(field, value) {
  if (field.type === 'checkbox') return value ? t('Yes') : t('No');
  if (field.type === 'multiselect' || field.type === 'tags') {
    const list = Array.isArray(value) ? value : [];
    const labels = list.map((v) => {
      const hit = (field.options || []).find((o) => o.value === v);
      return hit ? (hit.label || hit.value) : v;
    });
    return labels.join(', ');
  }
  if (field.type === 'select' || field.type === 'radio') {
    const hit = (field.options || []).find((o) => o.value === value);
    return hit ? (hit.label || hit.value) : String(value);
  }
  if (field.type === 'json') return JSON.stringify(value);
  return String(value);
}

/**
 * The fields marked "show on card", at most four, plus a "N required empty" hint.
 *
 * Four is a layout decision: cards are compared by eye across a row, and a card that grows
 * by ten chips makes the grid unreadable. Everything else stays one click away in Edit.
 */
function customBlock(comp) {
  const tpl = templateOf(comp);
  if (!tpl) return null;
  const shown = [];
  for (const field of tpl.fields || []) {
    if (!field.show_on_card) continue;
    const value = (comp.custom || {})[field.key];
    if (isEmptyValue(value)) continue;
    shown.push({ label: field.label, text: displayValue(field, value) });
  }
  const issues = (comp.custom_issues || []).length;
  if (!shown.length && !issues) return null;

  const head = shown.slice(0, 4);
  const rest = shown.slice(4);
  return h('div.comp-card__custom',
    ...head.map((item) => h('span.chip', { title: `${item.label}: ${item.text}` },
      h('span.subtle', `${item.label} `), item.text)),
    rest.length
      ? h('span.chip', { title: rest.map((i) => `${i.label}: ${i.text}`).join('\n') },
          `+${rest.length}`)
      : null,
    issues
      ? h('span.chip.chip--warn', {
        title: (comp.custom_issues || []).map((i) => i.label).join(', '),
      }, t('{p0} required empty', { p0: issues }))
      : null);
}

export function ComponentCard(comp) {
  const last = comp.last_release;
  const card = h('div', {
    class: 'comp-card',
    'data-key': comp.name,
    tabindex: '0',
    role: 'button',
    'aria-label': t('Release {p0}', { p0: comp.display || comp.name }),
    onclick: () => openRelease(comp),
    onkeydown: (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openRelease(comp); }
    },
  },
    h('div.comp-card__head',
      h('div.comp-card__ident',
        ComponentIcon(comp),
        h('div',
          h('div.comp-card__title', comp.display || comp.name),
          h('div.comp-card__name', comp.name))),
      last?.status ? StatusBadge(last.status) : h('span.chip', t('Not released'))),
    comp.description ? descriptionBlock(comp.description) : null,
    customBlock(comp),
    h('div.comp-card__versions',
      VersionBadge({
        label: t('Current version'),
        version: comp.last_version || '—',
        tone: 'neutral',
        hint: last ? t('Last release: {p0} ({p1})', { p0: last.version, p1: last.env }) : t('No releases yet; showing default_version from the YAML'),
      }),
      VersionBadge({
        label: t('Next version'),
        version: comp.next_version || '—',
        tone: 'brand',
        hint: t('Default version when creating a release (last version +1 patch)'),
      })),
    h('div.comp-card__last',
      last
        ? h('span', {}, t('Last released '), h('span', { class: 'mono' }, last.version),
          ' · ', last.env, ' · ', TimeText(last.created_at))
        : h('span.subtle', t('No releases yet'))),
    (comp.tags || []).length
      ? h('div.comp-card__tags', ...comp.tags.map((tag) => h('span.chip', `#${tag}`)))
      : null,
    h('div.comp-card__pipes',
      ...(comp.pipelines || []).map((p) => h('span.chip', {
        title: p.default ? t('Default pipeline: preselected when you release from the card') : '',
      },
        p.default ? h('span.chip__star', '★') : null,
        h('span', p.name || p.path || '?'),
        EnvChip(p.env))),
      // Warn prominently when a pipeline with step.inputs is bound; otherwise you only learn about the form after opening
      (comp.pipelines || []).some((p) => GATED_WORKFLOWS.has(p.name))
        ? h('span.chip.chip--accent', { title: t('This component\'s pipeline has an input-gate step and will pause for input') },
            t('Input gate'))
        : null),
    h('div.comp-card__foot',
      h('button.btn.btn--primary.btn--sm', { onclick: (e) => { e.stopPropagation(); openRelease(comp); } }, t('Release')),
      h('button.btn.btn--sm', {
        onclick: (e) => { e.stopPropagation(); openHistory(comp); },
      }, t('History')),
      ...(isAdmin() ? [
        h('button.btn.btn--sm', {
          onclick: (e) => { e.stopPropagation(); openEditComponent(comp); },
          title: t('Edit metadata (display name / description / repo / owner / default version)'),
        }, t('Edit')),
        h('button.btn.btn--sm', {
          onclick: (e) => { e.stopPropagation(); openPipelineEditor(comp); },
          title: t('Edit pipelines for {p0}', { p0: comp.name }),
        }, t('Choose pipelines')),
      ] : [])));

  return card;
}

function updateComponentCard(node, comp) {
  const fresh = ComponentCard(comp);
  node.className = fresh.className;
  node.onclick = fresh.onclick;
  mount(node, ...Array.from(fresh.childNodes));
}

function openHistory(comp) {
  Object.assign(state.releasesFilter, { component: comp.name, status: '', env: '' });
  // The pager records itself in the URL, and the route below carries none: landing on page 1.
  navigate('/releases');
}

/* ---------------------------------------------------------------- export / delete */

/**
 * Download the component as yml text.
 *
 * Export only: the text is rendered from the row and never read back. It is useful as a
 * template or to carry a definition into another application (which creates it through the
 * API, not by dropping a file into a directory).
 */
async function exportComponentYaml(comp) {
  try {
    const res = await api.exportComponent(comp.name);
    const text = (res && res.raw) || '';
    // <a download> rather than window.open: the latter gets blocked as a popup
    const url = URL.createObjectURL(new Blob([text], { type: 'text/yaml' }));
    const a = h('a', { href: url, download: `${comp.name}.yml`, style: { display: 'none' } });
    document.body.appendChild(a);
    a.click();
    a.remove();
    // Revoking in the same tick cancels the download in some browsers; one second is plenty
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(t('Exported {p0}', { p0: `${comp.name}.yml` }), { kind: 'success' });
  } catch (e) {
    toast(e.message || t('Export failed'), { kind: 'error' });
  }
}

/** Export every component of this application: choose JSON (full records) or CSV (spreadsheet). */
function openExportDialog() {
  const total = (state.components || []).length;
  let format = 'json';
  const body = h('div.stack',
    h('div.subtle',
      t('Export all {p0} components with their metadata, labels, custom values, pipeline bindings and versions.',
        { p0: total })),
    h('label.row', { style: { cursor: 'pointer', gap: '8px' } },
      h('input', {
        type: 'radio', name: 'component-export-format', value: 'json', checked: true,
        onchange: () => { format = 'json'; },
      }),
      h('span', t('JSON — full component records'))),
    h('label.row', { style: { cursor: 'pointer', gap: '8px' } },
      h('input', {
        type: 'radio', name: 'component-export-format', value: 'csv',
        onchange: () => { format = 'csv'; },
      }),
      h('span', t('CSV — one row per component (opens in a spreadsheet)'))));
  Modal({
    title: t('Export components'),
    body,
    width: '460px',
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Export'), kind: 'primary', busyLabel: t('Exporting…'),
        onClick: async ({ close }) => {
          await downloadAllComponents(format);
          close();
        },
      },
    ],
  });
}

/** Download all components as one file. `format` is 'json' or 'csv'. */
async function downloadAllComponents(format) {
  try {
    const res = await api.exportComponents(format);
    // JSON is parsed by the client; CSV arrives as plain text under `raw`.
    const text = format === 'csv'
      ? ((res && typeof res.raw === 'string') ? res.raw : '')
      : JSON.stringify(res, null, 2);
    const mime = format === 'csv'
      ? 'text/csv;charset=utf-8' : 'application/json;charset=utf-8';
    const app = state.applicationId || 'default';
    const filename = `components-${app}.${format}`;
    const url = URL.createObjectURL(new Blob([text], { type: mime }));
    const a = h('a', { href: url, download: filename, style: { display: 'none' } });
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(t('Exported {p0}', { p0: filename }), { kind: 'success' });
  } catch (e) {
    toast(e.message || t('Export failed'), { kind: 'error' });
  }
}

/**
 * Delete flow, shared by the "bind pipelines" and "edit" modals.
 *
 * Two steps on purpose: a component that already has releases is refused with 409 and the count,
 * and only an explicit second confirmation forces it. Deleting the row removes the component;
 * there is no file to clean up any more.
 */
async function deleteComponentFlow(comp, { close, setBusy, showError }) {
  const ok = await confirmDialog({
    title: t('Delete component {p0}?', { p0: comp.display || comp.name }),
    message: t('The component is removed. Releases already recorded stay in the release evidence.'),
    confirmLabel: t('Delete'),
  });
  if (!ok) return;
  setBusy(true);
  try {
    await api.deleteComponent(comp.name, false);
  } catch (e) {
    if (e.status !== 409) { setBusy(false); showError(e.message); return; }
    const n = (e.details && e.details.releases) || '';
    const forced = await confirmDialog({
      title: t('Delete anyway?'),
      message: t('{p0} release(s) still reference this component; their history would point at a component that no longer exists.', { p0: n }),
      confirmLabel: t('Delete anyway'),
    });
    if (!forced) { setBusy(false); return; }
    try {
      await api.deleteComponent(comp.name, true);
    } catch (e2) { setBusy(false); showError(e2.message); return; }
  }
  close();
  toast(t('Component {p0} deleted', { p0: comp.name }), { kind: 'success' });
  state.components = await api.components();
  paint();
}

/* ---------------------------------------------------------------- bind pipelines */

/**
 * Component ↔ pipeline binding editor.
 *
 * Saving replaces the binding rows wholesale. This only affects **the next release**: a running
 * run holds the workflow already parsed in memory, and releases store no binding snapshot, so
 * changing bindings never retroactively touches anything running or archived.
 */
export function openPipelineEditor(comp) {
  const rows = (comp.pipelines || []).map((p) => ({
    id: p.id || '',
    name: p.name || '',
    path: p.path || '',
    env: p.env || 'default',
    display: p.display || '',
    params: { ...(p.params || {}) },
    // Default binding: the one preselected when starting a release (at most one; otherwise the first in list order)
    default: Boolean(p.default),
  }));
  if (!rows.length) {
    rows.push({
      id: 'p1',
      name: (ALL_WORKFLOWS[0] && ALL_WORKFLOWS[0].name) || '',
      path: '', env: 'default', display: '', params: {}, default: true,
    });
  }

  /** Binding id for a new row: p1, p2… the first unused one */
  const nextPipeId = () => {
    const used = new Set(rows.map((r) => r.id));
    let n = rows.length + 1;
    while (used.has(`p${n}`)) n += 1;
    return `p${n}`;
  };

  const err = h('div.field__error');
  const rowsHost = h('div.pipe-rows');
  const forms = [];

  const varsOf = (wfName) => {
    const wf = ALL_WORKFLOWS.find((w) => w.name === wfName);
    return (wf && wf.vars) || {};
  };

  function valueOf(i) {
    const r = rows[i];
    if (r.path) return `path:${r.path}`;
    return r.name ? `name:${r.name}` : '';
  }

  function row(i) {
    const r = rows[i];
    const paramsHost = h('div');
    const putParams = () => {
      forms[i] = ParamsForm({ vars: varsOf(r.name), value: r.params || {} });
      mount(paramsHost, forms[i]);
    };
    putParams();

    // The parameter block collapses: with several bindings, expanding a full parameter table per row
    // turns the modal into a long sheet you cannot scroll to the bottom of (the second row's "env" is unfindable).
    // With a single binding it stays expanded — parameters are then the main reason to open this modal.
    const paramCount = Object.keys(r.params || {}).length;
    const expanded = rows.length === 1 ? true : Boolean(r._open);

    // The empty option is required: a newly added row has an empty r.name, and if the select fell back
    // to the first workflow it would look "already chosen" while saving says "choose a pipeline" — the form would lie.
    const options = [h('option', { value: '' }, t('— Select a pipeline —'))];
    if (valueOf(i) === '') options[0].selected = true;
    for (const w of ALL_WORKFLOWS) {
      const o = h('option', { value: `name:${w.name}` }, w.name);
      if (valueOf(i) === `name:${w.name}`) o.selected = true;
      options.push(o);
    }
    // Path-bound pipelines are not in the dropdown; add an entry so it does not look "unselected" and get changed by mistake
    if (r.path) {
      options.push(h('option', { value: `path:${r.path}`, selected: true },
        t('{p0} (by file path)', { p0: r.path })));
    }

    return h('div.pipe-row',
      h('div.pipe-row__main',
        // Leading radio: the default pipeline — preselected when starting a release
        h('label.pipe-row__default', {
          title: r.default ? t('This is the default pipeline (preselected when starting a release)') : t('Set as default pipeline (preselected when starting a release)'),
        },
          h('input', {
            type: 'radio',
            name: 'clearflight-default-pipe',
            checked: r.default,
            'aria-label': t('Set as default pipeline'),
            onchange: () => {
              rows.forEach((x, j) => { x.default = (i === j); });
              paintRows();
            },
          })),
        h('label.pipe-mini',
          h('span', t('Pipelines')),
          h('select.select.select--sm', {
            onchange: (e) => {
              const v = e.target.value || '';
              if (v.startsWith('path:')) { r.path = v.slice(5); r.name = ''; } else { r.name = v.slice(5); r.path = ''; }
              putParams();  // parameter fields follow the pipeline
            },
          }, ...options)),
        // "Label" is not an environment dimension: it may be empty or repeat; it is purely for humans
        h('label.pipe-mini',
          h('span', t('Label (optional)')),
          h('input.input.input--sm', {
            value: r.env === 'default' ? '' : r.env,
            placeholder: t('Optional'),
            title: t('Only distinguishes multiple bindings of one component; does not affect where it deploys'),
            oninput: (e) => { r.env = e.target.value; },
          })),
        h('label.pipe-mini',
          h('span', t('Display name')),
          h('input.input.input--sm', {
            value: r.display, placeholder: t('Optional'),
            oninput: (e) => { r.display = e.target.value; },
          })),
        h('button.btn.btn--sm.btn--ghost', {
          onclick: () => { rows.splice(i, 1); paintRows(); },
          title: t('Remove this binding'),
        }, '✕')),
      r.path
        ? h('div.field__hint', t('Bound by file path: parameters are not edited here and are kept as-is'))
        : h('details.pipe-row__params', {
            open: expanded,
            ontoggle: (e) => { r._open = e.target.open; },
          },
            h('summary', paramCount ? t('Run parameters · {p0}', { p0: paramCount }) : t('Run parameters (workflow defaults)')),
            paramsHost));
  }

  function paintRows() {
    forms.length = 0;
    mount(rowsHost, ...rows.map((_, i) => row(i)));
  }

  /** Read the form and validate what the frontend can; return null on failure and put the reason in err. */
  function read() {
    const out = rows.map((r, i) => {
      const got = forms[i] ? forms[i].__getValue() : null;
      return {
        id: r.id,
        name: (r.name || '').trim(),
        path: (r.path || '').trim(),
        env: (r.env || '').trim() || 'default',
        display: (r.display || '').trim(),
        params: (got && got.ok) ? got.params : (r.params || {}),
        default: Boolean(r.default),
      };
    });
    if (!out.length) { err.textContent = t('Keep at least one pipeline'); return null; }
    for (const [i, p] of out.entries()) {
      if (!p.name && !p.path) { err.textContent = t('Row {p0}: select a pipeline', { p0: i + 1 }); return null; }
    }
    // No longer validates duplicate "env": env is just a label, and two different pipelines both empty become default
    return out;
  }

  paintRows();

  Modal({
    title: t('Choose pipelines · {p0}', { p0: comp.display || comp.name }),
    // Inline width would override .modal's `min(640px, 100%)`; set it back on narrow screens
    width: 'min(720px, 100%)',
    body: h('div.stack',
      h('div.row', h('span.chip', comp.name)),
      h('div.field__hint',
        t('A component can bind any number of pipelines, told apart by an optional label (labels may be blank or repeated; purely for humans).'),
        t('The dot marks the "default" pipeline, preselected when starting a release; changes apply to the next release.')),
      rowsHost,
      h('button.btn.btn--sm', {
        onclick: () => {
          // Collapse existing rows when adding one: otherwise the first row's parameter table stays
          // open and the new row is pushed out of view, looking like "the click did nothing"
          rows.forEach((r) => { r._open = false; });
          rows.push({
            id: nextPipeId(), name: '', path: '', env: '', display: '', params: {}, default: false,
          });
          paintRows();
        },
      }, t('+ Add binding')),
      h('div.alert.alert--info',
        t('Saving affects the next release only. A running release keeps the pipeline it started with.')),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      { label: t('Export yml'), onClick: () => exportComponentYaml(comp) },
      {
        // The row is the component: deleting it is the only way to remove one.
        label: t('Delete component'), kind: 'danger',
        onClick: (ui) => deleteComponentFlow(comp, ui),
      },
      {
        label: t('Save'), kind: 'primary',
        onClick: async ({ close }) => {
          const pipes = read();
          if (!pipes) return;
          err.textContent = '';
          try {
            await api.updateComponentPipelines(comp.name, {
              pipelines: pipes,
              expected_mtime_ns: comp.mtime_ns || undefined,
            });
            toast(t('Pipeline bindings for {p0} updated', { p0: comp.name }), { title: t('Saved'), kind: 'success' });
            close();
            state.components = await api.components();
            paint();
          } catch (e) {
            const msg = e.status === 409
              ? t('The component was changed elsewhere; refresh and try again')
              : (e.message || t('Save failed'));
            err.textContent = msg;
            toast(msg, { kind: 'error' });
          }
        },
      },
    ],
  });
}

/* ---------------------------------------------------------------- release modal */

/**
 * Release modal.
 *
 * One component can bind several pipelines (the same workflow bound multiple times, or different workflows),
 * so "which pipeline to release" must be an explicit choice — env cannot act as a proxy as it used to:
 * with a single binding env is always default, and the user neither sees nor picks a workflow.
 *
 * The picker lists **bindings** (value is the binding id, not env) and preselects the one marked `default: true`;
 * without a mark it takes the first (old component behaviour unchanged). A button next to it sets the current one as default.
 */
/**
 * New component: fill in only what "people know, git does not".
 *
 * The branch and default version are probed server-side with `git ls-remote` (default branch + highest semver tag),
 * so the form has no such fields — entering them would only disagree with the repository.
 */
/* ---------------------------------------------------------------- edit component */

/**
 * Edit component metadata (display name / description / repo / owner / default version).
 *
 * The component name is read-only: it is the file name and the reference key in the release ledger; renaming
 * means a different component and past releases would no longer match. Create a new one to rename.
 */
async function openEditComponent(comp) {
  const err = h('div.field__error');
  const displayInput = h('input.input', { value: comp.display || '', maxlength: 120 });
  const descInput = h('input.input', { value: comp.description || '', maxlength: 500 });
  const repoInput = h('input.input', { value: comp.repo || '', maxlength: 2048 });
  const ownerInput = h('input.input', { value: comp.owner || '', maxlength: 64 });
  const versionInput = h('input.input', { value: comp.default_version || '', maxlength: 64 });
  const buildFileInput = h('input.input', {
    value: comp.build_file || '', maxlength: 200, placeholder: 'pom.xml',
  });

  let templates = state.componentTemplates || [];
  if (!templates.length) {
    try { templates = await api.componentTemplates(); state.componentTemplates = templates; } catch { templates = []; }
  }
  const customHost = h('div.stack');
  let schemaForm = null;

  const paintCustom = (value) => {
    clear(customHost);
    schemaForm = null;
    const tpl = templates.find((x) => x.id === templateSelect.value);
    if (!tpl) {
      customHost.appendChild(h('span.field__hint',
        t('No template: the component keeps its values but no longer renders a custom form.')));
      return;
    }
    if (!(tpl.fields || []).length) {
      customHost.appendChild(h('span.field__hint', t('This template has no fields yet.')));
      return;
    }
    schemaForm = SchemaForm({ fields: tpl.fields, value: value || {} });
    customHost.appendChild(schemaForm);
  };

  const currentTemplate = comp.template?.id || '';
  const templateSelect = h('select.select', {
    onchange: () => {
      // Keep what the user already typed when switching; the server validates the result
      const typed = schemaForm ? schemaForm.__getValue().values : comp.custom;
      paintCustom(typed);
    },
  },
    h('option', { value: '' }, t('No template')),
    ...templates.map((tpl) => h('option', {
      value: tpl.id, selected: tpl.id === currentTemplate,
    }, tpl.display || tpl.name)));
  paintCustom(comp.custom || {});

  // The label carries its explanation as a "?" — one helper so every field in both dialogs behaves alike
  const field = (label, input, hint) => h('label.field',
    h('span.field__label', label, FieldHint(hint)), input);

  Modal({
    title: t('Edit component {p0}', { p0: comp.name }),
    width: 'min(520px, 100%)',
    body: h('div.stack',
      field(t('Component name'),
        h('input.input', { value: comp.name, disabled: 'disabled' }),
        t('The component name is the key referenced by releases; it cannot be changed')),
      field(t('Display name'), displayInput, t('Leave empty to show the component name')),
      field(t('Summary'), descInput),
      field(t('Code repository'), repoInput,
        t('Only the URL is stored; branch and tags are read live when you open the component')),
      field(t('Build file'), buildFileInput,
        t('Build file path relative to the repository root (pom.xml, package.json, build.gradle, Cargo.toml, pyproject.toml, Chart.yaml, *.csproj, Dockerfile, version.txt…); read to suggest the version at release time')),
      field(t('Owner'), ownerInput),
      field(t('Default version'), versionInput,
        t('Initial version for new releases; leaving it empty falls back to 0.1.0')),
      h('div.field',
        h('span.field__label', t('Component template'),
          FieldHint(t('Changing the template keeps values whose key the new template still declares.'))),
        templateSelect),
      h('div.field',
        h('span.field__label', t('Custom fields')),
        customHost),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      { label: t('Export yml'), onClick: () => exportComponentYaml(comp) },
      {
        // The row is the component: deleting it is the only way to remove one.
        label: t('Delete component'), kind: 'danger',
        onClick: (ui) => deleteComponentFlow(comp, ui),
      },
      {
        label: t('Save'), kind: 'primary',
        onClick: async ({ close }) => {
          err.textContent = '';
          if (!versionInput.value.trim()) {
            err.textContent = t('Default version cannot be empty');
            return;
          }
          try {
            const collected = schemaForm ? schemaForm.__getValue() : { ok: true, values: {} };
            if (!collected.ok) {
              err.textContent = t('Some custom values are invalid; check the highlighted fields');
              return;
            }
            await api.updateComponent(comp.name, {
              display: displayInput.value.trim(),
              description: descInput.value.trim(),
              repo: repoInput.value.trim(),
              owner: ownerInput.value.trim(),
              default_version: versionInput.value.trim(),
              build_file: buildFileInput.value.trim(),
              template: templateSelect.value,
              custom: collected.values,
              expected_mtime_ns: comp.mtime_ns || undefined,
            });
            toast(t('{p0} has been updated', { p0: comp.display || comp.name }),
              { title: t('Saved'), kind: 'success' });
            close();
            state.components = await api.components();
            paint();
          } catch (e) {
            if (e.status === 422 && schemaForm) schemaForm.__setErrors(schemaFieldErrors(e));
            const msg = e.status === 409
              ? t('The component was changed elsewhere; refresh and try again')
              : (e.message || t('Save failed'));
            err.textContent = msg;
            toast(msg, { kind: 'error' });
          }
        },
      },
    ],
  });
}

async function openCreateComponent() {
  const err = h('div.field__error');

  const nameInput = h('input.input', {
    placeholder: 'payment-api',
    autocomplete: 'off',
    maxlength: 64,
    oninput: (e) => {
      // Warn only, do not rewrite the value: silently lowercasing makes people think they created the wrong thing
      const bad = e.target.value && !/^[a-z0-9][a-z0-9._-]{0,63}$/.test(e.target.value);
      e.target.classList.toggle('is-invalid', !!bad);
      err.textContent = bad
        ? t('Component name may only contain lowercase letters, digits, . / - / _ and must start with a letter or digit')
        : '';
    },
  });
  const displayInput = h('input.input', { placeholder: t('Optional; defaults to the component name'), maxlength: 120 });
  const descInput = h('input.input', { placeholder: t('One line describing what it does'), maxlength: 500 });
  const repoInput = h('input.input', {
    placeholder: 'https://git.example.com/team/payment-api.git',
    maxlength: 2048,
  });
  const ownerInput = h('input.input', { placeholder: t('Team or owner, optional'), maxlength: 64 });
  const buildFileInput = h('input.input', {
    placeholder: 'pom.xml', maxlength: 200,
  });

  /* Template + its fields. The select is populated from the page-level cache, with a fallback
     request for the case where the page was opened before any template existed. */
  let templates = state.componentTemplates || [];
  if (!templates.length) {
    try { templates = await api.componentTemplates(); state.componentTemplates = templates; } catch { templates = []; }
  }
  const customHost = h('div.stack');
  let schemaForm = null;

  const defaultsOf = (tpl) => {
    const value = {};
    for (const f of tpl.fields || []) if (f.default != null) value[f.key] = f.default;
    return value;
  };

  const paintCustom = () => {
    clear(customHost);
    schemaForm = null;
    const tpl = templates.find((x) => x.id === templateSelect.value);
    if (!tpl) {
      customHost.appendChild(h('span.field__hint',
        t('No template: the component carries only the standard fields.')));
      return;
    }
    if (!(tpl.fields || []).length) {
      customHost.appendChild(h('span.field__hint', t('This template has no fields yet.')));
      return;
    }
    schemaForm = SchemaForm({ fields: tpl.fields, value: defaultsOf(tpl) });
    customHost.appendChild(schemaForm);
  };

  const templateSelect = h('select.select', {
    onchange: () => paintCustom(),
  },
    h('option', { value: '' }, t('No template')),
    ...templates.map((tpl) => h('option', { value: tpl.id }, tpl.display || tpl.name)));
  paintCustom();

  // Choose pipelines: at least one. The first usable workflow is preselected.
  let wfs = state.workflows || [];
  if (!wfs.length) {
    try { wfs = await api.workflows(); state.workflows = wfs; } catch { wfs = []; }
  }
  const rows = [{ name: wfs[0] ? wfs[0].name : '', display: '' }];
  const rowsHost = h('div.stack');

  const wfOptions = (current) => wfs.map((w) => {
    const o = h('option', { value: w.name }, w.display ? `${w.display}（${w.name}）` : w.name);
    if (w.name === current) o.selected = true;
    return o;
  });

  const paintRows = () => {
    rowsHost.replaceChildren(...rows.map((r, i) => h('div.row.row--wrap',
      h('select.select.select--sm', {
        style: { minWidth: '200px' },
        onchange: (e) => { r.name = e.target.value; },
      }, ...wfOptions(r.name)),
      h('input.input.input--sm', {
        placeholder: t('Display name (optional)'),
        style: { minWidth: '150px', flex: '1 1 150px' },
        value: r.display,
        oninput: (e) => { r.display = e.target.value; },
      }),
      rows.length > 1
        ? h('button.btn.btn--sm.btn--icon', {
          type: 'button',
          title: t('Unbind'),
          onclick: () => { rows.splice(i, 1); paintRows(); },
        }, '×')
        : null)));
  };
  paintRows();

  const body = h('div.stack',
    h('label.field',
      h('span.field__label', t('Component name'),
        FieldHint(t('Lowercase letters, digits, . / - / _ ; it is the file name and cannot be changed later'))),
      nameInput),
    h('label.field',
      h('span.field__label', t('Display name')),
      displayInput),
    h('label.field',
      h('span.field__label', t('Summary')),
      descInput),
    h('label.field',
      h('span.field__label', t('Repository (optional)'),
        FieldHint(t('Only the URL is stored; branch and tags are read live when you open the component — creating one never touches git'))),
      repoInput),
    h('label.field',
      h('span.field__label', t('Build file (optional)'),
        FieldHint(t('Build file path relative to the repository root (pom.xml, package.json, build.gradle, Cargo.toml, pyproject.toml, Chart.yaml, *.csproj, Dockerfile, version.txt…); read to suggest the version at release time'))),
      buildFileInput),
    h('label.field',
      h('span.field__label', t('Owner (optional)')),
      ownerInput),
    h('div.field',
      h('span.field__label', t('Component template'),
        FieldHint(t('Extra fields defined by an administrator for this application. They describe the component; they do not change what a release runs.'))),
      templateSelect),
    h('div.field',
      h('span.field__label', t('Custom fields')),
      customHost),
    h('div.field',
      h('span.field__label', t('Bound pipelines'),
        FieldHint(t('At least one; you can change it later from “Choose pipelines” on the card'))),
      rowsHost,
      h('button.btn.btn--sm', {
        type: 'button',
        onclick: () => { rows.push({ name: wfs[0] ? wfs[0].name : '', display: '' }); paintRows(); },
      }, t('+ Add another'))),
    err);

  Modal({
    title: t('New component'),
    width: 'min(560px, 100%)',
    body,
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Create'), kind: 'primary',
        onClick: async ({ close }) => {
          const name = nameInput.value.trim();
          if (!name) { err.textContent = t('Please enter a component name'); return; }
          if (!/^[a-z0-9][a-z0-9._-]{0,63}$/.test(name)) {
            err.textContent = t('Component name may only contain lowercase letters, digits, . / - / _ and must start with a letter or digit');
            return;
          }
          const pipes = rows
            .map((r) => ({ name: r.name || '', display: (r.display || '').trim() }))
            .filter((r) => r.name);
          if (!pipes.length) { err.textContent = t('Choose at least one pipeline'); return; }

          const collected = schemaForm ? schemaForm.__getValue() : { ok: true, values: {} };
          if (!collected.ok) {
            err.textContent = t('Some custom values are invalid; check the highlighted fields');
            return;
          }

          try {
            await api.createComponent({
              name,
              display: displayInput.value.trim(),
              description: descInput.value.trim(),
              repo: repoInput.value.trim(),
              owner: ownerInput.value.trim(),
              build_file: buildFileInput.value.trim(),
              template: templateSelect.value,
              custom: collected.values,
              pipelines: pipes,
            });
            close();
            // The repo is not probed at creation, so only the component name is known — no version/branch to report
            toast(t('Component {p0} created', { p0: name }), { kind: 'success' });
            await load({ silent: true });
          } catch (ex) {
            if (ex.status === 422 && schemaForm) schemaForm.__setErrors(schemaFieldErrors(ex));
            err.textContent = ex.message;
          }
        },
      },
    ],
  });
}

export async function openRelease(comp) {
  const pipes = comp.pipelines || [];
  if (!pipes.length) {
    toast(t('Component {p0} has no pipeline yet; use "Choose pipelines" on its card to add one', { p0: comp.name }),
      { title: t('Cannot release'), kind: 'error' });
    return;
  }

  // A binding's identity is its id (the backend guarantees one); env is just a label that may repeat, often as default
  const idOf = (p) => p.id || p.env || '';
  const envOf = (p) => p.env || 'default';
  const defaultPipe = pipes.find((p) => p.default) || pipes[0];

  const form = {
    pipeId: idOf(defaultPipe),
    env: envOf(defaultPipe),
    // No computed guess here: the version comes from the component's build file on the selected
    // branch (read below). Until it arrives the box stays empty instead of showing a
    // "last version +1 patch" value that may not match the repository at all.
    version: '',
    branch: '',
  };
  let versionTouched = false;

  const err = h('div.field__error');
  // Policy must be re-checked when the pipeline changes. The real implementation is defined below; it must be
  // declared before applyPipe's first call, otherwise `let` hits the TDZ.
  let refreshPolicy = () => {};
  const versionErr = h('div.field__error');
  const versionInput = h('input.input', {
    value: form.version,
    maxlength: 64,
    oninput: (e) => {
      versionTouched = true;
      form.version = e.target.value;
      const v = form.version.trim();
      versionErr.textContent = (v && !VERSION_RE.test(v))
        ? t('Version may only contain letters, digits, . _ + - (max 64)') : '';
    },
  });
  // Parameter form (UI-P0-2): fields come from the pipeline's workflow vars; values prefill the pipeline's params
  const paramsHost = h('div');
  let paramsForm = null;
  const pipeInfo = h('div.field__hint');
  // Gate hint bar: follows the selected pipeline and says whether it will stop for form entry
  const gateInfo = h('div.alert.alert--info');

  // Both the gate steps and the parameter fields need the workflow summary; cache by name to avoid repeat requests
  const wfCache = new Map();
  const wfOf = async (wfName) => {
    if (!wfName) return null;
    if (!wfCache.has(wfName)) {
      try {
        const wfs = await api.workflows();
        const wf = (wfs.items || wfs || []).find((x) => x.name === wfName) || null;
        wfCache.set(wfName, wf);
      } catch { wfCache.set(wfName, null); }
    }
    return wfCache.get(wfName);
  };

  /** Currently selected binding (located by id — two bindings may both have env default). */
  const currentPipe = () => pipes.find((p) => idOf(p) === form.pipeId) || pipes[0];

  /* Workflow var defaults may be templates referencing component metadata, e.g.
     `jenkins_url: "{{ component_meta.custom.jenkins_url }}"`. The server renders them at run
     time, but the release dialog should show the resolved values instead of leaving the input
     blank with the raw template as placeholder. Only simple `{{ path }}` / `{{ path | default('x') }}`
     expressions are resolved here; anything else stays a runtime-only template. */
  let currentVars = {};
  const metaContext = () => {
    const branch = form.branch || comp.branch || '';
    return {
      version: form.version,
      component: comp.name,
      env: form.env,
      branch,
      component_meta: { name: comp.name, branch, custom: comp.custom || {} },
    };
  };
  const lookupMetaPath = (ctx, path) => path.split('.')
    .reduce((o, k) => (o !== null && typeof o === 'object' ? o[k] : undefined), ctx);
  const renderMetaTemplate = (tpl, ctx) => {
    let unresolved = false;
    const out = tpl.replace(/\{\{([\s\S]*?)\}\}/g, (_m, rawExpr) => {
      let expr = rawExpr.trim();
      let fallback;
      const withDefault = expr.match(/^([\w.]+)\s*\|\s*default\(\s*(['"])([\s\S]*?)\2(?:\s*,\s*true\s*)?\)$/);
      if (withDefault) {
        expr = withDefault[1];
        fallback = withDefault[3];
      } else if (!/^[\w.]+$/.test(expr)) {
        unresolved = true;
        return '';
      }
      const val = lookupMetaPath(ctx, expr);
      if (val === undefined || val === null) {
        if (fallback !== undefined) return fallback;
        return '';
      }
      return typeof val === 'object' ? JSON.stringify(val) : String(val);
    });
    return unresolved ? undefined : out;
  };
  const resolvedVarDefaults = (vars) => {
    const ctx = metaContext();
    const out = {};
    for (const [k, v] of Object.entries(vars || {})) {
      if (typeof v !== 'string' || !v.includes('{{')) continue;
      const resolved = renderMetaTemplate(v, ctx);
      if (resolved !== undefined && resolved !== '') out[k] = resolved;
    }
    return out;
  };
  const refreshMetaPrefills = () => {
    if (!paramsForm) return;
    const fixed = (currentPipe() || {}).params || {};
    const next = resolvedVarDefaults(currentVars);
    for (const k of Object.keys(fixed)) delete next[k];
    paramsForm.__applyPrefills(next);
  };

  // The "set as default" next to the dropdown: solid star and disabled when this one is already default
  const defaultBtn = h('button.btn.btn--sm.btn--ghost', {
    type: 'button',
    onclick: async (e) => {
      e.preventDefault();
      const p = currentPipe();
      if (!p || p.default) return;
      const label = p.display || p.name || p.path || idOf(p);
      defaultBtn.disabled = true;
      try {
        const out = await api.setDefaultPipeline(comp.name, { id: idOf(p) });
        // The server clears the flag on the other entries; align the local copy with what it returns
        for (const x of pipes) x.default = false;
        const hit = (out.pipelines || []).find((x) => idOf(x) === idOf(p));
        if (hit) hit.default = true;
        p.default = true;
        comp.mtime_ns = out.mtime_ns || comp.mtime_ns;
        toast(t('Future releases of {p0} will default to “{p1}”', { p0: comp.display || comp.name, p1: label }),
          { title: t('Default pipeline updated'), kind: 'success' });
      } catch (ex) {
        toast(ex.message, { title: t('Failed to set default'), kind: 'error' });
      } finally {
        paintDefault();
      }
    },
  }, t('Set as default'));

  const defaultHint = h('div.field__hint');

  function paintDefault() {
    const p = currentPipe();
    const isDefault = Boolean(p && p.default);
    // Changing the default pipeline = changing the release definition; hidden from non-admins (403 anyway)
    defaultBtn.style.display = (pipes.length > 1 && isAdmin()) ? '' : 'none';
    defaultBtn.disabled = isDefault;
    defaultBtn.classList.toggle('is-default', isDefault);
    defaultBtn.textContent = isDefault ? t('✓ Default') : t('Set as default');
    defaultBtn.title = isDefault
      ? t('This is the default pipeline and is preselected when starting a release')
      : t('Make this the default: it will be preselected in the release dialog');
    // No extra "this is the default" line — the button already reads "✓ current default",
    // one more line would only push the modal taller.
    defaultHint.textContent = '';
  }

  const applyPipe = async (pipeId) => {
    const pipe = pipes.find((p) => idOf(p) === pipeId) || pipes[0];
    form.pipeId = idOf(pipe);
    form.env = envOf(pipe);
    paintDefault();
    const preset = pipe && pipe.params && Object.keys(pipe.params).length
      ? t(' Preset parameters: {p0}', { p0: JSON.stringify(pipe.params) })
      : '';
    pipeInfo.textContent = pipe
      ? `workflow：${pipe.name || pipe.path || '—'}${preset}`
      : '';
    // Rebuild the parameter form per pipeline: fields = the workflow's vars, initial values =
    // resolved component-metadata templates, then the pipeline's params on top.
    const wf = await wfOf(pipe?.name);
    currentVars = (wf && wf.vars) || {};
    const pipeParams = pipe?.params || {};
    const prefilled = resolvedVarDefaults(currentVars);
    for (const k of Object.keys(pipeParams)) delete prefilled[k];
    paramsForm = ParamsForm({
      vars: currentVars,
      value: { ...prefilled, ...pipeParams },
      note: t('Leave blank to keep the workflow default. version / component / env are injected by the system and cannot be overridden'),
    });
    mount(paramsHost, paramsForm);

    // When the pipeline has gate steps, default to the full manual gate and say so
    const gates = wf
      ? (wf.stages || []).flatMap((s) => s.steps || []).filter((s) => (s.inputs || []).length)
          .map((s) => ({ name: s.name, inputs: s.inputs }))
      : [];
    if (gates.length) {
      gateInfo.textContent = '';
      gateInfo.appendChild(h('span', {},
        t('This pipeline has {p0} input-gate steps: ', { p0: gates.length }),
        h('strong', gates.map((g) => g.name).join('、')),
        t('. The release pauses until you submit input on the run details page.')));
      gateInfo.style.display = '';
    } else {
      gateInfo.style.display = 'none';
    }
    // A different pipeline = a different workflow, so re-check the policy (on the first call refreshPolicy is still a no-op)
    refreshPolicy();
  };
  await applyPipe(form.pipeId);

  // Spinner + label for the async "reading" states (repository refs and build-file version).
  const loadingHint = (text) => h('span.comp-refs__hint', { 'aria-busy': 'true' },
    h('span.spinner', { 'aria-hidden': 'true' }), text);

  /* Live repo info: only when a component is opened (i.e. the release modal opens) do we ask git.
     Not at component creation, and not from the list endpoint — only here, once. */
  const refsHost = h('div.comp-refs', loadingHint(t('Reading repository…')));

  /* Release policy: check the selected pipeline. In block mode a violation disables "start release";
     warn mode only marks it yellow. Lookup failures (backend error) never block — a broken policy service must not stop releases. */
  const policyHost = h('div.stack--sm');
  let modalRef = null;

  const pickTag = (tag) => {
    const v = String(tag || '').replace(/^[vV]/, '');
    if (!v) return;
    form.version = v;
    versionInput.value = v;
    versionTouched = true;   // do not let the "suggested version" overwrite it when switching pipelines
    refreshMetaPrefills();
  };

  /* Build-file version: after the user picks a branch, read `build_file` on it and fill the
     version box. Degrades to a hint when the component has no build file or it is unreadable. */
  const buildVersionHost = h('span.comp-refs__hint');

  const fileVersionMessage = (res) => {
    if (res.error === 'no_file') return t('No build file set on this component');
    if (res.error === 'not_found') return t('{p0} not found on this branch', { p0: res.file });
    if (res.error === 'no_version') return t('No version found in {p0}', { p0: res.file });
    if (res.error === 'scm_token_missing') {
      return t('Private repository — configure an SCM token for this application');
    }
    if (res.error === 'auth_failed') {
      return t('Authentication failed — the SCM token may be invalid or expired');
    }
    if (res.error === 'unreachable' || res.error === 'timeout') {
      return t('Cannot read the repository on this branch');
    }
    return t('Cannot read the build file');
  };

  const pickBranchVersion = async (branch, { auto = false } = {}) => {
    if (!comp.build_file) {
      // Say it instead of leaving the strip blank: the version box does not prefill itself,
      // so a silent strip looks like "read it and it matched nothing".
      buildVersionHost.textContent = fileVersionMessage({ error: 'no_file' });
      return;
    }
    // Auto-read fills the version from the repository when the dialog opens; a value the user
    // has already edited by hand must never be overwritten by it.
    if (auto && versionTouched) return;
    buildVersionHost.replaceChildren(...loadingHint(t('Reading {p0}…', { p0: comp.build_file })).childNodes);
    try {
      const res = await api.componentFileVersion(comp.name, branch);
      if (res.ok && res.version) {
        buildVersionHost.textContent = `${res.file} → ${res.version}`;
        if (auto && versionTouched) return;   // edited while the read was in flight
        pickTag(res.version);
      } else {
        buildVersionHost.textContent = fileVersionMessage(res);
      }
    } catch (e) {
      buildVersionHost.textContent = e.message || t('Cannot read the build file');
    }
  };

  const paintRefs = (r) => {
    if (!r.ok) {
      const why = r.error === 'no_repo'
        ? t('No repository set — branch and tags unavailable')
        : r.error === 'bad_repo'
          ? t('Invalid repository URL — branch and tags unavailable')
          : r.error === 'scm_token_missing'
            ? t('Private repository — configure an SCM token for this application')
            : r.error === 'auth_failed'
              ? t('Authentication failed — the SCM token may be invalid or expired')
              : t('Cannot read the repository (private repo needs credentials, or the network is unreachable)');
      refsHost.replaceChildren(
        h('span.comp-refs__hint', why),
        h('button.btn.btn--sm.btn--ghost', {
          type: 'button', onclick: () => loadRefs(true),
        }, t('Retry')));
      return;
    }
    const tags = r.tags || [];
    const branches = r.branches || [];
    // A remote whose HEAD is not advertised by ls-remote still returns branches[]; the select
    // would visually show its first option while r.branch stayed empty, and the auto-read was
    // skipped because it required r.branch. Treat that first option as the selected branch.
    const branch = r.branch || branches[0] || '';
    // Kept on the form so the release request can hand the chosen branch to the run as
    // component_meta.branch.
    if (branch) form.branch = branch;
    refreshMetaPrefills();
    const branchCtl = branches.length > 0
      ? h('select.select.select--sm', {
        'aria-label': t('Branch'),
        title: t('Choose a branch, then read its build file version'),
        onchange: (e) => { form.branch = e.target.value; refreshMetaPrefills(); pickBranchVersion(e.target.value); },
      }, ...branches.map((b) => {
        const o = h('option', { value: b }, `⎇ ${b}`);
        if (b === branch) o.selected = true;
        return o;
      }))
      : h('span.chip.chip--mono', branch ? `⎇ ${branch}` : t('branch —'));
    refsHost.replaceChildren(
      h('span.comp-refs__label', t('Repository')),
      branchCtl,
      ...tags.slice(0, 8).map((tag, i) => h(`button.chip.chip--pick${i === 0 ? '.chip--latest' : ''}`, {
        type: 'button',
        title: i === 0 ? t('Latest tag — click to use it as the version') : t('Use this tag as the version'),
        onclick: () => pickTag(tag),
      }, tag)),
      ...(tags.length > 8
        ? [h('span.comp-refs__hint', t('{p0} tags in total', { p0: tags.length }))]
        : []),
      buildVersionHost,
      h('div.grow'),
      h('button.btn.btn--sm.btn--ghost', {
        type: 'button',
        title: t('Skip the 60-second cache and read the remote again'),
        onclick: () => loadRefs(true),
      }, t('Refresh')));

    // Read the default branch's build-file version as soon as the refs arrive, so the version
    // box reflects what the repository actually declares — not only after the user re-picks a
    // branch (a single-branch repository can never trigger a change event).
    if (comp.build_file && branch && !versionTouched) {
      pickBranchVersion(branch, { auto: true });
    }
  };

  /* Policy check: for the currently selected pipeline. */
  const paintPolicy = (rep) => {
    const btn = modalRef && modalRef.root.querySelector('.modal__foot .btn--primary');
    if (!rep || !rep.enforced || rep.compliant) {
      policyHost.replaceChildren();
      if (btn) { btn.disabled = false; btn.title = ''; }
      return;
    }
    const violations = rep.violations || [];
    policyHost.replaceChildren(h('div', { class: rep.blocked ? 'alert' : 'alert alert--warn' },
      h('div.stack--sm',
        h('strong', rep.blocked
          ? t('Does not meet the release policy — cannot publish')
          : t('{p0} policy warnings — none block the release', { p0: violations.length })),
        ...violations.map((v) => h('div.row.row--wrap', { style: { gap: '6px' } },
          h('span.chip', { class: v.severity === 'error' ? 'chip--warn' : '' },
            v.severity === 'error' ? t('Block') : t('Warn')),
          h('span', v.message),
          v.hint ? h('span.subtle', `· ${v.hint}`) : null)),
        rep.template
          ? h('span.subtle', t('Policy: {p0} v{p1}', {
            p0: rep.template.name, p1: rep.template.version }))
          : null)));
    if (btn) {
      btn.disabled = !!rep.blocked;
      btn.title = rep.blocked ? t('Fix the violations first, or ask a system administrator to adjust the policy') : '';
    }
  };

  const checkPolicy = async () => {
    const pipe = currentPipe();
    if (!pipe || !(pipe.name || pipe.path)) { paintPolicy(null); return; }
    policyHost.replaceChildren(h('span.comp-refs__hint', t('Checking release policy…')));
    try {
      paintPolicy(await api.workflowCompliance(pipe.name || '', pipe.path || ''));
    } catch {
      // A failing policy service must not block people: broken governance should not stop everyone from releasing
      paintPolicy(null);
    }
  };
  refreshPolicy = checkPolicy;

  const loadRefs = async (refresh) => {
    if (!comp.repo) {
      refsHost.replaceChildren(h('span.comp-refs__hint',
        t('No repository set — branch and tags unavailable')));
      return;
    }
    refsHost.replaceChildren(loadingHint(t('Reading repository…')));
    try {
      paintRefs(await api.componentRefs(comp.name, refresh));
    } catch (e) {
      refsHost.replaceChildren(
        h('span.comp-refs__hint', e.message || t('Cannot read the repository (private repo needs credentials, or the network is unreachable)')));
    }
  };

  modalRef = Modal({
    title: t('Release {p0}', { p0: comp.display || comp.name }),
    body: h('div.stack',
      h('div.row',
        h('span.chip', comp.name),
        h('span.chip', t('Current {p0}', { p0: comp.last_version || '—' }))),
      refsHost,
      h('div.field',
        h('div.row.row--between',
          h('span.field__label', t('Pipelines'),
            FieldHint(pipes.length > 1
              ? t('This component has multiple pipelines; the release runs only the selected one.')
              : t('This component has only one pipeline.'))),
          defaultBtn),
        h('select.select', {
          'aria-label': t('Select the pipeline to run'),
          onchange: (e) => applyPipe(e.target.value),
        },
          ...pipes.map((p) => {
            const env = envOf(p);
            // With several bindings append the label (only when it is not the default 'default');
            // value is the binding id — two bindings may both be called default
            const suffix = pipes.length > 1 && env !== 'default' ? `（${env}）` : '';
            const star = p.default ? '★ ' : '';
            const o = h('option', { value: idOf(p) },
              `${star}${p.display || p.name || p.path || idOf(p)}${suffix}`);
            if (idOf(p) === form.pipeId) o.selected = true;
            return o;
          })),
        defaultHint),
      pipeInfo,
      gateInfo,
      policyHost,
      h('label.field',
        h('span.field__label', t('Version'),
          FieldHint(t('Read from the build file on the selected branch; click a tag above or type your own to override'))),
        versionInput,
        versionErr),
      h('div.field', paramsHost),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Start release'), kind: 'primary',
        onClick: async ({ close }) => {
          if (!form.version.trim()) { err.textContent = t('Enter a version'); return; }
          if (!VERSION_RE.test(form.version.trim())) {
            versionErr.textContent = t('Version may only contain letters, digits, . _ + - (max 64)');
            return;
          }
          const got = paramsForm ? paramsForm.__getValue() : { ok: true, params: {} };
          if (!got.ok) {
            if (got.bad && got.bad.length) {
              paramsForm.__setErrors(Object.fromEntries(got.bad.map((k) => [k, t('Invalid value')])));
              err.textContent = t('Invalid parameters: {p0}', { p0: got.bad.join('、') });
            } else {
              err.textContent = got.error || t('Invalid parameters');
            }
            return;
          }
          err.textContent = '';
          try {
            const pipe = currentPipe();
            const rel = await api.createRelease({
              component: comp.name,
              version: form.version.trim(),
              // pipeline_id is the binding identity, the most precise (unambiguous even if one workflow is bound twice);
              // pipeline / env are sent along for the logs and for older backends to understand what is released
              pipeline_id: (pipe && idOf(pipe)) || '',
              pipeline: (pipe && (pipe.name || pipe.path)) || '',
              env: form.env,
              params: got.params,
              branch: form.branch || '',
            });
            toast(t('{p0} {p1} → {p2} started', { p0: rel.component, p1: rel.version, p2: rel.env }), { title: t('Release created'), kind: 'success' });
            close();
            navigate('/releases');
          } catch (e) {
            const fe = paramFieldErrors(e);
            if (paramsForm && Object.keys(fe).length) {
              paramsForm.__setErrors(fe);
              err.textContent = t('Parameter validation failed; see the field hints below');
            } else {
              err.textContent = e.message;
            }
          }
        },
      },
    ],
  });
  // Only once the modal is in the DOM are there buttons to disable; the two lookups are independent, so run them in parallel

  loadRefs(false);
  checkPolicy();
}

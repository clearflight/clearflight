/* Ops page: system info, backend, database, metrics, audit log, cleanup policy. */

import { api } from '../api.js';
import { isSystemAdmin } from '../auth.js';
import {
  CodeBlock, EmptyState, ErrorAlert, KeyValue, Modal, PageIntro, Pager, StatCard,
  StatusBadge, TimeText, confirmDialog, toast,
} from '../components.js';
import { debounce, fmtBytes, h, mount, renderList } from '../dom.js';
import { state } from '../store.js';
import { t } from '../i18n/index.js';

let root = null;
let timer = null;

/* UI-P2-5: the audit log used to fetch a fixed 40 rows with no filtering at all.
   It now filters by outcome / action / keyword / time range, and pages with the backend's existing before cursor.
   Note: the backend matches action exactly (`action = ?`), so "action" is a dropdown only, no free text;
   when you cannot recall the full name, use the keyword box (the frontend fuzzy-matches action/actor/target). */
const AUDIT_LIMIT = 40;
const auditFilter = { outcome: '', action: '', q: '', since: '' };

/** Time range options: the value is a number of days, 0 means no limit */
const SINCE_OPTIONS = () => [['', t('All time')], ['1', t('Last 24 hours')], ['7', t('Last 7 days')], ['30', t('Last 30 days')]];

export function mountOps(el) {
  root = el;
  Object.assign(auditFilter, { outcome: '', action: '', q: '', since: '' });
  mount(root, h('div.stack', h('div.skeleton.skeleton--title'), h('div.skeleton.skeleton--block')));
  load();
  timer = setInterval(() => { if (!document.hidden) load({ silent: true }); }, 10000);
}

export function unmountOps() {
  clearInterval(timer);
  timer = null;
}

/** Time range → earliest allowed timestamp (local timezone; ISO strings compare lexically) */
function sinceISO() {
  const days = Number(auditFilter.since || 0);
  if (!days) return '';
  const d = new Date(Date.now() - days * 86400000);
  return d.toISOString();
}

/** Translate the current filters into backend query parameters */
function auditParams(cursor = null) {
  return {
    limit: AUDIT_LIMIT,
    ...(cursor ? { before: cursor } : {}),
    ...(auditFilter.outcome ? { outcome: auditFilter.outcome } : {}),
    ...(auditFilter.action ? { action: auditFilter.action } : {}),
  };
}

async function load({ silent = false } = {}) {
  // The diagnostic cards cost four platform calls; the audit log is the one thing here that a
  // non-administrator may read (it is scoped to the current application). Ask only for what the
  // reader may see: the backend answers 403 for the rest, and a ten-second poll of four refusals
  // is four toasts a reader did not ask for (black-box DEF-009).
  //
  // The inventory comes from /system/inventory, not /system/info: that one is the shell's boot
  // handshake and has one shape for every caller (DEF-008). Deployment detail -- paths, row
  // counts, pool DSN, pid, key id -- only exists on the administrator's endpoint.
  const admin = isSystemAdmin();
  try {
    const [inventory, cleanup, audit, events] = await Promise.all([
      admin ? api.inventory() : Promise.resolve(null),
      admin ? api.cleanupStatus() : Promise.resolve(null),
      api.audit(auditParams()),
      admin ? api.eventStats() : Promise.resolve(null),
    ]);
    state.ops = {
      inventory, cleanup, audit: audit.items, auditHasMore: audit.has_more,
      auditNext: audit.next_cursor, events,
    };
    paint();
  } catch (err) {
    if (!silent) mount(root, ErrorAlert(err, { onRetry: () => load() }));
  }
}

/** Repaint only the audit card (not the whole page, so other cards keep their state) */
async function reloadAuditTable() {
  if (!state.ops) return;
  try {
    const res = await api.audit(auditParams());
    state.ops.audit = res.items;
    state.ops.auditHasMore = res.has_more;
    state.ops.auditNext = res.next_cursor;
    paintAuditCard();   // refresh table, action candidates, footer count and selected dropdown values together
  } catch (err) { toast(err.message, { kind: 'error' }); }
}

async function loadMoreAudit() {
  if (!state.ops?.auditNext) return;
  try {
    const res = await api.audit(auditParams(state.ops.auditNext));
    state.ops.audit = [...(state.ops.audit || []), ...res.items];
    state.ops.auditHasMore = res.has_more;
    state.ops.auditNext = res.next_cursor;
    paintAuditBody();          // swap only the table, do not rebuild the toolbar (inputs)
    if (auditFoot) {           // but the "load more" button lives in the footer, so update it with hasMore
      paintAuditFoot();
    }
  } catch (err) { toast(err.message, { kind: 'error' }); }
}

async function resetAudit() {
  Object.assign(auditFilter, { outcome: '', action: '', q: '', since: '' });
  await reloadAuditTable();   // rebuilds the card internally; the input and all three dropdowns reset
}

/** The backend does not support keyword or time range, so filter client-side (backend params only do outcome/action/paging) */
function visibleAudit() {
  const q = auditFilter.q.trim().toLowerCase();
  const since = sinceISO();
  return (state.ops?.audit || []).filter((a) => {
    if (since && String(a.created_at || '') < since) return false;
    if (!q) return true;
    const hay = `${a.action || ''} ${a.actor || ''} ${a.target_id || ''} ${JSON.stringify(a.details || {})}`;
    return hay.toLowerCase().includes(q);
  });
}

/** Action dropdown candidates: collected from loaded records to avoid another endpoint.
 *  Note this only covers actions in the loaded batch — filters narrow them server-side, so candidates move with the filters. */
function auditActionOptions() {
  const set = new Set();
  for (const a of state.ops?.audit || []) set.add(a.action);
  if (auditFilter.action) set.add(auditFilter.action);   // the current selection must stay in the list
  return [...set].filter(Boolean).sort();
}

function paint() {
  const ops = state.ops || {};
  const info = ops.inventory;

  // The audit log is the only card a non-administrator may read; the rest of the page is the
  // platform's own state (service, database, retention, metrics) and the backend now answers 403.
  // Draw the page that exists rather than an empty frame with four failures in it.
  if (!isSystemAdmin()) {
    auditCardEl = buildAuditCard();
    mount(root,
      h('div.page-head',
        h('div',
          h('div.page-head__title', h('h2', t('Operations'))),
          PageIntro({
            desc: t('Who did what in this application'),
            details: t('Service health, database, retention and metrics are visible to system administrators only.') +
              t('The audit log below is scoped to the current application.'),
          }))),
      h('div.mt-4', auditCardEl));
    return;
  }

  if (!info) return;
  const db = info.database || {};
  const backend = info.backend || {};
  const settings = info.settings || {};
  const cleanup = ops.cleanup || {};

  const stats = h('div.stats',
    StatCard({ label: 'Schema', value: db.schema_version ?? '—' }),
    StatCard({ label: t('Run history'), value: (db.counts || {}).runs ?? 0 }),
    StatCard({ label: t('Database'), value: fmtBytes(db.db_bytes) }),
    StatCard({ label: 'PostgreSQL', value: (db.server || '—').split(' ')[0] }),
    StatCard({ label: t('Pending cleanup'), value: (cleanup.plan || {}).count ?? 0, tone: (cleanup.plan || {}).count ? 'failed' : 'success' }));

  const sysCard = h('div.card',
    h('div.card__head', h('div.card__title', t('Service')), h('div.card__sub', `${info.service?.name} ${info.service?.version}`)),
    h('div.card__body', KeyValue([
      ['Python', info.service?.python],
      [t('Platform'), info.service?.platform],
      ['PID', info.service?.pid],
      [t('Data directory'), settings.data_dir],
      [t('Scan directories'), (settings.workflow_dirs || []).join(', ')],
      [t('Authentication'), settings.auth_required ? t('Enabled (Bearer token)') : t('Off')],
      [t('Concurrency limit'), settings.max_active_runs],
      [t('Step timeout'), `${settings.default_step_timeout}s`],
      [t('Retention'), t('{p0} days / max {p1} runs', { p0: settings.retention_days, p1: settings.retention_max_runs })],
    ])));

  const backendCard = h('div.card',
    h('div.card__head', h('div.card__title', t('Execution backend'))),
    h('div.card__body', h('div.stack',
      KeyValue([
        [t('Mode'), backend.mode],
        [t('Effective'), backend.effective],
        [t('Ansible available'), backend.ansible_available ? t('Yes') : t('No')],
        [t('Ansible version'), backend.ansible_version || '—'],
        [t('Reason unavailable'), backend.ansible_reason || '—'],
        [t('Built-in modules'), (backend.local_modules || []).length],
      ]),
      h('div.subtle', (backend.local_modules || []).join(' · ')))));

  const dbCard = h('div.card',
    h('div.card__head',
      h('div.card__title', t('Database')),
      h('button.btn.btn--sm', { onclick: doMaintain }, t('VACUUM ANALYZE'))),
    h('div.card__body', h('div.stack',
      KeyValue([
        [t('Server'), db.pool?.url],
        [t('Connection pool'), `${db.pool?.size}/${db.pool?.max}`],
        ['runs', (db.counts || {}).runs],
        ['stage_runs', (db.counts || {}).stage_runs],
        ['step_runs', (db.counts || {}).step_runs],
        ['artifacts', (db.counts || {}).artifacts],
        ['audit_logs', (db.counts || {}).audit_logs],
      ]))));

  const cleanupCard = h('div.card',
    h('div.card__head',
      h('div.card__title', t('Retention and cleanup')),
      h('div.row',
        h('button.btn.btn--sm', { onclick: () => doCleanup(true) }, t('Dry run')),
        h('button.btn.btn--danger.btn--sm', { onclick: () => doCleanup(false) }, t('Clean up now')))),
    h('div.card__body', h('div.stack',
      KeyValue([
        [t('Job status'), cleanup.worker?.running ? t('Running (every {p0}h)', { p0: cleanup.worker?.interval_hours }) : (settings.cleanup_enabled ? t('Enabled') : t('Disabled'))],
        [t('Age threshold'), (cleanup.plan || {}).cutoff],
        [t('Matched by age'), (cleanup.plan || {}).by_age],
        [t('Over count limit'), (cleanup.plan || {}).by_count],
        // UI-P1-4: this used to be fmtTime(new Date()), which always showed "the current time".
        // The backend now returns a real last_run_at; when it is missing, show "—" honestly.
        [t('Last run'), cleanup.worker?.last_run_at
          ? h('span', {}, TimeText(cleanup.worker.last_run_at),
            t(' · deleted {p0}', { p0: cleanup.worker.last_result?.deleted?.length ?? 0 }))
          : '—'],
      ]),
      ((cleanup.plan || {}).ids || []).length
        ? h('div', h('div.subtle.mb-3', t('Pending cleanup (up to 50 shown)')),
          h('div.row.row--wrap', ...cleanup.plan.ids.map((id) => h('span.chip', id))))
        : null)));

  const metricsCard = h('div.card',
    h('div.card__head',
      h('div.card__title', t('Run metrics')),
      h('button.btn.btn--sm', { onclick: showMetrics }, t('View all'))),
    h('div.card__body', h('div.subtle', t('HTTP requests, run durations, step executions; exportable as Prometheus text'))));

  const eventCard = h('div.card',
    h('div.card__head', h('div.card__title', t('Live events'))),
    h('div.card__body', KeyValue([
      [t('Subscribed runs'), Object.keys((ops.events || {}).runs || {}).length],
      [t('Global subscribers'), (ops.events || {}).all ?? 0],
      [t('Delivered'), (ops.events || {}).published ?? 0],
      [t('Dropped (queue full)'), (ops.events || {}).dropped ?? 0],
    ])));

  auditCardEl = buildAuditCard();

  mount(root,
    h('div.page-head',
      h('div',
        h('div.page-head__title', h('h2', t('Operations'))),
        PageIntro({
          desc: t('System status, database, retention, audit and metrics'),
          details: t('Diagnostics: backend (ansible-runner or built-in, and why it fell back), database and pool levels,') +
            t('which old runs retention would delete, who did what in the audit log, and run metrics. Mostly read-only; cleanup defaults to a dry run.'),
        })),
      h('div.page-head__actions', h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')))),
    stats,
    h('div.ops-grid', sysCard, backendCard, dbCard, eventCard),
    h('div.mt-4', cleanupCard),
    h('div.mt-4', metricsCard),
    h('div.mt-4', auditCardEl));
}

/* ---------------------------------------------------------------- audit log filters */

let auditCardEl = null;     // the audit card itself: rebuild it whole when filters change, nothing else is affected
let auditBody = null;       // table container: paging replaces only the table inside
let auditFoot = null;       // footer "N loaded / load more"

function auditToolbar() {
  const opt = (value, text, cur) => {
    const el = h('option', { value }, text);
    if (value === cur) el.selected = true;
    return el;
  };

  return h('div.log-toolbar.audit-toolbar',
    h('div.log-search',
      h('span.log-search__icon', { 'aria-hidden': 'true' }),
      h('input.input.input--sm', {
        placeholder: t('Search action / actor / target…'), value: auditFilter.q,
        style: { width: '200px' },
        oninput: debounce((e) => { auditFilter.q = e.target.value; paintAuditBody(); }, 160),
      })),
    h('select.select.select--sm', {
      title: t('Filter by result'),
      onchange: (e) => { auditFilter.outcome = e.target.value; reloadAuditTable(); },
    },
      opt('', t('All results'), auditFilter.outcome),
      opt('success', t('Success'), auditFilter.outcome),
      opt('failure', t('Failed'), auditFilter.outcome),
      opt('denied', t('Denied'), auditFilter.outcome)),
    h('select.select.select--sm', {
      title: t('Filter by action (exact match on the server)'),
      onchange: (e) => { auditFilter.action = e.target.value; reloadAuditTable(); },
    },
      opt('', t('All actions'), auditFilter.action),
      ...auditActionOptions().map((a) => opt(a, a, auditFilter.action))),
    h('select.select.select--sm', {
      title: t('Time range'),
      onchange: (e) => { auditFilter.since = e.target.value; paintAuditBody(); },
    },
      ...SINCE_OPTIONS().map(([v, label]) => opt(v, label, auditFilter.since))),
    h('div.toolbar__spacer'),
    auditFoot = h('div.row.audit-foot'),
    h('button.btn.btn--sm', {
      title: t('Clear all filters (including keyword and time range)'),
      onclick: () => resetAudit(),
    }, t('Reset')));
}

/** Repaint the table (keyword / time-range change, after paging) */
function paintAuditBody() {
  if (!auditBody) return;
  mount(auditBody, auditTable(visibleAudit()));
  paintAuditFoot();
}

/** Footer "N loaded / load more" */
function paintAuditFoot() {
  if (!auditFoot) return;
  const loaded = (state.ops?.audit || []).length;
  const shown = visibleAudit().length;
  const narrowed = shown !== loaded;
  mount(auditFoot,
    h('span.subtle', narrowed ? t('{p0} matched / {p1} loaded', { p0: shown, p1: loaded }) : t('{p0} loaded', { p0: loaded })),
    state.ops?.auditHasMore
      ? h('button.btn.btn--sm', { onclick: () => loadMoreAudit() }, t('Load more'))
      : null);
}

/** Rebuild the whole audit card (selected dropdown values, action candidates and table together) */
function paintAuditCard() {
  const fresh = buildAuditCard();
  if (auditCardEl && auditCardEl.isConnected) auditCardEl.replaceWith(fresh);
  auditCardEl = fresh;
}

function buildAuditCard() {
  auditBody = h('div.table-wrap.audit-wrap', { dataset: { fill: '1' } }, auditTable(visibleAudit()));
  const card = h('div.card',
    h('div.card__head',
      h('div.card__title', t('Audit log')),
      h('div.row',
        h('span.card__sub', t('Trail of writes and key actions')),
        h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')))),
    auditToolbar(),
    h('div.card__body--flush', auditBody));
  paintAuditBody();
  return card;
}

function auditTable(items) {
  const table = h('table.table',
    h('thead', h('tr',
      h('th', t('Time')), h('th', t('Action')), h('th', t('Actor')),
      h('th', t('Target')), h('th', t('Result')), h('th', t('Details')))));
  const tbody = h('tbody');
  renderList(tbody, items, {
    key: (a) => String(a.id),
    create: (a) => auditRow(a),
    update: (node, a) => node.replaceWith(auditRow(a)),
  });
  table.appendChild(tbody);
  if (!items.length) return EmptyState({ icon: '🧾', title: t('No audit records') });
  return table;
}

function auditRow(a) {
  return h('tr', { 'data-key': String(a.id) },
    h('td.nowrap', { style: { width: '130px' } }, TimeText(a.created_at)),
    h('td.nowrap', a.action),
    h('td', a.actor),
    h('td', a.target_id ? h('a', { href: `#/runs/${a.target_id}` }, a.target_id) : '—'),
    h('td', StatusBadge(
      a.outcome === 'success' ? 'success' : a.outcome === 'denied' ? 'canceled' : 'failed',
      { text: a.outcome, title: t('Audit result: {p0}', { p0: a.outcome }) })),
    // UI-08: the payload used to be a nowrap cell clipped at 260px — a 1274px JSON object
    // showed its first 40 characters and nothing else, which makes the audit log unreadable.
    // Collapsed to one line (with the full text in the tooltip), expandable in place.
    h('td.subtle', auditDetails(a)));
}

function auditDetails(a) {
  const details = a.details || {};
  const flat = JSON.stringify(details);
  if (!details || flat === '{}') return h('span', '—');
  return h('details.audit-details',
    h('summary', { title: flat }, flat),
    h('pre.audit-details__body', JSON.stringify(details, null, 1)));
}

async function doMaintain() {
  try {
    await api.maintain();
    toast(t('Database maintained'), { kind: 'success' });
    load();
  } catch (err) { toast(err.message, { kind: 'error' }); }
}

async function doCleanup(dryRun) {
  try {
    const res = await api.cleanup(dryRun);
    if (dryRun) {
      toast(t('{p0} matched (by age {p1} / by count {p2})', { p0: res.scanned, p1: res.by_age, p2: res.by_count }),
        { title: t('Cleanup dry run'), kind: 'info' });
    } else {
      // UI-P1-3: cleanup is irreversible, so the request runs inside the confirm button; it is disabled meanwhile to prevent double submit, and failures stay in the dialog

      let real = null;
      const yes = await confirmDialog({
        title: t('Run cleanup'),
        message: t('This deletes {p0} historical runs (with logs and artifact files) permanently.', { p0: res.scanned }),
        confirmLabel: t('Confirm cleanup'),
        busyLabel: t('Cleaning up…'),
        onConfirm: async () => { real = await api.cleanup(false); },
      });
      if (!yes) return;
      toast(t('Deleted {p0}{p1}', { p0: real.deleted.length, p1: real.failed.length ? t(', {p0} failed', { p0: real.failed.length }) : '' }),
        { title: t('Cleanup complete'), kind: 'success' });
      load();
    }
  } catch (err) { toast(err.message, { kind: 'error' }); }
}

async function showMetrics() {
  try {
    const m = await api.metrics('json');
    Modal({
      title: t('Run metrics'),
      width: 'min(860px, 100%)',
      body: h('div.stack',
        h('div.subtle', `uptime ${m.uptime_seconds}s`),
        h('div', h('strong', 'counters'), CodeBlock(JSON.stringify(m.counters, null, 2))),
        h('div', h('strong', 'histograms'), CodeBlock(JSON.stringify(m.histograms, null, 2))),
        h('div', h('strong', 'gauges'), CodeBlock(JSON.stringify(m.gauges, null, 2)))),
      actions: [{ label: t('Close'), onClick: ({ close }) => close() }],
    });
  } catch (err) { toast(err.message, { kind: 'error' }); }
}

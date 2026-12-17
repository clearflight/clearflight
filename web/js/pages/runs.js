/* Run list page: filters, stats, pagination, live refresh, new run. */

import { api, subscribeEvents } from '../api.js';
import {
  EmptyState, ErrorAlert, LiveDot, Modal, PageIntro, Pager, RunItem, SkeletonRows,
  StatCard, StatusBadge, Toolbar, toast, updateRunItem,
} from '../components.js';
import { $, h, mount, renderList, throttle } from '../dom.js';
import {
  createPager, pagerBegin, pagerCursor, pagerFail, pagerNext, pagerPrev, pagerQuery, pagerRange,
  pagerReset, pagerRestore, pagerSetSize, pagerWalk,
} from '../pagination.js';
import { ParamsForm, paramFieldErrors } from '../params-form.js';
import {
  credentialGapMessage, credentialGapNode, personalCredentialGaps,
} from '../user-credentials.js';
import { navigate, setQuery } from '../router.js';
import { state } from '../store.js';
import { t } from '../i18n/index.js';

let root = null;
let stopEvents = null;
let pollTimer = null;
/* Cursor stack, page number, page size and the in-flight guard: pagination.js. */
const pager = createPager();

/* UI-P1-2: filters sync both ways with the URL query (#/runs?status=failed&workflow=deploy).
   fromQuery refills state on mount (links are shareable, refresh keeps them); writeQuery updates the URL on every filter change. */
const FILTER_KEYS = ['status', 'workflow'];

export function runsFilterFromQuery(query = {}) {
  const f = state.runsFilter;
  for (const k of FILTER_KEYS) f[k] = query[k] || '';
  // The page a link asked for, and how many rows it asked for; page 1 of a filter change.
  pagerRestore(pager, { page: query.page, size: query.size });
}

function writeQuery() {
  const f = state.runsFilter;
  setQuery({ ...Object.fromEntries(FILTER_KEYS.map((k) => [k, f[k] || ''])), ...pagerQuery(pager) });
}

export function mountRunsPage(el) {
  root = el;
  runsFilterFromQuery((state.route && state.route.query) || {});
  root.appendChild(skeleton());
  load();
  stopEvents = subscribeEvents(null, {
    onEvent: (ev) => {
      if (ev.type === 'run' || ev.type === 'done') refreshSoon();
    },
  });
  pollTimer = setInterval(() => {
    if (document.hidden) return;
    const active = state.runs.items.some((r) => ['running', 'pending', 'waiting'].includes(r.status));
    if (active) refreshSoon();
  }, 5000);
}

export function unmountRunsPage() {
  if (stopEvents) stopEvents();
  stopEvents = null;
  clearInterval(pollTimer);
  pollTimer = null;
}

const refreshSoon = throttle(() => load({ silent: true }), 900);

function skeleton() {
  return h('div.stack--lg',
    h('div.stats', ...Array.from({ length: 4 }, () => h('div.skeleton.skeleton--block', { style: { height: '68px' } }))),
    SkeletonRows(4));
}

async function load({ silent = false } = {}) {
  const token = pagerBegin(pager);
  const query = {
    limit: pager.size,
    cursor: pagerCursor(pager),
    status: state.runsFilter.status,
    workflow: state.runsFilter.workflow,
  };
  try {
    // UI-P1-2: workflow filter options come from state.workflows; when empty the dropdown has
    // no options, so a link carrying ?workflow= cannot refill — fetch them along with the rest.
    const [first, stats, workflows] = await Promise.all([
      api.runs(query),
      api.runStats(),
      state.workflows.length ? Promise.resolve(state.workflows) : api.workflows(),
    ]);
    // `?page=4` cannot be turned back into a cursor: walk forward from page 1 (bounded).
    const runs = await pagerWalk(pager, token, first,
      (cursor, size) => api.runs({ ...query, limit: size, cursor }));
    state.runs.items = runs.items;
    state.runStats = stats;
    state.workflows = workflows;
    paint();
  } catch (err) {
    pagerFail(pager, token);
    if (!silent) toast(err.message, { title: t('Failed to load'), kind: 'error' });
    mount(root, ErrorAlert(err, { onRetry: () => load() }));
  }
}

function paint() {
  const stats = state.runStats || { counts: {}, active: 0, total: 0, success_rate: 0 };
  const filter = state.runsFilter;
  const items = state.runs.items;

  const toolbar = Toolbar(
    h('label.field', { style: { minWidth: '150px' } },
      h('span.field__label', t('Status')),
      h('select.select.select--sm', {
        onchange: (e) => { filter.status = e.target.value; pagerReset(pager); writeQuery(); load(); },
      },
        option('', t('All'), filter.status),
        option('running', t('Running'), filter.status),
        option('pending', t('Queued'), filter.status),
        option('waiting', t('Waiting'), filter.status),
        option('success', t('Success'), filter.status),
        option('failed', t('Failed'), filter.status),
        option('canceled', t('Canceled'), filter.status),
        option('timed_out', t('Timed out'), filter.status))),
    h('label.field', { style: { minWidth: '180px' } },
      h('span.field__label', 'Workflow'),
      h('select.select.select--sm', {
        onchange: (e) => { filter.workflow = e.target.value; pagerReset(pager); writeQuery(); load(); },
      },
        option('', t('All'), filter.workflow),
        ...state.workflows.map((w) => option(w.name, w.name, filter.workflow)))),
    h('div.toolbar__spacer'),
    h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')),
    h('button.btn.btn--primary.btn--sm', { onclick: openCreate }, t('+ New run')));

  const statsRow = h('div.stats',
    StatCard({ label: t('Total runs'), value: stats.total }),
    StatCard({ label: t('In progress'), value: stats.active, tone: 'running' }),
    StatCard({ label: t('Success'), value: stats.counts.success || 0, tone: 'success' }),
    StatCard({ label: t('Failed'), value: stats.counts.failed || 0, tone: 'failed' }),
    StatCard({ label: t('Success rate'), value: `${stats.success_rate ?? 0}%` }));

  const list = h('div.run-list.fill-scroll', { dataset: { fill: '1' } });
  if (!items.length) {
    list.appendChild(EmptyState({
      icon: '📋',
      title: t('No runs yet'),
      desc: t('Start one from the Pipelines page, or click "New run" at the top right.'),
      action: h('button.btn.btn--primary', { onclick: openCreate }, t('New run')),
    }));
  } else {
    renderList(list, items, {
      key: (r) => r.id,
      create: (r) => RunItem(r),
      update: (node, r) => updateRunItem(node, r),
    });
  }

  // No pager under an empty list (see credentials.js): "0 items" between two dead buttons is noise.
  // "Show me how many there are in total" is only answerable while no filter is on: the stats
  // above are unfiltered, and a total that disagrees with the rows is worse than no total.
  const pagerBar = (items.length || pager.page > 1) ? Pager({
    page: pager.page,
    size: pager.size,
    hasMore: pager.hasMore,
    busy: pager.busy,
    ...pagerRange(pager, items.length),
    total: (!filter.status && !filter.workflow) ? (stats.total || 0) : 0,
    onPrev: () => { if (pagerPrev(pager)) { writeQuery(); load(); } },
    onNext: () => { if (pagerNext(pager)) { writeQuery(); load(); } },
    onSize: (n) => { if (pagerSetSize(pager, n)) { writeQuery(); load(); } },
  }) : null;

  mount(root,
    h('div.page-head',
      h('div',
        h('div.page-head__title', h('h2', t('Runs'))),
        PageIntro({
          desc: t('Each run has stages; each stage is made of Ansible module executions'),
          details: t('A run is one pipeline execution. A stage is a phase (build / deploy / test…); a step is a concrete action inside it.') +
            t('Runs with an input gate pause until you submit values, then continue; a failed step can be rerun in place.'),
        })),
      h('div.page-head__actions', LiveDot())),
    toolbar,
    statsRow,
    list,
    pagerBar);
}

function option(value, text, current) {
  const el = h('option', { value }, text);
  if (value === current) el.selected = true;
  return el;
}

async function openCreate() {
  let workflows = state.workflows;
  if (!workflows.length) {
    try {
      workflows = await api.workflows();
      state.workflows = workflows;
    } catch (err) {
      // Clearing silently would leave the dropdown blank with no reason — users would just assume "no workflows"
      workflows = state.workflows || [];
      toast(t('Failed to load pipelines: {p0}', { p0: err.message }), { kind: 'error' });
    }
  }
  const form = {
    workflow: workflows[0]?.name || '',
    backend: '',
  };
  const err = h('div.field__error');
  const credHost = h('div');
  const currentWf = () => workflows.find((w) => w.name === form.workflow);
  // Personal tokens are checked before Start, not discovered at preflight: "your Jira token is
  // missing" belongs in the dialog that is about to start the run.
  const refreshGaps = async () => {
    const gaps = await personalCredentialGaps((currentWf() || {}).user_credentials);
    mount(credHost, credentialGapNode(gaps));
  };

  // Parameter form (UI-P0-2): rendered from the chosen workflow's vars; empty keeps the default
  const paramsHost = h('div');
  let paramsForm = null;
  const buildParams = () => {
    const wf = currentWf();
    paramsForm = ParamsForm({ vars: (wf && wf.vars) || {}, value: {} });
    mount(paramsHost, paramsForm);
  };
  buildParams();
  refreshGaps();

  Modal({
    title: t('New run'),
    body: h('div.stack',
      h('label.field',
        h('span.field__label', 'Workflow'),
        h('select.select', {
          onchange: (e) => { form.workflow = e.target.value; buildParams(); refreshGaps(); },
        },
          ...workflows.map((w) => option(w.name, `${w.name}（${w.total_steps} steps）`, form.workflow)))),
      credHost,
      h('div.field', paramsHost),
      h('label.field',
        h('span.field__label', t('Execution backend')),
        h('select.select', { onchange: (e) => { form.backend = e.target.value; } },
          option('', t('Use server default'), ''),
          option('ansible', 'ansible-runner', ''),
          option('local', t('Built-in executor'), ''))),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Start'), kind: 'primary',
        onClick: async ({ close }) => {
          const got = paramsForm.__getValue();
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
          const gaps = await personalCredentialGaps((currentWf() || {}).user_credentials);
          if (gaps.length) {
            err.textContent = credentialGapMessage(gaps)
              || t('Personal credentials are required before this run can start');
            return;
          }
          try {
            const run = await api.createRun({ workflow: form.workflow, params: got.params, backend: form.backend || null });
            toast(t('Started {p0}', { p0: run.workflow }), { title: t('Running'), kind: 'success' });
            close();
            navigate(`/runs/${run.id}`);
          } catch (e) {
            // Write 422 field-level errors back under the matching inputs instead of one long red line

            const fe = paramFieldErrors(e);
            if (Object.keys(fe).length) {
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
}

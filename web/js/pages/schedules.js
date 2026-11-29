/* Schedules: start releases / runs automatically by cron. */

import { api } from '../api.js';
import { isAdmin } from '../auth.js';
import {
  EmptyState, ErrorAlert, Modal, PageIntro, StatCard, StatusBadge, TimeText, confirmDialog, toast,
  FieldHint,
} from '../components.js';
import { cronText } from '../cron-text.js';
import { h, mount } from '../dom.js';
import { t } from '../i18n/index.js';
import { ParamsForm, paramFieldErrors } from '../params-form.js';

let root = null;
let items = [];
let worker = null;
let loading = false;

/* Common cadences: click to fill the cron input, far friendlier than memorizing the syntax.
   A function, so the labels follow a language switch. */
const PRESETS = () => [
  [t('Every hour'), '0 * * * *'],
  [t('Daily at 2:00'), '0 2 * * *'],
  [t('Weekdays at 9:30'), '30 9 * * 1-5'],
  [t('Mondays at 0:00'), '0 0 * * 1'],
  [t('Every 15 minutes'), '*/15 * * * *'],
];

const KIND_LABEL = () => ({ release: t('Release a component'), run: t('Run a pipeline') });

export function mountSchedules(el) {
  root = el;
  el.appendChild(h('div.subtle', t('Loading…')));
  load();
}

export function unmountSchedules() {
  root = null;
}

async function load() {
  if (!root) return;
  loading = true;
  try {
    const [rows, st] = await Promise.all([
      api.schedules(),
      api.schedulerStatus().catch(() => null),
    ]);
    items = rows || [];
    worker = st;
    paint();
  } catch (err) {
    if (root) mount(root, ErrorAlert(err, { onRetry: load }));
  } finally {
    loading = false;
  }
}

function paint() {
  const enabled = items.filter((x) => x.enabled).length;
  const failing = items.filter((x) => x.enabled && x.last_status && x.last_status !== 'fired').length;

  const head = h('div.page-head',
    h('div.page-head__title', h('h2', t('Scheduled tasks'))),
    PageIntro({
      desc: t('Release on a cron schedule. Missed times are not backfilled. While a run is still going, the next one is skipped.'),
    }));

  // Toolbar before the cards, as on every other page: it used to sit after them, which pushed
  // "+ New schedule" below the stat row and left it floating alone on the right.
  const stats = h('div.stats',
    StatCard({ label: t('Schedules'), value: items.length }),
    StatCard({ label: t('Enabling'), value: enabled, tone: 'success' }),
    StatCard({ label: t('Last failed'), value: failing, tone: failing ? 'failed' : '' }),
    // UI-12: "Running" is a state, so it is a badge -- and the last check time belongs next to it,
    // not in the toolbar where it read as an unrelated footnote.
    StatCard({
      label: t('Scheduler'),
      badge: worker && worker.running
        ? StatusBadge('success', { text: t('Running') })
        : StatusBadge('failed', { text: t('Not enabled') }),
      hint: worker && worker.last_tick_at
        ? h('span', t('Last check'), ' ', TimeText(worker.last_tick_at, { ago: false }))
        : null,
    }));

  const toolbar = h('div.toolbar',
    h('div.toolbar__spacer'),
    isAdmin()
      ? h('button.btn.btn--sm.btn--primary', {
        onclick: () => openEditor(null),
        title: t('New schedule (application admin)'),
      }, t('+ New schedule'))
      : null,
    h('button.btn.btn--sm', { onclick: load }, t('Refresh')));

  let body;
  if (!items.length) {
    // An empty state on the bare page ground looked like leftover text; the card gives it the same
    // container as every other block on the page.
    body = h('div.card', h('div.card__body', EmptyState({
      icon: '🕒',
      title: t('No schedules yet'),
      desc: isAdmin()
        ? t('For example: "release a patch every day at 2am". Click "New schedule" to start.')
        : t('Schedules are maintained by application admins.'),
    })));
  } else {
    body = h('div.table-wrap.table-wrap--list', { dataset: { fill: '1' } },
      h('table.table.schedule-table',
        h('thead', h('tr',
          h('th', t('Schedules')),
          h('th', t('Trigger')),
          h('th', { style: { width: '150px' } }, t('Frequency')),
          h('th', { style: { width: '140px' } }, t('Next run')),
          h('th', { style: { width: '130px' } }, t('Last')),
          isAdmin() ? h('th', { style: { width: '230px' } }, t('Actions')) : null)),
        h('tbody', ...items.map(row))));
  }

  mount(root, head, toolbar, stats, body);
}

function row(s) {
  // The label comes from the bound pipeline (display name, else name · env): with the same
  // workflow bound twice, "staging" and "prod" would otherwise look like the same task.
  const pipeLabel = s.pipeline_label || s.pipeline || '';
  const target = s.kind === 'release'
    ? `${s.component}${pipeLabel ? ' → ' + pipeLabel : ` · ${t('default pipeline')}`}`
    : s.workflow;
  // Parameters are part of what a schedule *is* (the same pipeline behaves differently with
  // different values), so the count is on the row -- otherwise you must open the modal to know
  // whether this task runs with the defaults or with your own values.
  const params = s.params || {};
  const paramCount = Object.keys(params).length;
  const lastTone = s.last_status === 'fired' ? 'success'
    : (s.last_status ? 'failed' : '');
  return h('tr',
    h('td',
      h('div', { style: { fontWeight: 'var(--fw-medium)' } }, s.name),
      h('div.subtle', { style: { fontSize: '12px' } },
        h('span.chip', KIND_LABEL()[s.kind] || s.kind),
        h('span', { style: { marginLeft: '6px' } }, target),
        paramCount
          ? h('span.chip', {
            style: { marginLeft: '6px' },
            title: JSON.stringify(params, null, 2),
          }, t('{p0} parameters', { p0: paramCount }))
          : null,
        // A cron job has no person behind it, so it runs as whoever created it. Say so on the
        // row: "why did the 2am deploy use Alice's Jira token" must be answerable here.
        s.owner
          ? h('span.chip', {
            style: { marginLeft: '6px' },
            title: t('Scheduled runs execute as this person; their personal credentials resolve against this account'),
          }, t('Runs as {p0}', { p0: s.owner }))
          : null),
      s.owner_problem
        ? h('div.field__error', { style: { fontSize: '12px', marginTop: '2px' } },
          t('Disabled: {p0}', { p0: s.owner_problem }))
        : null,
      s.invalid_reason
        ? h('div.field__error', { style: { fontSize: '12px', marginTop: '2px' } },
          s.invalid_reason)
        : null),
    h('td',
      h('div.mono', { style: { fontSize: '12px' } }, s.cron),
      // UI-11: the expression is a grammar, so it can be described in the reader's language.
      // Unknown shapes fall back to the server's English sentence instead of guessing.
      h('div.subtle', { style: { fontSize: '12px' } }, cronText(s.cron) || s.cron_text),
      s.last_error
        ? h('div.field__error', { style: { fontSize: '12px', marginTop: '2px' } }, s.last_error)
        : null),
    h('td',
      s.enabled
        ? h('span.chip.chip--accent', t('Enable'))
        : h('span.chip', t('Paused'))),
    h('td',
      s.enabled && s.next_run_at
        ? h('span', {}, TimeText(s.next_run_at, { ago: false }))
        : h('span.subtle', '—')),
    h('td',
      s.last_run_at
        ? h('div',
          h('span', { class: `chip${lastTone === 'success' ? ' chip--accent' : ''}` },
            s.last_status === 'fired' ? t('Triggered')
              : s.last_status === 'skipped' ? t('Skip')
                : s.last_status === 'blocked' ? t('Blocked by policy') : t('Failed')),
          h('div.subtle', { style: { fontSize: '12px' } }, TimeText(s.last_run_at)))
        : h('span.subtle', t('Never run'))),
    isAdmin() ? h('td', h('div.row.row--wrap',
      h('button.btn.btn--sm', {
        onclick: () => fireNow(s),
        title: t('Run once now — the schedule is unchanged'),
      }, t('Run now')),
      h('button.btn.btn--sm', {
        onclick: () => toggle(s),
      }, s.enabled ? t('Pause') : t('Resume')),
      h('button.btn.btn--sm', { onclick: () => openEditor(s) }, t('Edit')),
      h('button.btn.btn--sm.btn--danger', { onclick: () => remove(s) }, t('Delete')))) : null);
}

async function fireNow(s) {
  try {
    const out = await api.runSchedule(s.id);
    toast(out.error || t('Triggered'),
      { title: s.name, kind: out.error ? 'error' : 'success' });
    load();
  } catch (e) {
    toast(e.message || t('Trigger failed'), { kind: 'error' });
  }
}

async function toggle(s) {
  try {
    if (s.enabled) await api.pauseSchedule(s.id);
    else await api.resumeSchedule(s.id);
    toast(s.enabled ? t('Paused') : t('Resumed'), { kind: 'success' });
    load();
  } catch (e) {
    toast(e.message || t('Action failed'), { kind: 'error' });
  }
}

async function remove(s) {
  const ok = await confirmDialog({
    title: t('Delete this schedule?'),
    message: t('"{p0}" will no longer run on schedule. Runs already started are not affected.', { p0: s.name }),
    confirmLabel: t('Delete'),
  });
  if (!ok) return;
  try {
    await api.deleteSchedule(s.id);
    toast(t('Deleted'), { kind: 'success' });
    load();
  } catch (e) {
    toast(e.message || t('Delete failed'), { kind: 'error' });
  }
}

/* ---------------------------------------------------------------- editor */

async function openEditor(existing) {
  const editing = Boolean(existing);
  const err = h('div.field__error');

  let comps = [];
  let wfs = [];
  try {
    comps = await api.components();
    const out = await api.workflows();
    wfs = out.items || out || [];
  } catch (e) {
    // If the lists cannot be loaded, let the user type values manually instead of blocking the modal

    console.warn('Failed to load components/workflows', e);
  }

  const nameInput = h('input.input', {
    value: existing ? existing.name : '', maxlength: 64,
    placeholder: t('e.g. nightly patch release'),
  });
  const kindSelect = h('select.select',
    ...[['release', t('Release a component')], ['run', t('Run a pipeline')]].map(([v, label]) =>
      h('option', { value: v }, label)));
  kindSelect.value = existing ? existing.kind : 'release';

  const compSelect = h('select.select',
    h('option', { value: '' }, t('Choose a component…')),
    ...comps.map((c) => h('option', { value: c.name },
      c.display ? `${c.display}（${c.name}）` : c.name)));
  if (existing && existing.component) compSelect.value = existing.component;

  const pipeSelect = h('select.select');
  const fillPipes = () => {
    const comp = comps.find((c) => c.name === compSelect.value);
    const pipes = (comp && comp.pipelines) || [];
    pipeSelect.replaceChildren(
      h('option', { value: '' }, t('default pipeline')),
      ...pipes.map((p) => h('option', { value: p.id },
        `${p.name || p.path}${p.env ? ' · ' + p.env : ''}`)));
    if (existing && existing.pipeline_id && existing.component === compSelect.value) {
      pipeSelect.value = existing.pipeline_id;
    }
  };
  fillPipes();
  compSelect.addEventListener('change', () => { fillPipes(); buildParams(); });
  pipeSelect.addEventListener('change', () => buildParams());

  const wfSelect = h('select.select',
    h('option', { value: '' }, t('Choose a pipeline…')),
    ...wfs.map((w) => h('option', { value: w.name },
      w.display ? `${w.display}（${w.name}）` : w.name)));
  if (existing && existing.workflow) wfSelect.value = existing.workflow;
  wfSelect.addEventListener('change', () => buildParams());

  const modeSelect = h('select.select',
    h('option', { value: 'patch' }, t('Auto-increment patch')),
    h('option', { value: 'fixed' }, t('Fixed version')));
  modeSelect.value = existing ? existing.version_mode : 'patch';
  const versionInput = h('input.input', {
    value: existing ? existing.version : '', maxlength: 64, placeholder: '1.2.3',
  });
  const versionField = h('label.field',
    h('span.field__label', t('Version'),
      FieldHint(t('A fixed version that was already released will fail; prefer auto-incrementing the patch number'))),
    versionInput);

  const cronInput = h('input.input', {
    value: existing ? existing.cron : '0 2 * * *', maxlength: 120,
    placeholder: '0 2 * * *', class: 'input mono',
  });

  const releaseBlock = h('div.stack',
    h('label.field',
      h('span.field__label', t('Components'),
        FieldHint(t('Only this component will be released'))),
      compSelect),
    h('label.field',
      h('span.field__label', t('Pipelines'),
        FieldHint(t('Leave empty to use the component default pipeline'))),
      pipeSelect),
    h('label.field', h('span.field__label', t('Version strategy')), modeSelect),
    versionField);
  const runBlock = h('div.stack',
    h('label.field',
      h('span.field__label', t('Pipelines'),
        FieldHint(t('Run a workflow directly without creating a release record'))),
      wfSelect));

  /* Parameters. A pipeline *is* a workflow, and a workflow declares vars, so "run this pipeline
     at 2am" needs the same input form as a manual run -- before this the schedule always ran on
     the workflow defaults and the only way to pass a value was to edit the yml.
     The form is rebuilt whenever the target changes: fields come from the target workflow's vars,
     initial values from the pipeline's preset parameters (same rule as the release dialog). */
  const paramsHost = h('div');
  let paramsForm = null;
  let typed = {};            // what the user has entered so far, carried across target switches
  let lastPreset = {};       // the preset used last time, so a preset value is not mistaken for user input
  let initial = existing ? { ...(existing.params || {}) } : null;

  const pipeOf = () => {
    const comp = comps.find((c) => c.name === compSelect.value);
    const pipes = (comp && comp.pipelines) || [];
    if (pipeSelect.value) return pipes.find((p) => p.id === pipeSelect.value) || null;
    // An empty selection means "the component default pipeline"; the server resolves it at
    // trigger time, so mirror that here -- a form with no fields while a default pipeline runs
    // would be worse than no form.
    return pipes.find((p) => p.default) || pipes[0] || null;
  };

  /** A bound pipeline names a workflow either by name or by yml path. */
  const wfNameOfPipe = (pipe) => {
    if (!pipe) return '';
    if (pipe.name && wfs.some((w) => w.name === pipe.name)) return pipe.name;
    const base = String(pipe.path || '').split('/').pop().replace(/\.ya?ml$/i, '');
    return wfs.some((w) => w.name === base) ? base : '';
  };

  const varsOf = (wfName) => {
    const wf = wfs.find((w) => w.name === wfName);
    return (wf && wf.vars) || {};
  };

  function buildParams() {
    const prev = paramsForm ? paramsForm.__getValue() : null;
    if (prev && prev.ok) typed = prev.params;

    const isRelease = kindSelect.value === 'release';
    const pipe = isRelease ? pipeOf() : null;
    const vars = isRelease ? varsOf(wfNameOfPipe(pipe)) : varsOf(wfSelect.value);
    const preset = (pipe && pipe.params) || {};

    const seed = { ...preset };
    // Carry over only what the user really typed, and only for variables the new target also
    // declares: leftovers belong to the previous pipeline and would show up as "not declared".
    for (const [k, v] of Object.entries(typed)) {
      if (!(k in vars)) continue;
      if (k in lastPreset && JSON.stringify(lastPreset[k]) === JSON.stringify(v)) continue;
      seed[k] = v;
    }
    lastPreset = preset;
    if (initial) { Object.assign(seed, initial); initial = null; }

    if (!Object.keys(vars).length && !Object.keys(seed).length) {
      // Nothing to fill in: do not park an empty JSON box in the middle of the form.
      paramsForm = null;
      paramsHost.replaceChildren(h('div.field__hint',
        t('This pipeline declares no parameters; it runs with its own defaults')));
      return;
    }
    paramsForm = ParamsForm({ vars, value: seed });
    mount(paramsHost, paramsForm);
  }

  const syncKind = () => {
    const isRelease = kindSelect.value === 'release';
    releaseBlock.style.display = isRelease ? '' : 'none';
    runBlock.style.display = isRelease ? 'none' : '';
  };
  kindSelect.addEventListener('change', () => { syncKind(); buildParams(); });
  syncKind();
  buildParams();

  const syncMode = () => {
    versionField.style.display = modeSelect.value === 'fixed' ? '' : 'none';
  };
  modeSelect.addEventListener('change', syncMode);
  syncMode();

  const presetRow = h('div.row.row--wrap',
    ...PRESETS().map(([label, expr]) => h('button.btn.btn--sm', {
      type: 'button',
      onclick: () => { cronInput.value = expr; },
    }, label)));
  const hint = h('span.field__hint');

  Modal({
    title: editing ? t('Edit schedule') : t('New schedule'),
    width: 'min(620px, 100%)',
    body: h('div.stack',
      h('div.field__hint',
        t('This schedule runs as you: a workflow that declares user_credentials resolves them against your account, never the application\'s service account.')),
      h('label.field', h('span.field__label', t('Schedule name')), nameInput),
      h('label.field', h('span.field__label', t('What to trigger')), kindSelect),
      releaseBlock, runBlock, paramsHost,
      h('div.field',
        h('span.field__label', t('Schedule (cron, 5 fields: min hour day month weekday)'),
          FieldHint(t('Uses the server\'s local time. The expression is validated on save and errors are shown inline'))),
        cronInput, presetRow),
      hint, err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: editing ? t('Save') : t('Create'), kind: 'primary',
        onClick: async ({ close }) => {
          err.textContent = '';
          // Parameters first: a malformed value must be reported under its own field, not as one
          // long red line after a round trip.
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
          const payload = {
            name: nameInput.value.trim(),
            cron: cronInput.value.trim(),
            kind: kindSelect.value,
            component: kindSelect.value === 'release' ? compSelect.value : '',
            pipeline_id: kindSelect.value === 'release' ? pipeSelect.value : '',
            // Only when a binding was picked explicitly: an empty selection means "follow the
            // component default", and sending a name would pin the schedule to today's default.
            pipeline: kindSelect.value === 'release' && pipeSelect.value
              ? ((pipeOf() && (pipeOf().name || pipeOf().path)) || '')
              : '',
            version_mode: modeSelect.value,
            version: modeSelect.value === 'fixed' ? versionInput.value.trim() : '',
            workflow: kindSelect.value === 'run' ? wfSelect.value : '',
            params: got.params,
          };
          if (!payload.name) { err.textContent = t('Please enter a schedule name'); return; }
          if (!payload.cron) { err.textContent = t('Please enter a cron expression'); return; }
          if (payload.kind === 'release' && !payload.component) {
            err.textContent = t('Please choose a component'); return;
          }
          if (payload.kind === 'run' && !payload.workflow) {
            err.textContent = t('Please choose a pipeline'); return;
          }
          try {
            if (editing) await api.updateSchedule(existing.id, payload);
            else await api.createSchedule(payload);
            toast(editing ? t('Saved') : t('Created'), { kind: 'success' });
            close();
            load();
          } catch (e) {
            const fe = paramFieldErrors(e);
            if (Object.keys(fe).length && paramsForm) {
              paramsForm.__setErrors(fe);
              err.textContent = t('Parameter validation failed; see the field hints below');
            } else {
              err.textContent = e.message || t('Save failed');
            }
          }
        },
      },
    ],
  });
}

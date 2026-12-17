/* Run detail page: overview / Stage DAG / logs (live via SSE) / artifacts. */

import { api, subscribeEvents } from '../api.js';
import {
  ArtifactList, CodeBlock, EmptyState, ErrorAlert, KeyValue, LiveDot, LogConsole, Modal,
  PageIntro, StageCard, StatusBadge, STATUS_TEXT, StatCard, TimeText, runMessage,
  ACTOR_SVG, actorTitle, confirmDialog, toast, liveLine,
} from '../components.js';
import { debounce, fmtDuration, h, mount } from '../dom.js';
import { navigate } from '../router.js';
import { isAdmin } from '../auth.js';
import { LedgerView } from '../ledger-view.js';
import { state } from '../store.js';
import { t } from '../i18n/index.js';

let root = null;
let runId = null;
let stopEvents = null;
let console_ = null;
let tab = 'overview';
let logQuery = '';
let logLevel = '';
let logStage = '';
let logStep = '';
// UI-P2-3: match mode for log search (survives redraws, resets only on tab switch / run switch)
let logRegex = false;
let logCase = false;
let pollTimer = null;
let snapshot = null;
/* What the reader has opened, kept across redraws: `stage:<id>` / `step:<id>` → open?
   Both used to live inside the component instance, so every poll (four seconds) or step event
   rebuilt the page and snapped the stages and steps back to their status defaults. Opening a step
   while a run was going meant watching it shut again. */
let openPanels = new Map();
/* The last drawn model, so an unchanged poll does not redraw the page at all. */
let lastRenderKey = '';
/* Height of the tab body box, cached between redraws: a fresh one measures its content first, and a
   two-thousand-line console at natural height makes the page lurch for a frame. */
let panelHeight = 0;
let panelScroll = 0;
let panelScrollTab = '';
/* Console nodes are reused rather than rebuilt (see logsTab), so this is the toolbar label they report into. */
let logStatusHint = null;
let logPaintTimer = null;
let logsTabBtn = null;
let artifactsTabBtn = null;
// { template, sections, stats, warnings } for this run; null until the first load, and
// `template: null` means this workflow has no ledger at all (the tab is then not drawn)
let ledgerData = null;
let ctxQuery = '';
let liveTarget = null; // Currently running step: {stage, step} (names), used to patch log deltas into its live console
// { '<stage>/<step>': [field specs...] } —— fetched from /input-forms, used to render forms
let inputForms = {};
// { '<stage>/<step>': { key: value } } —— submitted input values, used to prefill forms
let inputValues = {};
// { '<stage>/<step>': { key: value } } —— draft being filled in but not yet submitted.
// The page is redrawn periodically by polling / SSE; without this draft a half-typed value would be wiped.
let inputDrafts = {};
/* Audit tab: loaded lazily on first visit, then kept. A run's actions are few (start /
   cancel / a couple of gate releases); refetching on every SSE tick would re-render a table
   that only changes when someone actually acts. */
let auditPage = null;
let auditLoading = false;
let auditError = null;
const AUDIT_LIMIT = 50;

/* How many log lines to load at once. Long runs exceed it —— the UI must say clearly "these are the latest N lines",
   otherwise a user seeing "2000 lines" assumes that is everything (Phase-6 review issue 3). */
const LOG_LIMIT = 2000;

/** Extract the live logs belonging to a step (everything pushed over SSE lives in state.current.logs). */
const liveLogs = (stage, step) =>
  (state.current.logs || []).filter((l) => l.stage === stage && l.step === step);

/** Minimal escaping for querySelector attribute values. */
const cssAttr = (s) => String(s || '').replace(/["\\]/g, '\\$&');

export function mountRunDetail(el, id) {
  root = el;
  runId = id;
  tab = 'overview';
  logQuery = '';
  logLevel = '';
  logStage = '';
  logStep = '';
  logRegex = false;
  logCase = false;
  ctxQuery = '';
  snapshot = null;
  ledgerData = null;
  inputForms = {};
  inputValues = {};
  inputDrafts = {};
  auditPage = null;
  auditLoading = false;
  auditError = null;
  openPanels = new Map();
  lastRenderKey = '';
  panelHeight = 0;
  panelScroll = 0;
  panelScrollTab = '';
  console_ = null;
  logStatusHint = null;
  logsTabBtn = null;
  artifactsTabBtn = null;
  mount(root, h('div.stack', h('div.skeleton.skeleton--title'), h('div.skeleton.skeleton--block')));
  load().then(() => {
    stopEvents = subscribeEvents(runId, {
      onEvent: (ev) => {
        if (ev.type === 'step' || ev.type === 'stage' || ev.type === 'artifact') refreshSoon();
        // UI-P2-4: a finishing step always writes entries into context; bump the count first, correct it asynchronously
        if (ev.type === 'step' && ev.step && ['success', 'failed', 'skipped', 'canceled'].includes(ev.step.status)) {
          bumpCtxCount();
        }
        // Someone submitted a step's inputs: refresh the whole page at once so the form collapses and downstream steps appear
        if (ev.type === 'step_inputs') {
          if (ev.stage && ev.step) delete inputDrafts[`${ev.stage}/${ev.step}`];
          refreshSoon();
        }
        if (ev.type === 'log') {
          state.current.logs.push(ev.log);
          if (state.current.logs.length > 3000) state.current.logs.splice(0, 500);
          paintTabCounts();
          scheduleConsolePaint();
          // Overview page: patch log deltas into the running step's live console without a full redraw
          patchLiveLog(ev.log);
        }
        if (ev.type === 'run') {
          // The event carries the run row only — no stages, no artifacts. Swapping the snapshot for
          // it blanked the page to "no stages yet" until the next poll brought them back: a flash on
          // every status change. Merge, never replace.
          if (ev.run) {
            snapshot = { ...(snapshot || {}), ...ev.run };
            state.current.data = snapshot;
          }
          // A cancel or a gate release adds a row: reload if the tab is open, otherwise
          // drop the cache so the next visit fetches it.
          if (tab === 'audit') ensureAudit(true); else auditPage = null;
          paint();
        }
        if (ev.type === 'done') { refreshSoon(); }
      },
    });
  });
  pollTimer = setInterval(() => {
    const cur = state.current.data;
    if (!cur || !['running', 'pending', 'waiting'].includes(cur.status)) return;
    if (document.hidden) return;
    refreshSoon();
  }, 4000);

  // Draft capture: any typing / change in a form is recorded into inputDrafts at once (capture phase,
  // not relying on the form component's callbacks —— so it still works after a redraw swaps the elements).
  root.addEventListener('input', saveDraftFromEvent, true);
  root.addEventListener('change', saveDraftFromEvent, true);

  // Submit fallback (mobile): if the page redraws between touchstart and click, the tap lands on
  // a detached node and a direct listener never fires. So we delegate on the root: when a click hits a (redrawn)
  // new button, call __submit on the form it belongs to. doSubmit has a re-entrancy guard,
  // so even if it also fires from the button's own click listener it submits only once.
  root.addEventListener('click', (e) => {
    const target = e.target;
    if (!t || !t.closest) return;
    const btn = t.closest('.step-input button[type="submit"], .step-input button.btn--primary');
    if (!btn || btn.disabled) return;
    const form = btn.closest('.step-input');
    if (form && typeof form.__submit === 'function') form.__submit();
  });
}

/** Walk up from the event target to its form's (stage, step) and record that field's current value into the draft. */
function saveDraftFromEvent(e) {
  const el = e.target;
  if (!el || !el.closest) return;
  const form = el.closest('.step-input');
  if (!form) return;
  // The form footer carries a "deploy / confirm" hint; use it to resolve the slot
  const hint = form.querySelector('.step-input__hint');
  const parts = String(hint && hint.textContent || '').split('/').map((s) => s.trim());
  if (parts.length !== 2 || !parts[0] || !parts[1]) return;
  const key = el.id && el.id.startsWith('inp-') ? el.id.slice(4) : el.name;
  if (!key) return;
  const slot = `${parts[0]}/${parts[1]}`;
  const draft = inputDrafts[slot] || (inputDrafts[slot] = {});
  draft[key] = el.type === 'checkbox' ? el.checked : el.value;
}

export function unmountRunDetail() {
  if (stopEvents) stopEvents();
  stopEvents = null;
  clearInterval(pollTimer);
  pollTimer = null;
  clearTimeout(ctxCountTimer);
  ctxCountTimer = null;
  clearTimeout(logPaintTimer);
  logPaintTimer = null;
  ctxTabLabel = null;
  console_ = null;
  logStatusHint = null;
  logsTabBtn = null;
  artifactsTabBtn = null;
  lastRenderKey = '';
  liveTarget = null;
}

const refreshSoon = debounce(() => load({ silent: true }), 400);

/** Patch one live log delta into the running step's embedded console (avoids a full page redraw). */
function patchLiveLog(log) {
  if (!liveTarget || tab !== 'overview') return;
  if (log.stage !== liveTarget.stage || log.step !== liveTarget.step) return;
  const stepEl = root.querySelector(
    `.step[data-stage="${cssAttr(liveTarget.stage)}"][data-step="${cssAttr(liveTarget.step)}"]`);
  // A collapsed stage draws no rows: there is no console to patch, and asking for a full redraw on
  // every single line turned into a refresh every 400ms — the page flickering for as long as the
  // reader kept the stage shut. Only a row that exists without its console is worth a redraw.
  if (!stepEl) return;
  const pre = stepEl.querySelector('.step__live');
  if (pre) {
    pre.appendChild(liveLine(log));
    while (pre.childNodes.length > 300) pre.removeChild(pre.firstChild);
    pre.scrollTop = pre.scrollHeight;
  } else {
    // The step just started: let a redraw add its console
    refreshSoon();
  }
}

/** Coalesce console repaints: a step can emit dozens of lines a second and each paint walks the buffer. */
function scheduleConsolePaint() {
  if (logPaintTimer || tab !== 'logs' || !console_) return;
  logPaintTimer = setTimeout(() => {
    logPaintTimer = null;
    if (tab === 'logs' && console_) console_.paint();
  }, 150);
}

async function load({ silent = false } = {}) {
  // Defer the silent refresh while focus is inside a form input: a full redraw interrupts typing and loses the caret.
  // The draft can restore values, but a redraw mid-typing is still jarring —— wait until focus leaves.
  // Only check editable controls: focus stays inside the form after a button click, and that should not block the refresh.
  const ae = document.activeElement;
  const typing = ae && ['INPUT', 'SELECT', 'TEXTAREA'].includes(ae.tagName)
    && !ae.disabled && typeof ae.closest === 'function' && ae.closest('.step-input');
  if (silent && typing) {
    setTimeout(() => refreshSoon(), 1200);
    return;
  }
  try {
    const [run, logs, artifacts, context, forms, ledger] = await Promise.all([
      api.run(runId),
      api.logs(runId, { limit: LOG_LIMIT }),
      api.artifacts(runId),
      // context can be large: values in the list are truncated by default, click a key to fetch the full value
      api.context(runId, { limit: 300, truncate: 400 }).catch(() => null),
      // Which steps need a form and what fields each form has (degrades to empty when the old backend lacks the endpoint)
      api.inputForms(runId).catch(() => null),
      // The ledger is resolved server-side from rows this run already has; a workflow without a
      // template answers `{template: null}` and the tab is simply not drawn.
      api.runLedger(runId).catch(() => null),
    ]);
    snapshot = run;
    state.current.data = run;
    state.current.logs = logs.items || [];
    state.current.artifacts = artifacts || [];
    state.current.context = context;
    ledgerData = ledger || null;
    if (forms) applyInputForms(forms);
    paint();
  } catch (err) {
    if (!silent) mount(root, ErrorAlert(err, { onRetry: () => load() }));
  }
}

/** Index the /input-forms result into { '<stage>/<step>': [fields...] } plus values. */
function applyInputForms(forms) {
  const next = {};
  const vals = {};
  const list = Array.isArray(forms) ? forms : (forms.items || []);
  for (const f of list) {
    if (!f || !f.stage || !f.step) continue;
    const key = `${f.stage}/${f.step}`;
    next[key] = f.spec || f.fields || f.inputs || [];
    if (f.values && Object.keys(f.values).length) vals[key] = f.values;
  }
  inputForms = next;
  inputValues = vals;
}

/** Look up the input field specs for a (stage, step); undefined when absent (StepRow then falls back to a plain trigger button). */
function specOf(stageName, stepName) {
  return inputForms[`${stageName}/${stepName}`];
}

/** Everything the page is drawn from, flattened to one string.
 *
 * A redraw replaces the whole page: the stage cards, the console, the scroll positions. That is
 * right when the run moved on and wasteful — visibly so — when the four-second poll came back with
 * the same picture. Log lines are deliberately not part of it: they arrive on their own and are
 * appended in place, whereas the counts in the tab strip are patched by paintTabCounts().
 */
function renderKey() {
  const run = snapshot;
  if (!run) return '';
  const stages = (run.stages || []).map((s) => [
    s.id, s.status, s.duration_ms, s.message || '', (s.report && s.report.summary) || '',
    (s.steps || []).map((x) => [
      x.id, x.status, x.duration_ms, x.attempt || 0, x.message || '',
      (x.stdout || '').length, (x.stderr || '').length, (x.artifacts || []).length,
    ].join(',')).join(';'),
  ].join('|')).join('\n');
  return [
    tab, run.status, run.duration_ms, run.message || '', run.workflow_sha256 || '',
    (state.current.artifacts || []).map((a) => a.id).join(','),
    ctxCount(), ctxQuery, JSON.stringify(inputValues),
    ledgerData ? JSON.stringify(ledgerData) : '-', stages,
  ].join('\n');
}

function hasLedger() {
  return Boolean(ledgerData && ledgerData.template);
}

/** Keep the "Logs 12" / "Artifacts 3" labels honest without redrawing the page. */
function paintTabCounts() {
  const set = (btn, key, n) => {
    if (btn && btn.firstChild && btn.firstChild.nodeType === Node.TEXT_NODE) {
      btn.firstChild.nodeValue = t(key, { p0: n });
    }
  };
  set(logsTabBtn, 'Logs {p0}', state.current.logs.length);
  set(artifactsTabBtn, 'Artifacts {p0}', state.current.artifacts.length);
}

function paint({ force = false } = {}) {
  const run = snapshot;
  if (!run) return;
  const key = renderKey();
  if (!force && key === lastRenderKey && root.querySelector('.run-tabpanel')) {
    paintTabCounts();
    // The poll also fetches the log tail: a line the SSE stream dropped should still appear.
    if (tab === 'logs' && console_) {
      console_.sync({ lines: state.current.logs });
      console_.paint();
    }
    return;
  }
  lastRenderKey = key;
  const active = ['running', 'pending', 'waiting'].includes(run.status);

  const head = h('div.page-head',
    h('div',
      h('div.page-head__title',
        h('a', { href: '#/releases', class: 'btn btn--ghost btn--sm', title: t('Back to releases') }, t('‹ Back')),
        h('h2', run.workflow || t('(unnamed)')),
        StatusBadge(run.status)),
      PageIntro({
        desc: h('span',
          h('span.mono', run.id), t(' · created '), TimeText(run.created_at),
          t(' · took '), fmtDuration(run.duration_ms),
          // Initiator (m0019): an empty string (old runs) is not rendered
          run.actor
            ? h('span', { title: actorTitle(run) }, ' · ', h('span.run-actor',
                h('span.run-actor__icon', { html: ACTOR_SVG }), run.actor))
            : null,
          run.message ? ` · ${runMessage(run.message)}` : ''),
        details: t('Overview shows stage and step progress, approval forms and artifacts. Logs stream live and filter by stage, step and level. Context holds the variables this run used; artifacts can be previewed and downloaded.'),
      })),
    h('div.page-head__actions',
      // Live connection indicator: on disconnect the dot turns grey and the tooltip says "connection lost, reconnecting…" (UI-P0-3)
      LiveDot(),
      active ? h('button.btn.btn--danger.btn--sm', { onclick: doCancel }, t('Cancel run')) : null,
      h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')),
      h('button.btn.btn--danger.btn--sm', {
        disabled: active,
        onclick: doDelete,
      }, t('Delete'))));

  const stages = run.stages || [];
  const okStages = stages.filter((s) => s.status === 'success').length;
  const steps = stages.flatMap((s) => s.steps || []);

  // Track the currently running step, used for live log delta patching
  liveTarget = null;
  for (const st of stages) {
    for (const s of (st.steps || [])) {
      if (s.status === 'running') { liveTarget = { stage: st.name, step: s.name }; break; }
    }
    if (liveTarget) break;
  }

  const stats = h('div.stats',
    StatCard({ label: t('Stages'), value: `${okStages}/${stages.length}`, tone: run.status === 'failed' ? 'failed' : 'success' }),
    StatCard({ label: t('Steps'), value: steps.length }),
    StatCard({ label: t('Failed steps'), value: steps.filter((s) => s.status === 'failed').length, tone: 'failed' }),
    StatCard({ label: t('Artifacts'), value: (state.current.artifacts || []).length }),
    StatCard({ label: t('Backend'), value: run.backend || '—' }));

  // Overall run progress bar
  const doneSteps = steps.filter((s) => ['success', 'failed', 'skipped', 'canceled', 'timed_out'].includes(s.status)).length;
  const pct = steps.length ? Math.round((doneSteps / steps.length) * 100) : 0;
  const progress = h('div.run-progress',
    h('div.run-progress__bar', h('div.run-progress__fill', { style: { width: `${pct}%` } })),
    h('div.run-progress__label', t('{p0}/{p1} steps · {p2}%', { p0: doneSteps, p1: steps.length, p2: pct })));

  // A workflow with no ledger template has no tab: an empty "Ledger" entry on somebody's run
  // page would read as "this is broken" rather than "nobody configured one".
  const hasLedgerTab = hasLedger();
  if (tab === 'ledger' && !hasLedgerTab) tab = 'overview';

  const tabs = h('div.tabs', { role: 'tablist' },
    tabBtn('overview', t('Overview')),
    logsTabBtn = tabBtn('logs', t('Logs {p0}', { p0: state.current.logs.length })),
    artifactsTabBtn = tabBtn('artifacts', t('Artifacts {p0}', { p0: state.current.artifacts.length })),
    hasLedgerTab ? tabBtn('ledger', t('Release evidence')) : null,
    tabBtn('audit', t('Audit')),
    // UI-P2-4: the count is its own node, so SSE can update just the number without a full redraw
    tabBtn('context', t('Context'), ctxTabLabel = h('span')),
    tabBtn('raw', t('Raw')));
  paintCtxCount();

  let body;
  if (tab === 'overview') body = overviewTab(run);
  else if (tab === 'logs') body = logsTab();
  else if (tab === 'artifacts') body = artifactsTab(run);
  else if (tab === 'ledger') body = ledgerTab();
  else if (tab === 'audit') body = auditTab();
  else if (tab === 'context') body = contextTab();
  else body = rawTab(run);

  // The tab body is the page's fill box: measured by polish, it scrolls under the tabs, so the run
  // id, the stats and the tab strip stay put while a long stage list or a console is being read.
  // `stretch` rather than a cap: the body is a frame around one pane, and a frame that stops at its
  // content (a 420px console in a 900px window) leaves the rest of the window blank underneath.
  //
  // The height is carried over from the previous paint (when polish had given the box one) so the
  // redraw does not render the content at natural height for a frame and snap back — with a log
  // console inside, that frame is tens of thousands of pixels tall.
  const panel = h('div.mt-4.run-tabpanel', { dataset: { fill: 'stretch' } }, body);
  if (panelHeight) {
    panel.style.height = `${panelHeight}px`;
    panel.dataset.filled = '1';
  }
  const keepScroll = panelScrollTab === tab ? panelScroll : 0;
  panel.addEventListener('scroll', () => {
    panelScroll = panel.scrollTop;
    panelScrollTab = tab;
  }, { passive: true });
  mount(root, head, stats, progress, tabs, panel);
  if (keepScroll) panel.scrollTop = keepScroll;
  requestAnimationFrame(() => {
    if (!panel.isConnected) return;
    // Only remember a height polish actually gave the box: on a short window or a phone it clears
    // it, and caching the natural height would pin the next redraw to a page-long panel.
    panelHeight = panel.dataset.filled === '1'
      ? Math.round(panel.getBoundingClientRect().height) : 0;
  });
  if (tab === 'logs' && console_) {
    console_.paint();
    console_.restore();
  }
}

/** Tab button; when countNode is passed in it is wrapped in .tab__count (outside code can change only its text, no full redraw) */
function tabBtn(name, label, countNode = null) {
  return h('button', {
    class: `tab${tab === name ? ' is-active' : ''}`,
    role: 'tab',
    onclick: () => {
      tab = name;
      if (name === 'audit') ensureAudit();
      paint();
    },
  }, label, countNode ? h('span.tab__count', countNode) : null);
}

function overviewTab(run) {
  const stages = run.stages || [];
  // No rerun button while running: an injected execution would fight the running engine over state
  const canRerun = !['running', 'pending', 'waiting'].includes(run.status);
  // A manual trigger only makes sense while the run is still active (blocked on a manual gate)
  const canTrigger = ['running', 'pending', 'waiting'].includes(run.status);
  if (!stages.length) {
    return h('div.card', h('div.card__body', EmptyState({ icon: '🧩', title: t('No stages yet'), desc: t('It may have just started, or been canceled.') })));
  }
  const pipe = h('div.pipeline');
  for (const st of stages) {
    // Attach submitted input values + unsubmitted drafts onto the step object:
    // StepRow's form uses them to prefill (a half-typed value survives refresh / redraw)
    for (const s of (st.steps || [])) {
      const key = `${st.name}/${s.name}`;
      const vals = { ...(inputValues[key] || {}), ...(inputDrafts[key] || {}) };
      if (Object.keys(vals).length) s.input_values = vals;
    }
    pipe.appendChild(StageCard(st, {
      onPreview: previewArtifact,
      onRerun: canRerun ? doRerun : null,
      onTrigger: canTrigger ? doTrigger : null,
      // Steps with inputs submit via the form (submitStepInputs); a plain manual step still uses the trigger
      onInputs: canTrigger ? doSubmitInputs : null,
      inputSpecOf: specOf,
      openByDefault: st.status !== 'success',
      openState: openPanels,
      liveLogs,
      onDownload: (a) => api.downloadUrl(run.id, a.rel_path),
    }));
  }
  return h('div.stack--lg',
    pipe,
    h('div.card',
      h('div.card__head', h('div.card__title', t('Run info'))),
      h('div.card__body',
        KeyValue([
          ['run_id', run.id],
          ['workflow', run.workflow],
          [t('Workflow file'), run.workflow_path],
          [t('Workflow snapshot'), snapshotCell(run)],
          ['backend', run.backend],
          // UI-16: absolute here — start and end are two different moments, and "1 hour ago"
          // for both reads as if nothing happened in between. Relative time is in the tooltip.
          [t('Begin'), TimeText(run.started_at, { ago: false })],
          [t('End'), TimeText(run.finished_at, { ago: false })],
          [t('Parameters'), JSON.stringify(run.params || {})],
        ]))));
}

/* workflow snapshot: this run used the yml as of submission; later edits in the source dir do not affect it.
   The value is clickable —— open it to see the source, handy for checking "which one actually ran". */
function snapshotCell(run) {
  const sha = (run.workflow_sha256 || '').slice(0, 12);
  const rev = (run.workflow_rev || '').slice(0, 12);
  if (!sha) return '—';
  const label = rev ? `${rev} · ${sha}` : sha;
  return h('span.row.row--wrap',
    h('span.mono', label),
    h('button.btn.btn--sm', {
      onclick: async () => {
        try {
          const snap = await api.runWorkflow(run.id);
          Modal({
            title: t('Workflow snapshot · {p0}', { p0: run.workflow }),
            width: 'min(760px, 100%)',
            body: h('div.stack',
              h('div.card__sub',
                rev ? `git rev ${rev} · ` : '', `sha256 ${snap.sha256 || ''}`),
              h('div.field__hint', t('This is the definition this run used; later edits to the source do not affect it.')),
              CodeBlock(snap.content || '')),
            actions: [{ label: t('Close'), onClick: ({ close }) => close() }],
          });
        } catch (e) {
          toast(e.message || t('Failed to load snapshot'), { kind: 'error' });
        }
      },
    }, t('View source')));
}

/**
 * Search feedback for the console: "{p0} of {p1} lines matched", or the bad-regex notice.
 * Module-level on purpose — the console outlives the toolbar it sits in, so a per-redraw closure
 * would keep reporting into a hint node the page no longer shows.
 */
function setLogStatus(info) {
  const hint = logStatusHint;
  if (!hint) return;
  hint.textContent = info.error
    || (logQuery.trim() ? t('{p0} of {p1} lines matched', { p0: info.matched, p1: info.total }) : '');
  hint.classList.toggle('is-error', Boolean(info.error));
}

function logsTab() {
  // UI-P2-3: match count / invalid regex hint, placed to the right of the search box
  const hint = h('span.log-search__hint', { 'aria-live': 'polite' });
  logStatusHint = hint;
  const setStatus = setLogStatus;
  const input = h('input.input.input--sm', {
    placeholder: logRegex ? t('Regex search…  e.g. error|warn') : t('Search logs…'),
    value: logQuery, style: { width: '220px' },
    oninput: debounce((e) => { logQuery = e.target.value; console_.setFilter({ query: logQuery }); }, 160),
  });
  // Mode toggle: on press write back to module-level state, sync aria-pressed, and redraw the console
  const modeBtn = (label, title, get, set) => h('button.log-toggle', {
    type: 'button', title, 'aria-pressed': String(get()),
    onclick: (e) => {
      set(!get());
      e.currentTarget.setAttribute('aria-pressed', String(get()));
    },
  }, label);

  // The step dropdown depends on the current stage: rebuild it after a stage is picked, otherwise it stays empty
  let stepSel = null;
  const rebuildStepOptions = () => {
    if (!stepSel) return;
    stepSel.replaceChildren(
      levelOption('', t('All steps'), logStep),
      ...currentStageSteps().map((n) => levelOption(n, n, logStep)));
  };

  const toolbar = h('div.log-toolbar',
    h('div.log-search',
      h('span.log-search__icon', { 'aria-hidden': 'true' }),
      input,
      modeBtn('.*', t('Match as regex (e.g. error|warn, ^deploy)'),
        () => logRegex,
        (v) => {
          logRegex = v;
          input.placeholder = v ? t('Regex search…  e.g. error|warn') : t('Search logs…');
          console_.setMode({ regex: v });
        }),
      modeBtn('Aa', t('Case sensitive'),
        () => logCase,
        (v) => { logCase = v; console_.setMode({ caseSensitive: v }); }),
      hint),
    h('select.select.select--sm', {
      onchange: (e) => { logLevel = e.target.value; console_.setFilter({ level: logLevel }); },
    },
      levelOption('', t('All levels'), logLevel),
      levelOption('info', 'info', logLevel),
      levelOption('warn', 'warn', logLevel),
      levelOption('error', 'error', logLevel)),
    h('select.select.select--sm', {
      title: t('Filter by stage'),
      onchange: (e) => {
        logStage = e.target.value; logStep = '';
        rebuildStepOptions();
        console_.setFilter({ stage: logStage, step: '' });
      },
    },
      levelOption('', t('All stages'), logStage),
      ...(snapshot?.stages || []).map((s) => levelOption(s.name, s.display || s.name, logStage))),
    h('select.select.select--sm', {
      title: t('Filter by step'),
      ref: (el) => { stepSel = el; },
      onchange: (e) => { logStep = e.target.value; console_.setFilter({ step: logStep }); },
    },
      levelOption('', t('All steps'), logStep),
      ...currentStageSteps().map((n) => levelOption(n, n, logStep))),
    h('div.toolbar__spacer'),
    h('span.subtle',
      state.current.logs.length >= LOG_LIMIT
        ? t('{p0} lines shown. Download for the full log.', { p0: state.current.logs.length })
        : t('{p0} lines', { p0: state.current.logs.length })),
    h('button.btn.btn--sm', {
      title: t('Copy loaded logs (up to 5000 lines)'),
      onclick: () => {
        const text = state.current.logs.map((l) => `${(l.ts || '').slice(11, 19)} ${l.level} ${l.message}`).join('\n');
        navigator.clipboard?.writeText(text).then(
          () => toast(t('Logs copied'), { kind: 'success' }),
          () => toast(t('Copy failed'), { kind: 'error' }));
      },
    }, t('Copy')),
    // UI-P2-2: the view loads only LOG_LIMIT lines, long runs get truncated —— download goes through the server export for the full log
    h('button.btn.btn--sm', {
      title: logLevel || logStage || logStep
        ? t('Download full logs (with current level/stage/step filters)')
        : t('Download full logs (untruncated)'),
      onclick: () => downloadLogs(),
    }, t('Download')));

  // One console for the life of the page: built on the first visit to the tab, then carried over
  // into each redraw with a fresh line buffer. Building a new one per redraw re-rendered every line
  // and threw the scroll position away — the tab blinked for as long as the run kept logging.
  if (console_) {
    console_.node.remove();
    console_.sync({
      lines: state.current.logs,
      filter: { query: logQuery, level: logLevel, stage: logStage, step: logStep },
      mode: { regex: logRegex, caseSensitive: logCase },
    });
  } else {
    console_ = LogConsole({
      lines: state.current.logs, query: logQuery, level: logLevel,
      stage: logStage, step: logStep,
      regex: logRegex, caseSensitive: logCase, onStatus: setStatus,
    });
  }
  return h('div.card.card__body--flush.log-card',
    toolbar,
    console_.node);
}

/**
 * UI-P2-2: download the full log.
 * Logs in the view are cut off by the backend limit (especially on long-running pipelines), so the download must go
 * through the server export endpoint; here we only decide the export scope (all / current filter only) and the format.
 */
function downloadLogs() {
  const filtered = Boolean(logLevel || logStage || logStep);
  const base = { stage: logStage, step: logStep, level: logLevel };
  const hit = (fmt, scope) => {
    const href = api.logsDownloadUrl(runId, { fmt, ...scope });
    // <a download> rather than window.open: the latter gets blocked as a popup
    const a = h('a', { href, download: '', style: { display: 'none' } });
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast(scope === base && filtered ? t('Start download (current filters)') : t('Start full download'),
      { kind: 'success' });
  };

  if (!filtered) {
    hit('text', { stage: '', step: '', level: '' });
    return;
  }
  Modal({
    title: t('Download logs'),
    body: h('div.stack',
      h('div.subtle', t('Filters are active. Export all logs or only the filtered part?')),
      h('div.row.row--wrap.mt-3',
        ...Object.entries(base).filter(([, v]) => v)
          .map(([k, v]) => h('span.chip', `${k}: ${v}`)))),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      { label: t('Filtered only'), onClick: ({ close }) => { hit('text', base); close(); } },
      {
        label: t('All logs'),
        kind: 'primary',
        onClick: ({ close }) => { hit('text', { stage: '', step: '', level: '' }); close(); },
      },
    ],
  });
}

function levelOption(value, text, current) {
  const el = h('option', { value }, text);
  if (value === current) el.selected = true;
  return el;
}

/** Step names of the currently selected stage (dropdown options for filtering logs by step). */
function currentStageSteps() {
  const st = (snapshot?.stages || []).find((s) => s.name === logStage);
  return (st?.steps || []).map((s) => s.name);
}

function ctxCount() {
  const c = state.current.context;
  return c && c.count != null ? c.count : 0;
}

/* UI-P2-4: the Context count used to look like it "does not update with SSE" ——
   root cause: the count was only recomputed on a full paint(), and paint() depends on refreshSoon() (400ms debounce +
   "defer while focus is in an input"). While a running step keeps emitting logs the count sat on the old value for ages;
   and with the Context tab already open, a full redraw also wiped the search box and the scroll position.

   So the count is now a node of its own that can be updated incrementally:
   - on a step-finish event bump it locally by 1 so the number reacts at once (no waiting for the API);
   - then asynchronously fetch the real count to correct it —— one step may write several keys
     (step name + register + ansible_facts), so the local +1 is just a placeholder, the API value wins;
   - when the number changes only that one text node is touched, paint() is not triggered. */
let ctxTabLabel = null;
let ctxCountTimer = null;


function paintCtxCount() {
  if (!ctxTabLabel) return;
  const next = String(ctxCount());
  if (ctxTabLabel.textContent !== next) ctxTabLabel.textContent = next;
}

let ctxCountWarned = false;

/** Fetch the real count once and correct the label (keep the local estimate on failure, log the first failure to console) */
function syncCtxCount() {
  if (!runId) return;
  clearTimeout(ctxCountTimer);
  ctxCountTimer = setTimeout(async () => {
    try {
      const res = await api.context(runId, { limit: 1, truncate: 80 });
      if (!res || res.count == null) return;
      if (!state.current.context) state.current.context = { count: 0, items: [] };
      // Write back only when the number really changed: same number means same items, overwriting would just make the tab flicker
      if (res.count === state.current.context.count) return;
      state.current.context.count = res.count;
      paintCtxCount();
    } catch (err) {
      // The next step event will correct it again, but repeated failures mean the API / network is broken, so leave at least one clue
      if (!ctxCountWarned) {
        ctxCountWarned = true;
        console.warn('[clearflight] failed to sync the context count (the run is unaffected)', err);
      }
    }
  }, 250);
}

/** A finishing step always adds context entries (the engine writes step.name / register / facts), so bump locally by 1 */
function bumpCtxCount() {
  if (!state.current.context) return;
  state.current.context.count = (state.current.context.count || 0) + 1;
  paintCtxCount();
  syncCtxCount();
}

function contextTab() {
  const ctx = state.current.context;
  if (!ctx || !ctx.count) {
    return h('div.card', h('div.card__body',
      EmptyState({
        icon: '🧠',
        title: t('No context yet'),
        desc: t('Declare register on a step and its result is written to this run\'s context for later stages and steps to read.'),
      })));
  }

  const q = ctxQuery.trim().toLowerCase();
  const items = (ctx.items || []).filter((it) => !q
    || String(it.key).toLowerCase().includes(q)
    || String(it.stage || '').toLowerCase().includes(q)
    || String(it.step || '').toLowerCase().includes(q));

  // scope=var entries have no stage/step, group them separately as "initial variables"
  const groups = new Map();
  for (const it of items) {
    const g = it.scope === 'var' ? t('Initial / built-in variables') : `${it.stage || '-'} / ${it.step || '-'}`;
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(it);
  }

  const rows = [];
  for (const [group, list] of groups) {
    rows.push(h('div.subtle.mt-3', group));
    for (const it of list) {
      rows.push(h('div', { class: 'ctx-row' },
        h('button', {
          class: 'ctx-key mono',
          title: t('View full value'),
          onclick: () => showContextKey(it),
        }, String(it.key)),
        h('span.ctx-tag', { class: it.builtin ? 'ctx-tag ctx-tag--builtin' : 'ctx-tag' },
          it.builtin ? t('Built-in') : (it.scope || '')),
        it.status ? h('span.ctx-tag', STATUS_TEXT[it.status] || it.status) : null,
        // Values default to a summary (objects / arrays report their field count, long text is cut to 80 chars).
        // A step result is easily hundreds of characters; spilling it into the row turns the whole page into a wall of JSON.
        h('span.ctx-value mono', previewValue(it)),
        // Short scalars need no "view" —— the value is right there, one more click is pointless
        valueFolded(it)
          ? h('button.ctx-open', {
            type: 'button',
            title: t('View full value'),
            onclick: () => showContextKey(it),
          }, t('View'))
          : null));
    }
  }

  return h('div.card',
    h('div.card__head',
      h('div.card__title', t('Context ({p0} keys)', { p0: ctx.count })),
      h('div.card__sub', t('register results + initial variables, shared across stages and steps'))),
    h('div.card__body',
      h('div.log-toolbar',
        h('div.log-search',
          h('span.log-search__icon', { 'aria-hidden': 'true' }),
          h('input.input.input--sm', {
            placeholder: t('Search key / stage / step…'), value: ctxQuery,
            oninput: debounce((e) => { ctxQuery = e.target.value; paint(); }, 160),
          })),
        h('div.toolbar__spacer'),
        h('span.subtle', t('Showing {p0} / {p1}', { p0: items.length, p1: ctx.count }))),
      items.length ? h('div.stack', ...rows)
        : h('div.subtle.mt-3', t('No matching keys'))));
}

/**
 * One-line summary of a value.
 *
 * The test is "can it be read at a glance":
 *  - short scalars (numbers / booleans / short strings) are shown directly —— hiding them costs an extra click
 *  - objects / arrays report only shape and size (`{ … } 6 fields`), click "view" for the full content
 *  - long text is cut to 80 chars
 * A step result is usually an object of a few hundred characters; previously even `{changed: true, before: null, …}`
 * was spilled into the row, dozens of JSON rows per screen with nothing readable.
 */
const shapeOf = (o) => (Array.isArray(o)
  ? t('[ … ] {p0} items', { p0: o.length })
  : t('{ … } {p0} fields', { p0: Object.keys(o).length }));

/** The value may be a JSON string (that is how a step result is stored); when it parses, summarize it by structure. */
function maybeJson(s) {
  // Note: do not name a variable here t —— it shadows i18n's t() and throws "t.startsWith is not a function"
  const raw = s.trim();
  const looksJson = (raw.startsWith('{') && raw.endsWith('}'))
    || (raw.startsWith('[') && raw.endsWith(']'));
  if (!looksJson) return null;
  try { return JSON.parse(raw); } catch { return null; }
}

function previewValue(it) {
  const v = it.value;
  if (v === null || v === undefined) return 'null';
  if (typeof v === 'object') return shapeOf(v);
  const s = String(v);
  const parsed = maybeJson(s);
  if (parsed && typeof parsed === 'object') return shapeOf(parsed);
  // Long text already truncated by the backend: no longer a value you can read through, so just state its length
  if (it.truncated) return t('… long text, {p0}+ chars', { p0: s.length });
  return s.length > 80 ? `${s.slice(0, 80)}…` : s;
}

/** Whether the value is collapsed (only collapsed values need a "view" button). */
function valueFolded(it) {
  const v = it.value;
  if (v !== null && typeof v === 'object') return true;
  return Boolean(it.truncated) || String(v ?? '').length > 80;
}

async function showContextKey(it) {
  try {
    const full = await api.contextKey(runId, it.key, { stage: it.stage || '', step: it.step || '' });
    const text = typeof full.value === 'string'
      ? full.value : JSON.stringify(full.value, null, 2);
    Modal({
      title: String(it.key),
      width: 'min(880px, 100%)',
      body: h('div.stack',
        h('div.subtle', `${full.scope || '-'} · ${full.stage || '-'} / ${full.step || '-'}`
          + `${full.status ? ` · status=${full.status}` : ''} · seq=${full.seq}`),
        CodeBlock(text)),
      actions: [
        { label: t('Close'), onClick: ({ close }) => close() },
        {
          label: t('Copy'), kind: 'primary',
          onClick: () => {
            navigator.clipboard?.writeText(text).then(
              () => toast(t('Copied'), { kind: 'success' }),
              () => toast(t('Copy failed'), { kind: 'error' }));
          },
        },
      ],
    });
  } catch (err) {
    toast(err.message, { title: t('Failed to read'), kind: 'error' });
  }
}

/**
 * Raw data: show only the size by default, render the JSON on expand.
 * A single run snapshot is easily thousands of lines; spilling it out both stalls rendering and is unreadable ——
 * it exists for troubleshooting anyway, so look at it only when needed.
 */
function rawTab(run) {
  const text = JSON.stringify(run, null, 2);
  const lines = text.split('\n').length;
  const kb = (new TextEncoder().encode(text).length / 1024).toFixed(1);
  const body = h('div.card__body');
  let open = false;

  const render = () => {
    if (open) {
      mount(body, CodeBlock(text));
    } else {
      mount(body, h('div.subtle',
        t('Full run snapshot: stage / step / context / params. {p0} lines, about {p1} KB; expand to copy.', { p0: lines, p1: kb })));
    }
  };

  const toggle = h('button.btn.btn--sm', {
    type: 'button',
    onclick: () => {
      open = !open;
      toggle.textContent = open ? t('Collapse') : t('Expand');
      render();
    },
  }, t('Expand'));

  const copy = h('button.btn.btn--sm', {
    type: 'button',
    disabled: true,
    onclick: () => {
      navigator.clipboard?.writeText(text).then(
        () => toast(t('Raw JSON copied'), { kind: 'success' }),
        () => toast(t('Copy failed'), { kind: 'error' }));
    },
  }, t('Copy'));

  render();
  // Nothing is rendered while collapsed, so a copy button would be pointless; add it only when expanded
  const syncCopy = () => { copy.disabled = !open; };
  toggle.addEventListener('click', syncCopy);

  return h('div.card',
    h('div.card__head',
      h('div.card__title', t('Raw JSON')),
      h('div.row', h('span.subtle', { style: { fontSize: '12px' } }, t('{p0} lines · {p1} KB', { p0: lines, p1: kb })), copy, toggle)),
    body);
}

/** Load the run's action trail once; the tab is not the default view, so this is lazy. */
function ensureAudit(force = false) {
  if (auditLoading) return;
  if (auditPage && !force) return;
  auditLoading = true;
  auditError = null;
  api.runAudit(runId, { limit: AUDIT_LIMIT })
    .then((res) => { auditPage = res; })
    .catch((err) => { auditError = err; })
    .finally(() => {
      auditLoading = false;
      if (tab === 'audit') paint({ force: true });
    });
}

async function loadMoreAudit() {
  if (!auditPage || !auditPage.next_cursor) return;
  try {
    const res = await api.runAudit(runId, { limit: AUDIT_LIMIT, before: Number(auditPage.next_cursor) });
    auditPage = {
      items: [...(auditPage.items || []), ...(res.items || [])],
      has_more: res.has_more,
      next_cursor: res.next_cursor,
    };
    paint({ force: true });
  } catch (err) { toast(err.message, { kind: 'error' }); }
}

/** `/steps/<stage>/<step>/...` → "stage / step" */
function pathTarget(action) {
  const m = /\/steps\/([^/]+)\/([^/]+)\//.exec(action || '');
  return m ? `${m[1]} / ${m[2]}` : '';
}

/** Human-action vocabulary. Unknown actions keep their raw name — better than hiding them. */
function auditAction(a) {
  const d = a.details || {};
  const at = [d.stage, d.step].filter(Boolean).join(' / ');
  switch (a.action) {
    case 'run.create': return { label: t('Started the run'), sub: d.workflow || '' };
    case 'run.cancel': return { label: t('Canceled the run'), sub: '' };
    case 'run.rerun': return { label: t('Reran a step'), sub: at };
    case 'run.approve': return { label: t('Released a manual step'), sub: at };
    case 'run.input': {
      const fields = Array.isArray(d.fields) ? d.fields.join(', ') : '';
      return { label: t('Submitted step inputs'), sub: [at, fields].filter(Boolean).join(' · ') };
    }
    case 'run.delete': return { label: t('Deleted the run'), sub: '' };
    default:
      break;
  }
  // Rows written by the HTTP middleware before the handlers had their own audit calls. They
  // are the same actions under a path-shaped name — map them so an old run reads like a new
  // one instead of showing a 70-character URL in the middle of the table.
  if (a.target_type === 'http') {
    if (/\/inputs$/.test(a.action)) return { label: t('Submitted step inputs'), sub: pathTarget(a.action) };
    if (/\/trigger$/.test(a.action)) return { label: t('Released a manual step'), sub: pathTarget(a.action) };
    return { label: t('Called an endpoint'), sub: a.action.replace(/^(\w+)\s+\/api\/v1\/runs\/[^/]+/, '$1 …') };
  }
  return { label: a.action, sub: '' };
}

/** "alice", "system", or a schedule's label with a chip saying where the name came from. */
function auditActor(a) {
  const d = a.details || {};
  const name = a.actor || t('Unknown');
  const who = name === 'system' ? t('System') : name;
  return d.actor_source === 'schedule'
    ? h('span', who, ' ', h('span.chip', t('Schedule')))
    : h('span', who);
}

function auditTab() {
  if (auditError) return h('div.card', h('div.card__body', ErrorAlert(auditError, { onRetry: () => ensureAudit(true) })));
  if (!auditPage) {
    return h('div.card', h('div.card__body',
      h('div.skeleton.skeleton--block'), h('div.skeleton.skeleton--block')));
  }
  const items = auditPage.items || [];
  if (!items.length) {
    return h('div.card', h('div.card__body', EmptyState({
      icon: '🧾', title: t('No actions recorded'),
      desc: t('Starting the run, cancelling it, releasing a manual step and submitting inputs all appear here.'),
    })));
  }
  return h('div.card',
    h('div.card__head',
      h('div.card__title', t('Audit')),
      h('div.row',
        h('span.card__sub', t('Who acted on this run')),
        h('button.btn.btn--sm', { onclick: () => ensureAudit(true) }, t('Refresh')))),
    h('div.card__body--flush',
      h('div.table-wrap',
        h('table.table',
          h('thead', h('tr',
            h('th', t('Time')), h('th', t('Action')),
            h('th', t('Actor')), h('th', t('Result')))),
          h('tbody', ...items.map(auditRow))))),
    auditPage.has_more
      ? h('div.card__foot', h('button.btn.btn--sm', { onclick: () => loadMoreAudit() }, t('Load more')))
      : null);
}

function auditRow(a) {
  const act = auditAction(a);
  const tone = a.outcome === 'success' ? 'success' : a.outcome === 'denied' ? 'canceled' : 'failed';
  const text = a.outcome === 'success' ? t('Success') : a.outcome === 'denied' ? t('Denied') : t('Failed');
  return h('tr',
    h('td.nowrap', TimeText(a.created_at)),
    h('td',
      h('div', act.label),
      act.sub ? h('div.subtle.mono.nowrap', { title: act.sub }, act.sub) : null),
    h('td', auditActor(a)),
    h('td', StatusBadge(tone, { text, title: t('Audit result: {p0}', { p0: a.outcome }) })));
}

function artifactsTab(run) {
  const items = state.current.artifacts || [];
  if (!items.length) {
    return h('div.card', h('div.card__body',
      EmptyState({ icon: '📦', title: t('No artifacts'), desc: t('Declare artifacts on a stage/step in the workflow to collect them.') })));
  }
  return h('div.card',
    h('div.card__head',
      h('div.card__title', t('Artifacts ({p0})', { p0: items.length })),
      h('div.card__sub', t('Text artifacts can be previewed; other types can be downloaded'))),
    h('div.card__body', ArtifactList(items, {
      onPreview: previewArtifact,
      // Same helper as the stage chips: the tab link used to be hand-built without the
      // tenant query, so it 404'd whenever the run belonged to a non-default application.
      onDownload: (a) => api.downloadUrl(run.id, a.rel_path),
    })));
}

/* ---------------------------------------------------------------- ledger tab

   A ledger is a projection: the template says which fields matter and where each value comes
   from, and every value is resolved from rows this run already produced (run row, context,
   artifacts, step reports). Nothing here is stored, so an empty field means "this run did not
   write it", not "the page failed". The drawing itself lives in `ledger-view.js`, shared with
   the template editor's preview. */

function ledgerTab() {
  const data = ledgerData || {};
  const tpl = data.template || {};
  const editHref = `#/ledger-templates?workflow=${encodeURIComponent(tpl.workflow || '')}`;

  const head = h('div.card__head',
    h('div',
      h('div.card__title', tpl.display || tpl.name || t('Release evidence')),
      h('div.card__sub', t('Resolved from this run every time it is opened; nothing is stored'))),
    h('div.row',
      h('button.btn.btn--sm', { onclick: copyLedger }, t('Copy')),
      h('a.btn.btn--sm', { href: api.runLedgerMarkdownUrl(runId), download: '' }, t('Download')),
      isAdmin()
        ? h('a.btn.btn--sm', { href: editHref, title: t('Edit this release evidence template') },
          t('Edit template'))
        : null));

  const stack = h('div.stack', h('div.card', head));
  stack.appendChild(LedgerView(data));
  return stack;
}

/** Copy the Markdown export (the audit-trail form) rather than a screenshot of the tab. */
async function copyLedger() {
  let text = '';
  try {
    const res = await fetch(api.runLedgerMarkdownUrl(runId), { credentials: 'same-origin' });
    if (!res.ok) throw new Error(t('Could not load the release evidence'));
    text = await res.text();
  } catch (err) {
    toast(err.message, { kind: 'error' });
    return;
  }
  try {
    await navigator.clipboard.writeText(text);
    toast(t('Copied to clipboard'));
  } catch (err) {
    toast(t('Your browser blocked the clipboard. Select the text and copy it manually.'),
      { kind: 'error' });
  }
}

async function previewArtifact(a) {
  try {
    const res = await api.preview(runId, a.rel_path);
    Modal({
      title: a.name,
      width: 'min(880px, 100%)',
      body: h('div.stack',
        h('div.subtle', t('{p0} · {p1} B{p2}', { p0: a.rel_path, p1: a.size, p2: res.truncated ? t(' · preview truncated') : '' })),
        CodeBlock(res.content)),
      actions: [
        { label: t('Close'), onClick: ({ close }) => close() },
        {
          label: t('Download'), kind: 'primary',
          onClick: () => { window.open(api.downloadUrl(runId, a.rel_path), '_blank', 'noopener'); },
        },
      ],
    });
  } catch (err) {
    toast(err.message, { title: t('Preview failed'), kind: 'error' });
  }
}

/* UI-P1-3: irreversible actions go through confirmDialog's onConfirm —— the button is disabled during the request, failures are reported inside the dialog. */
async function doCancel() {
  const yes = await confirmDialog({
    title: t('Cancel run'),
    message: t('The running step will be interrupted and unfinished downstream stages will be marked as skipped. Continue?'),
    confirmLabel: t('Cancel run'),
    onConfirm: () => api.cancelRun(runId),
  });
  if (!yes) return;
  toast(t('Cancel request sent'), { kind: 'warn' });
  load();
}

async function doRerun(stage, step) {
  const stageName = String(stage && stage.name || '');
  const stepName = String(step && step.name || '');
  if (!stageName || !stepName) return;
  try {
    const plan = await api.rerunPlan(runId, stageName, stepName);
    const items = plan.downstream || [];
    const shown = items.slice(0, 12);
    let mode = 'all';

    const list = items.length
      ? h('div.mono', { style: { marginTop: '8px', fontSize: '12px', lineHeight: '1.7' } },
          ...shown.map((d) => h('div', `· ${d.stage} / ${d.step}`)),
          items.length > shown.length
            ? h('div.subtle', t('…and {p0} more', { p0: items.length - shown.length }))
            : null)
      : null;

    const option = (value, title, desc) => h('label',
      { style: { display: 'flex', gap: '8px', alignItems: 'flex-start', marginTop: '12px', cursor: 'pointer' } },
      h('input', {
        type: 'radio', name: 'rerun-mode', value, checked: value === mode,
        style: { marginTop: '3px' },
        onchange: () => { mode = value; syncLabel(); },
      }),
      h('div',
        h('div', { style: { fontWeight: '600' } }, title),
        h('div.subtle', { style: { fontSize: '12px', marginTop: '2px' } }, desc)));

    const body = h('div',
      h('div', t('Rerun {p0} / {p1}.', { p0: stageName, p1: stepName })),
      items.length
        ? h('div',
          option('all', t('This step and its {p0} downstream steps', { p0: items.length }),
            t('Downstream steps rerun in order; their previous results are replaced.')),
          list,
          option('only', t('Only this step'),
            t('Downstream results stay as they are; they may read this step’s new output.')))
        : h('div.subtle', { style: { marginTop: '8px' } },
          t('This step has no downstream dependencies; only it will rerun.')));

    const label = () => (mode === 'only'
      ? t('Rerun 1 step')
      : t('Rerun {p0}', { p0: items.length ? ` +${items.length}` : '' }));

    let confirmBtn = null;
    const syncLabel = () => {
      if (!confirmBtn) return;
      confirmBtn.textContent = label();
      confirmBtn.dataset.label = label();
    };

    const modal = Modal({
      title: t('Rerun step'),
      body,
      actions: [
        { label: t('Cancel'), onClick: ({ close }) => close() },
        {
          label: label(), kind: 'primary', busyLabel: t('Rerunning…'),
          onClick: async ({ close, showError }) => {
            try {
              await api.rerunStep(runId, stageName, stepName, mode);
              close();
              toast(t('Rerun submitted: {p0} / {p1}', { p0: stageName, p1: stepName }), { kind: 'success' });
              load();
            } catch (err) { showError(err.message); }
          },
        },
      ],
    });
    confirmBtn = modal.root.querySelector('.modal__foot .btn--primary');
    syncLabel();
  } catch (err) { toast(err.message, { kind: 'error' }); }
}

async function doTrigger(stage, step) {
  const stageName = String(stage && stage.name || '');
  const stepName = String(step && step.name || '');
  if (!stageName || !stepName) return;
  try {
    await api.triggerStep(runId, stageName, stepName);
    toast(t('Triggered: {p0} / {p1}', { p0: stageName, p1: stepName }), { kind: 'success' });
    load();
  } catch (err) { toast(err.message, { kind: 'error' }); }
}

/**
 * Submit a step's input form.
 * Validation is the server's job (front-end controls are not trustworthy); here we only rethrow errors to the form
 * component, which marks fields red one by one; on success we toast and refresh the whole page (downstream steps then appear).
 */
async function doSubmitInputs(stage, step, values) {
  const stageName = String(stage && stage.name || '');
  const stepName = String(step && step.name || '');
  if (!stageName || !stepName) return;
  try {
    // Blur proactively: otherwise focus stays on the form button and keeps deferring the silent refresh after submit
    if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
    await api.submitStepInputs(runId, stageName, stepName, values);
    inputValues[`${stageName}/${stepName}`] = values;
    delete inputDrafts[`${stageName}/${stepName}`];
    toast(t('Input submitted: {p0}', { p0: stepName }), { kind: 'success' });
    await load({ silent: true });
  } catch (err) {
    // Rethrow so StepInputForm can mark the fields red; no toast here, to avoid duplicating the backend detail
    throw err;
  }
}

async function doDelete() {
  const yes = await confirmDialog({
    title: t('Delete run'),
    message: t('This also deletes the run\'s logs, artifact files and workspace, and cannot be undone. Delete?'),
    confirmLabel: t('Delete'),
    onConfirm: () => api.deleteRun(runId),
  });
  if (!yes) return;
  toast(t('Deleted'), { kind: 'success' });
  navigate('/releases');
}

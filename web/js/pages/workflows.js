/* Workflow page: list + structure preview + start a run. */

import { api } from '../api.js';
import {
  EmptyState, ErrorAlert, Modal, PageIntro, StatusBadge, Toolbar, toast,
  FieldHint,
} from '../components.js';
import { esc, h, mount } from '../dom.js';
import { ParamsForm, paramFieldErrors } from '../params-form.js';
import {
  credentialGapMessage, credentialGapNode, personalCredentialGaps,
} from '../user-credentials.js';
import { navigate } from '../router.js';
import { state } from '../store.js';
import { t } from '../i18n/index.js';

let root = null;
// Kept outside paint() so a repaint (Refresh) does not silently drop what you were looking for.
let query = '';

export function mountWorkflows(el) {
  root = el;
  mount(root, h('div.stack', h('div.skeleton.skeleton--title'), h('div.skeleton.skeleton--block')));
  load();
}

async function load() {
  try {
    state.workflows = await api.workflows();
    paint();
  } catch (err) {
    mount(root, ErrorAlert(err, { onRetry: load }));
  }
}

/* Where this application's workflows come from.
 *
 * The list endpoint already reads the right place per application (the git checkout for a
 * repository-backed app, `workflow_dirs` otherwise), but the count line used to name
 * `settings.workflow_dirs` unconditionally -- for a git app that is the global `examples/`
 * directory, which holds none of the listed workflows. Say "repository x @ sha" instead.
 */
function currentApp() {
  return (state.applications || []).find((a) => a.id === state.applicationId) || null;
}

function fromRepo() {
  const app = currentApp();
  return !!(app && app.workflow_source === 'git' && app.workflow_repo);
}

function repoLabel(app) {
  const repo = String(app.workflow_repo || '')
    .replace(/^[a-z+]+:\/\//i, '')     // https:// / ssh:// adds nothing at this width
    .replace(/\.git$/, '');
  const sub = String(app.workflow_subdir || '').replace(/^\/+|\/+$/g, '');
  return sub ? `${repo}/${sub}` : repo;
}

function countLine(total) {
  if (!fromRepo()) {
    const dirs = state.system?.settings?.workflow_dirs || [];
    // `settings` is trimmed for anyone who is not an operator (the directory layout is
    // diagnostic), so the sentence has to survive without the paths.
    return dirs.length
      ? t('{p0} workflows · scanned directories: {p1}', { p0: total, p1: dirs.join(', ') })
      : t('{p0} workflows · server-local directory', { p0: total });
  }
  const app = currentApp();
  const rev = String(app.workflow_rev || '').slice(0, 12);
  return rev
    ? t('{p0} workflows · repository {p1} @ {p2}', { p0: total, p1: repoLabel(app), p2: rev })
    : t('{p0} workflows · repository {p1}', { p0: total, p1: repoLabel(app) });
}

function introDetails() {
  return (fromRepo()
    ? t('Read-only. These come from the application\'s repository at the commit above. Push, then sync on the Applications page to pick up new commits.')
    : t('Read-only: save the YAML file under the workflow directory, then click Refresh.')) +
    t('Click "Run" on a card to start an execution with form parameters.');
}

function paint() {
  const items = state.workflows;
  const countEl = h('div.grow.subtle.wf-count');
  const list = h('div.card-grid', ...items.map(card));
  const noMatch = h('div.subtle.wf-nomatch', { style: { display: 'none' } }, t('No workflows match your search'));

  /* Filtering hides cards instead of rebuilding the list: rebuilding on every keystroke would
     discard which structures the reader had opened. */
  function applyFilter() {
    const needle = query.trim().toLowerCase();
    let shown = 0;
    for (const el of list.children) {
      const hit = !needle || (el.dataset.search || '').includes(needle);
      el.style.display = hit ? '' : 'none';
      if (hit) shown += 1;
    }
    noMatch.style.display = (shown || !items.length) ? 'none' : '';
    countEl.textContent = needle
      ? t('{p0} of {p1} workflows', { p0: shown, p1: items.length })
      : countLine(items.length);
  }

  const toolbar = Toolbar(
    h('input.input.input--sm', {
      type: 'search',
      value: query,
      placeholder: t('Search workflows'),
      style: { width: '220px' },
      oninput: (e) => { query = e.target.value; applyFilter(); },
    }),
    countEl,
    h('button.btn.btn--sm', { onclick: load }, t('Refresh')));

  if (!items.length) {
    // The empty state has no cards to count, but the line still has to say *where* this
    // application's workflows are supposed to come from -- that is the answer to "why is
    // this page empty", and `applyFilter()` is not reached on this path.
    countEl.textContent = countLine(0);
    mount(root, h('div.page-head', h('div', h('h2', t('Workflows')))), toolbar,
      EmptyState({
        icon: '🧾',
        title: t('No workflows found'),
        desc: fromRepo()
          ? t('The repository has no workflow YAML yet. Add one, then sync the repository on the Applications page.')
          : t('Put *.yml files under the workflow directory (default examples/); a workflow needs name and stages.'),
      }));
    return;
  }

  mount(root,
    h('div.page-head',
      h('div',
        h('div.page-head__title', h('h2', t('Workflows'))),
        PageIntro({
          desc: t('One workflow is one YAML file. Each stage runs a series of Ansible modules.'),
          details: t('Pipelines live in YAML: vars (with defaults), stages (phases) and steps (actions).') +
            introDetails(),
        }))),
    toolbar,
    list,
    noMatch);
  applyFilter();
}

function card(wf) {
  const stageList = h('div.stack--sm');
  for (const st of wf.stages) {
    stageList.appendChild(h('div.card.card__body', { style: { padding: '10px 14px' } },
      h('div.row.row--wrap',
        h('strong', st.display || st.name),
        // parallel_effective is resolved server-side from the global flag; parallel is the norm, so no chip — warn only when truly serial
        st.parallel_effective === false ? h('span.chip', 'serial') : null,
        st.needs.length ? h('span.chip', `needs: ${st.needs.join(', ')}`) : null,
        h('span.grow'),
        h('span.subtle', t('{p0} steps', { p0: st.steps.length }))),
      h('div.stack--sm.mt-2', ...st.steps.map((s) => h('div.wf-step',
        h('span.wf-step__name.mono', { title: s.name }, s.name),
        h('span.chip.wf-step__module', s.module),
        (s.inputs && s.inputs.length)
          ? h('span.chip.chip--accent', { title: t('Gate step: pauses and waits for {p0}', { p0: s.inputs.join('、') }) },
              t('Input: {p0}', { p0: s.inputs.join('、') }))
          : null,
        (s.needs && s.needs.length) ? h('span.chip', `← ${s.needs.join(', ')}`) : null,
        s.description ? h('span.subtle.wf-step__desc', { title: s.description }, s.description) : null)))));
  }

  const gateCount = wf.stages.flatMap((s) => s.steps)
    .filter((s) => (s.inputs || []).length).length;

  // What the search box matches: name, description, file, and stage names -- the things a reader
  // would type. Steps are left out on purpose; a match on one step is a very noisy hit.
  const haystack = [wf.name, wf.description, wf.path, ...wf.stages.map((s) => s.display || s.name)]
    .filter(Boolean).join(' ').toLowerCase();

  return h('div.card', { dataset: { search: haystack } },
    h('div.card__head.wf-card__head',
      h('div',
        h('div.card__title', wf.name),
        h('div.card__sub', wf.description || wf.path)),
      h('div.row',
        h('span.chip', t('{p0} stages', { p0: wf.stages.length })),
        h('span.chip', t('{p0} steps', { p0: wf.total_steps })),
        gateCount ? h('span.chip.chip--accent', t('{p0} input gates', { p0: gateCount })) : null,
        wf.on_failure.length ? h('span.chip', `on_failure: ${wf.on_failure.join(',')}`) : null,
        h('button.btn.btn--primary.btn--sm', { onclick: () => openRun(wf) }, t('Runs')))),
    // Collapsed by default: fourteen workflows × every stage and step made the page thousands of
    // pixels long before the first card you wanted. <details> keeps it keyboard-reachable.
    h('details.wf-details',
      h('summary.wf-details__summary',
        h('span.wf-details__chevron', { 'aria-hidden': 'true' }),
        h('span', t('Stages and steps'))),
      h('div.card__body.wf-details__body', stageList)));
}

function openRun(wf) {
  // A step with inputs always stops for form entry regardless of this choice (engine semantics);
  // this switch only controls "whether a manual step without inputs also stops for human approval".
  const gatedSteps = wf.stages.flatMap((s) => s.steps)
    .filter((s) => (s.inputs || []).length).map((s) => s.name);
  const form = { backend: '', holdManual: false };
  const err = h('div.field__error');
  const credHost = h('div');
  const refreshGaps = async () => {
    mount(credHost, credentialGapNode(
      await personalCredentialGaps(wf.user_credentials || [])));
  };
  refreshGaps();
  const paramsForm = ParamsForm({ vars: wf.vars || {}, value: {} });
  const paramsHost = h('div.field', paramsForm);
  Modal({
    title: t('Run {p0}', { p0: wf.name }),
    body: h('div.stack',
      h('div.subtle', wf.path),
      gatedSteps.length
        ? h('div.alert.alert--info', { role: 'note' },
            t('This pipeline has {p0} input-gate steps: ', { p0: gatedSteps.length }),
            h('strong', gatedSteps.join('、')),
            t('. The run pauses there until you submit input on the run details page.'))
        : null,
      credHost,
      // Parameter form (UI-P0-2): built from the workflow's vars; empty means keep the default

      paramsHost,
      h('label.field',
        h('span.field__label', t('Execution backend')),
        h('select.select', { onchange: (e) => { form.backend = e.target.value; } },
          h('option', { value: '' }, t('Use server default')),
          h('option', { value: 'ansible' }, 'ansible-runner'),
          h('option', { value: 'local' }, t('Built-in executor')))),
      h('label.field',
        h('div.row',
          h('input.checkbox', {
            type: 'checkbox',
            onchange: (e) => { form.holdManual = e.target.checked; },
          }),
          h('span.field__label', t('Also pause manual steps (except approval gates) for approval'),
            FieldHint(t('Unchecked: manual steps without inputs pass automatically; steps with inputs always pause.'))))),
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
          const gaps = await personalCredentialGaps(wf.user_credentials || []);
          if (gaps.length) {
            err.textContent = credentialGapMessage(gaps)
              || t('Personal credentials are required before this run can start');
            return;
          }
          try {
            const run = await api.createRun({
              workflow: wf.name, params: got.params, backend: form.backend || null,
              auto_approve_manual: !form.holdManual,
            });
            toast(t('Started {p0}', { p0: wf.name }), { title: t('Running'), kind: 'success' });
            close();
            navigate(`/runs/${run.id}`);
          } catch (e) {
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

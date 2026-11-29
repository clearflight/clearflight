/* Release policy (Control): one system-wide template that constrains every application's workflow.
 *
 * Only system administrators may change it, but **anyone may read it** — users are entitled to know "why was my release blocked";
 * hiding it only makes people think the system is broken.
 *
 * Three sections: template overview (name/version/enforcement/switch), rule list, impact (application × workflow).
 * Editing uses a structured form; when that is not expressive enough, switch to "advanced (JSON)" and write the rule array.
 */

import { api } from '../api.js';
import {
  EmptyState, ErrorAlert, Modal, PageIntro, Toolbar, toast,
  FieldHint,
} from '../components.js';
import { h, mount } from '../dom.js';
import { isSystemAdmin } from '../auth.js';
import { t } from '../i18n/index.js';

let root = null;
let state_ = { template: null, status: null, loading: true, error: null };

/* All three tables below are functions, not constants: `t()` is evaluated per render so a
   language switch takes effect without reloading the page (see components.js STATUS_TEXT). */
const ENFORCEMENTS = () => [
  ['off', t('Off — not checked')],
  ['warn', t('Warn — flag but allow')],
  ['block', t('Block — refuse the release')],
];

/* Which fields each rule type needs. Field order is form order; `list` means a comma-separated multi-value. */
const RULE_FIELDS = () => ({
  require_stage: [
    { key: 'name', label: t('Stage name'), placeholder: 'verify', required: true },
    { key: 'min', label: t('Minimum count'), type: 'number', placeholder: '1' },
  ],
  allow_stages: [
    { key: 'names', label: t('Allowed stages (comma-separated)'), placeholder: 'build, test, deploy',
      required: true, list: true, wide: true },
  ],
  require_step: [
    { key: 'stage', label: t('Which stage'), placeholder: 'deploy', required: true },
    { key: 'trigger', label: t('Trigger type'), type: 'select',
      options: [['', t('(any)')], ['manual', t('Manual approval')], ['auto', t('Automatic')]] },
    { key: 'module', label: t('Module (optional)'), placeholder: 'debug' },
    { key: 'name', label: t('Step name (optional)'), placeholder: 'approve' },
  ],
  require_module: [
    { key: 'module', label: 'module', placeholder: 'clearflight_http_check', required: true },
    { key: 'stage', label: t('Restrict to stage (optional)'), placeholder: 'verify' },
  ],
  forbid_module: [
    { key: 'module', label: 'module', placeholder: 'shell', required: true },
    { key: 'stage', label: t('Restrict to stage (optional)'), placeholder: '' },
  ],
  require_order: [
    { key: 'stages', label: t('Stage order (comma-separated)'), placeholder: 'build, test, deploy',
      required: true, list: true, wide: true },
  ],
  require_var: [
    { key: 'names', label: t('Required variables (comma-separated)'), placeholder: 'app_name, image_tag',
      required: true, list: true, wide: true },
  ],
});

const RULE_LABELS = () => ({
  require_stage: t('Require a stage'),
  allow_stages: t('Allow only these stages'),
  require_step: t('Require a step inside a stage'),
  require_module: t('Require a module'),
  forbid_module: t('Forbid a module'),
  require_order: t('Stages must appear in order'),
  require_var: t('Require variables'),
});

const PRESETS = {
  blank: [],
  standard: [
    { id: 'has-build', type: 'require_stage', name: 'build', severity: 'error',
      message: 'Must have a build stage' },
    { id: 'has-test', type: 'require_stage', name: 'test', severity: 'error',
      message: 'Must have a test stage' },
    { id: 'order', type: 'require_order', stages: ['build', 'test', 'deploy'],
      severity: 'error', message: 'Stages must be ordered build → test → deploy' },
  ],
  strict: [
    { id: 'has-build', type: 'require_stage', name: 'build', severity: 'error' },
    { id: 'has-test', type: 'require_stage', name: 'test', severity: 'error' },
    { id: 'order', type: 'require_order', stages: ['build', 'test', 'deploy'],
      severity: 'error' },
    { id: 'approval-before-deploy', type: 'require_step', stage: 'deploy',
      trigger: 'manual', severity: 'error', message: 'The deploy stage must contain a manual approval step' },
    { id: 'no-shell', type: 'forbid_module', module: 'shell', severity: 'error',
      message: 'Raw shell in the pipeline is forbidden' },
  ],
};

export function mountControl(el) {
  root = el;
  state_ = { template: null, status: null, loading: true, error: null };
  paint();
  load();
}

export function unmountControl() {
  root = null;
}

async function load() {
  state_.loading = true;
  paint();
  try {
    const [tpl, status] = await Promise.all([
      api.controlTemplate(),
      api.controlStatus(),
    ]);
    state_.template = tpl.template || null;
    state_.status = status;
    state_.error = null;
  } catch (err) {
    state_.error = err;
  } finally {
    state_.loading = false;
    paint();
  }
}

function paint() {
  if (!root) return;

  if (!isSystemAdmin()) {
    mount(root, EmptyState({
      icon: '🔒',
      title: t('System administrator required'),
      desc: t('The release policy is system-wide; only system administrators can view or change it.'),
    }));
    return;
  }

  // The router already painted a page-shaped skeleton before this module finished loading; drawing
  // a second, differently shaped one made the content area visibly reflow before the data landed.
  if (state_.loading && !state_.template && !state_.status) return;
  if (state_.error) {
    mount(root, ErrorAlert(state_.error, { onRetry: load }));
    return;
  }

  const tpl = state_.template;
  mount(root,
    h('div.page-head', h('div',
      h('div.page-head__title', h('h2', t('Release policy'))),
      PageIntro({
        desc: t('System-wide baseline: one policy constrains every application’s workflows; non-compliant ones cannot be published or run'),
        details: t('Workflows stay free-form YAML and writing files is never blocked; the policy is enforced when you publish or run. Start with “warn” for a while, then switch to “block” once you are sure nothing is falsely flagged.'),
      }))),
    tpl ? templateCard(tpl) : emptyCard(),
    tpl ? scopeCard() : null);
}

/* ---------------------------------------------------------------- template overview */

function templateCard(tpl) {
  const ruleCount = (tpl.rules || []).length;
  const errorCount = (tpl.rules || []).filter((r) => (r.severity || 'error') === 'error').length;

  return h('div.card',
    h('div.card__head',
      h('div',
        h('div.card__title', tpl.name || t('Untitled policy')),
        h('div.card__sub', tpl.description || t('Applies system-wide')),
      ),
      h('div.row',
        h('span.chip', `v${tpl.version}`),
        h('span.chip', { class: tpl.enabled ? 'chip--accent' : '' },
          tpl.enabled ? t('Enabled') : t('Disabled')),
        h('button.btn.btn--primary.btn--sm', {
          onclick: () => openEditor(tpl),
        }, t('Edit')),
        h('button.btn.btn--sm', {
          onclick: () => toggleEnabled(tpl),
        }, tpl.enabled ? t('Deactivate') : t('Enable')))),
    h('div.card__body',
      h('div.row.row--wrap',
        h('span.subtle', t('Enforcement')),
        h('select.select.select--sm', {
          style: { width: '260px' },
          onchange: (e) => changeEnforcement(e.target.value),
        }, ...ENFORCEMENTS().map(([v, label]) => {
          const o = h('option', { value: v }, t(label));
          if (v === (tpl.enforcement || 'off')) o.selected = true;
          return o;
        })),
        h('span.chip', t('{p0} rules', { p0: ruleCount })),
        h('span.chip', t('{p0} blocking / {p1} warning',
          { p0: errorCount, p1: ruleCount - errorCount }))),
      h('div.stack--sm.mt-3',
        ...(tpl.rules || []).map((r, i) => ruleRow(r, i)),
        (tpl.rules || []).length ? null : h('div.subtle', t('No rules yet'))),
      h('div.row.mt-3',
        h('button.btn.btn--sm', { onclick: () => openEditor(tpl) }, t('+ Add rule')),
        h('div.grow'),
        h('button.btn.btn--sm', {
          onclick: openImport,
          title: t('Create or replace the policy from a YAML file'),
        }, t('Import YAML')),
        h('button.btn.btn--sm', {
          onclick: exportYaml,
          title: t('Download the policy as YAML, for git'),
        }, t('Export YAML')),
        h('button.btn.btn--sm.btn--ghost', {
          onclick: () => removeTemplate(tpl),
        }, t('Delete policy')))));
}

function ruleRow(rule, i) {
  const sev = rule.severity || 'error';
  return h('div.rule-row',
    h('span.rule-row__no', String(i + 1)),
    h('span.chip', t(RULE_LABELS()[rule.type] || rule.type)),
    h('span.rule-row__body',
      h('span.mono', rule.id || ''),
      rule.message ? h('span.subtle', rule.message) : null),
    h('span', {
      class: sev === 'error' ? 'chip chip--warn' : 'chip',
      title: sev === 'error' ? t('Block releases when non-compliant') : t('Only warn when non-compliant'),
    }, sev === 'error' ? t('Block') : t('Warn')));
}

function emptyCard() {
  return h('div.card',
    h('div.card__body',
      EmptyState({
        icon: '📐',
        title: t('No release policy configured'),
        desc: t('Once configured, every workflow is checked before publishing or running; with no policy nothing is checked (so upgrading changes nothing).'),
      }),
      h('div.row', { style: { justifyContent: 'center' } },
        h('button.btn.btn--primary', {
          onclick: () => openEditor(null, 'standard'),
        }, t('Create standard policy')),
        h('button.btn', {
          onclick: () => openEditor(null, 'strict'),
        }, t('Create strict policy')),
        h('button.btn', {
          onclick: () => openEditor(null, 'blank'),
        }, t('Start from scratch')),
        h('button.btn', { onclick: openImport }, t('Import YAML')))));
}

/* ---------------------------------------------------------------- impact */

function scopeCard() {
  const st = state_.status;
  if (!st) return null;
  const items = st.items || [];
  const bad = items.filter((x) => !x.compliant);
  const tpl = state_.template;
  const inactive = !tpl || !tpl.enabled || (tpl.enforcement || 'off') === 'off';

  return h('div.card',
    h('div.card__head',
      h('div',
        h('div.card__title', t('Impact')),
        h('div.card__sub', t('{p0} applications · {p1} workflows',
          { p0: st.applications, p1: st.workflows }))),
      h('div.row',
        h('span.chip.chip--accent', t('{p0} compliant', { p0: st.compliant })),
        bad.length ? h('span.chip.chip--warn', t('{p0} violating', { p0: bad.length })) : null,
        h('button.btn.btn--sm', { onclick: load }, t('Rescan')))),
    h('div.card__body',
      inactive
        ? h('div.field__hint',
          t('Nothing is blocked at this level. Below is what would be flagged if the policy were enabled.'))
        : null,
      bad.length
        ? h('div.stack--sm', ...bad.map(violationRow))
        : h('div.subtle', t('No workflow violates the policy'))));
}

function violationRow(item) {
  const first = (item.violations || [])[0];
  return h('div.row.row--wrap.rule-row',
    h('span.chip', item.application_name || item.application_id),
    h('span.mono', item.workflow),
    h('span.grow'),
    h('span.chip', { class: item.errors ? 'chip--warn' : '' },
      item.errors ? t('{p0} blocking', { p0: item.errors }) : null),
    h('span.chip', item.warns ? t('{p0} warnings', { p0: item.warns }) : null),
    first ? h('span.subtle.nowrap', { style: { maxWidth: '420px' } }, first.message) : null);
}

/* ---------------------------------------------------------------- YAML */

/** The policy as a file. Same shape the rules have in the API, so it can be committed next to
 *  the workflows it constrains and reviewed like any other change. */
async function exportYaml() {
  const tpl = state_.template;
  if (!tpl) return;
  // A name is free text; `download` gets a file name, so the characters a file system rejects
  // are replaced rather than handed to the browser.
  const file = `${String(tpl.name || 'release-policy').replace(/[\\/:*?"<>|]+/g, '-')}.yml`;
  try {
    const res = await api.exportControlTemplate();
    const text = (res && res.raw) || '';
    const url = URL.createObjectURL(new Blob([text], { type: 'text/yaml' }));
    const a = h('a', { href: url, download: file, style: { display: 'none' } });
    document.body.appendChild(a);
    a.click();
    a.remove();
    // Revoking in the same tick cancels the download in some browsers
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(t('Exported {p0}', { p0: file }), { kind: 'success' });
  } catch (err) {
    toast(err.message || t('Export failed'), { kind: 'error' });
  }
}

/* A shape to copy, not prose: the keys are English identifiers, so this is not translated. */
const YAML_SAMPLE = [
  'name: Platform release baseline',
  'enabled: true',
  'enforcement: warn',
  'rules:',
  '  - id: has-test',
  '    type: require_stage',
  '    name: test',
  '    severity: error',
  '    message: Every workflow needs a test stage',
  '  - id: approval-before-deploy',
  '    type: require_step',
  '    stage: deploy',
  '    trigger: manual',
].join('\n');

function openImport() {
  const area = h('textarea.textarea', {
    rows: 14, spellcheck: 'false', placeholder: YAML_SAMPLE,
    'aria-label': t('Policy YAML'),
  });
  const note = h('div');
  const file = h('input', {
    type: 'file', accept: '.yml,.yaml,text/yaml', style: { display: 'none' },
  });
  const picked = h('span.subtle', t('No file chosen'));

  const setNote = (text, kind) => {
    note.textContent = text || '';
    note.className = kind === 'danger' ? 'field__error' : 'subtle';
  };

  file.addEventListener('change', () => {
    const chosen = file.files && file.files[0];
    if (!chosen) return;
    if (chosen.size > 512 * 1024) {
      setNote(t('That file is larger than 512 KB'), 'danger');
      return;
    }
    chosen.text().then((text) => {
      area.value = text;
      picked.textContent = chosen.name;
      setNote('', '');
      file.value = '';      // picking the same file again must still fire `change`
    }, () => setNote(t('Could not read that file'), 'danger'));
  });

  const current = state_.template;

  Modal({
    title: t('Import a release policy from YAML'),
    width: 'min(760px, 100%)',
    body: h('div.stack.stack--sm',
      h('div.subtle', t('Paste a policy YAML or choose a .yml file. It is checked exactly like the editor, including the seven rule types; unknown keys are rejected instead of ignored.')),
      current
        ? h('div.field__hint', t('This replaces the current policy ({p0} v{p1}); a key the file leaves out keeps its current value.',
          { p0: current.name, p1: current.version }))
        : null,
      h('div.row.row--wrap',
        // A native file input prints "Choose File / No file chosen" in the browser's language,
        // which is English inside a Chinese page; the button and the name are ours.
        h('button.btn.btn--sm', { type: 'button', onclick: () => file.click() },
          t('Choose a .yml file')),
        file,
        picked,
        h('span.grow'),
        h('span.subtle', t('At most 512 KB'))),
      area,
      note),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Import'), kind: 'primary', busyLabel: t('Importing…'),
        onClick: ({ close }) => submit(close),
      },
    ],
  });

  async function submit(close) {
    const text = area.value.trim();
    if (!text) {
      setNote(t('Paste a policy YAML first'), 'danger');
      return;
    }
    try {
      const res = await api.importControlTemplate({
        yaml: text,
        expected_version: current ? current.version : null,
      });
      const row = res.template || res;
      toast(t('Imported {p0} (v{p1})', { p0: row.name, p1: row.version }),
        { kind: 'success' });
      close();
      await load();
    } catch (err) {
      const details = (err && err.details) || {};
      if (err && err.status === 409 && details.current_version) {
        // Not a bad file: someone else saved while this dialog was open. Re-importing blind
        // would silently drop their change.
        setNote(t('Someone else changed the policy in the meantime (now v{p0}). Close this, reload, and import again.',
          { p0: details.current_version }), 'danger');
        return;
      }
      setNote((err && err.message) || t('Import failed'), 'danger');
    }
  }
}

/* ---------------------------------------------------------------- edit modal */

function openEditor(tpl, presetKey = '') {
  const isNew = !tpl;
  const draft = {
    name: (tpl && tpl.name) || t('Platform release baseline'),
    description: (tpl && tpl.description) || '',
    enforcement: (tpl && tpl.enforcement) || 'off',
    enabled: tpl ? !!tpl.enabled : true,
    rules: JSON.parse(JSON.stringify((tpl && tpl.rules) || PRESETS[presetKey] || [])),
  };
  let advanced = false;

  const nameInput = h('input.input', {
    value: draft.name,
    oninput: (e) => { draft.name = e.target.value; },
  });
  const descInput = h('input.input', {
    value: draft.description,
    placeholder: t('One line on what this policy covers'),
    oninput: (e) => { draft.description = e.target.value; },
  });
  const enfSelect = h('select.select', {
    onchange: (e) => { draft.enforcement = e.target.value; },
  }, ...ENFORCEMENTS().map(([v, label]) => {
    const o = h('option', { value: v }, t(label));
    if (v === draft.enforcement) o.selected = true;
    return o;
  }));

  const rulesHost = h('div.stack--sm');
  const advancedHost = h('textarea.textarea.mono', {
    rows: '18',
    style: { display: 'none', width: '100%' },
  });
  const advancedErr = h('div.field__error');
  const err = h('div.field__error');

  const nextId = (type) => {
    const base = type.replace(/_/g, '-');
    let i = 1;
    const used = new Set(draft.rules.map((r) => r.id));
    while (used.has(`${base}-${i}`)) i += 1;
    return `${base}-${i}`;
  };

  const paintRules = () => {
    if (advanced) {
      advancedHost.value = JSON.stringify(draft.rules, null, 2);
      advancedHost.style.display = '';
      rulesHost.style.display = 'none';
      return;
    }
    advancedHost.style.display = 'none';
    rulesHost.style.display = '';
    rulesHost.replaceChildren(
      ...(draft.rules.length
        ? draft.rules.map((rule, idx) => ruleEditor(rule, idx))
        : [h('div.subtle', t('No rules yet. A policy without rules blocks nothing.'))]),
      h('button.btn.btn--sm', {
        type: 'button',
        onclick: () => {
          const type = 'require_stage';
          draft.rules.push({ id: nextId(type), type, severity: 'error' });
          paintRules();
        },
      }, t('+ Add rule')));
  };

  const ruleEditor = (rule, idx) => {
    const fields = RULE_FIELDS()[rule.type] || [];
    const typeSelect = h('select.select.select--sm', {
      style: { width: '230px' },
      onchange: (e) => {
        const next = e.target.value;
        // Changing type keeps id/severity/message and clears the rest, so no stale keys remain
        for (const k of Object.keys(rule)) {
          if (!['id', 'type', 'severity', 'message'].includes(k)) delete rule[k];
        }
        rule.type = next;
        paintRules();
      },
    }, ...Object.entries(RULE_LABELS()).map(([v, label]) => {
      const o = h('option', { value: v }, t(label));
      if (v === rule.type) o.selected = true;
      return o;
    }));

    const sevSelect = h('select.select.select--sm', {
      style: { width: '96px' },
      onchange: (e) => { rule.severity = e.target.value; },
    },
      h('option', { value: 'error', selected: (rule.severity || 'error') === 'error' },
        t('Block')),
      h('option', { value: 'warn', selected: rule.severity === 'warn' }, t('Warn')));

    const inputs = fields.map((f) => {
      if (f.type === 'select') {
        return h('label.field.field--inline',
          h('span.field__label', t(f.label)),
          h('select.select.select--sm', {
            onchange: (e) => {
              if (e.target.value) rule[f.key] = e.target.value;
              else delete rule[f.key];
            },
          }, ...f.options.map(([v, label]) => {
            const o = h('option', { value: v }, t(label));
            if ((rule[f.key] || '') === v) o.selected = true;
            return o;
          })));
      }
      const raw = f.list
        ? (rule[f.key] || []).join(', ')
        : (rule[f.key] === undefined || rule[f.key] === null ? '' : String(rule[f.key]));
      return h('label.field.field--inline',
        h('span.field__label', t(f.label)),
        h('input.input.input--sm', {
          value: raw,
          placeholder: f.placeholder || '',
          style: f.wide ? { minWidth: '320px' } : null,
          oninput: (e) => {
            const v = e.target.value;
            if (f.list) {
              const arr = v.split(',').map((s) => s.trim()).filter(Boolean);
              if (arr.length) rule[f.key] = arr;
              else delete rule[f.key];
            } else if (f.type === 'number') {
              if (v.trim() === '') delete rule[f.key];
              else rule[f.key] = Number(v);
            } else if (v.trim() === '') {
              delete rule[f.key];
            } else {
              rule[f.key] = v;
            }
          },
        }));
    });

    return h('div.rule-editor',
      h('div.row.row--wrap',
        typeSelect,
        sevSelect,
        h('div.grow'),
        h('button.btn.btn--sm.btn--icon', {
          type: 'button',
          title: t('Remove this rule'),
          onclick: () => { draft.rules.splice(idx, 1); paintRules(); },
        }, '×')),
      h('div.row.row--wrap.mt-2', ...inputs),
      h('div.row.mt-2',
        h('input.input.input--sm', {
          value: rule.message || '',
          placeholder: t('Custom message (optional; generated by default)'),
          style: { flex: '1 1 auto' },
          oninput: (e) => {
            if (e.target.value.trim()) rule.message = e.target.value;
            else delete rule.message;
          },
        })));
  };

  paintRules();

  const advBtn = h('button.btn.btn--sm.btn--ghost', {
    type: 'button',
    onclick: () => {
      if (!advanced) {
        // Entering advanced mode: serialize the current form state into the textarea first
        advanced = true;
        advBtn.textContent = t('Back to form');
      } else {
        // Back to the form: parse the JSON; on failure stay in advanced mode and show the error
        try {
          const parsed = JSON.parse(advancedHost.value || '[]');
          if (!Array.isArray(parsed)) throw new Error(t('Rules must be an array'));
          draft.rules = parsed;
          advanced = false;
          advancedErr.textContent = '';
          advBtn.textContent = t('Advanced (JSON)');
        } catch (e) {
          advancedErr.textContent = t('JSON parse failed: {p0}', { p0: e.message });
          return;
        }
      }
      paintRules();
    },
  }, t('Advanced (JSON)'));

  const body = h('div.stack',
    h('label.field', h('span.field__label', t('Name')), nameInput),
    h('label.field', h('span.field__label', t('Summary')), descInput),
    h('div.row.row--wrap',
      h('label.field.field--inline',
        h('span.field__label', t('Enforcement')), enfSelect),
      h('label.field.field--inline',
        h('span.field__label', t('Enable')),
        h('input.checkbox', {
          type: 'checkbox',
          checked: draft.enabled,
          onchange: (e) => { draft.enabled = e.target.checked; },
        }))),
    h('div.field',
      h('div.row.row--between',
        h('span.field__label', t('Rules'),
          FieldHint(t('Rules only require or forbid things; they never rewrite workflow files'))),
        advBtn),
      rulesHost,
      advancedHost,
      advancedErr),
    err);

  Modal({
    title: isNew ? t('Create release policy') : t('Edit release policy'),
    width: 'min(880px, 100%)',
    body,
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Save'), kind: 'primary',
        onClick: async ({ close }) => {
          err.textContent = '';
          if (!draft.name.trim()) { err.textContent = t('Please enter a name'); return; }
          try {
            const out = await api.saveControlTemplate({
              name: draft.name.trim(),
              description: draft.description.trim(),
              rules: draft.rules,
              enabled: draft.enabled,
              enforcement: draft.enforcement,
              expected_version: tpl ? tpl.version : null,
            });
            close();
            toast(t('Policy saved (v{p0})', { p0: out.template.version }),
              { title: t('Enforced'), kind: 'success' });
            await load();
          } catch (ex) {
            err.textContent = ex.message;
          }
        },
      },
    ],
  });
}

/* ---------------------------------------------------------------- actions */


async function toggleEnabled(tpl) {
  try {
    await api.patchControlTemplate({ enabled: !tpl.enabled });
    toast(tpl.enabled ? t('Policy disabled') : t('Policy enabled'), { kind: 'success' });
    await load();
  } catch (ex) {
    toast(ex.message, { title: t('Action failed'), kind: 'error' });
  }
}

async function changeEnforcement(value) {
  try {
    await api.patchControlTemplate({ enforcement: value });
    toast(t('Enforcement updated'), { kind: 'success' });
    await load();
  } catch (ex) {
    toast(ex.message, { title: t('Action failed'), kind: 'error' });
    await load();
  }
}

function removeTemplate(tpl) {
  Modal({
    title: t('Delete the release policy?'),
    body: h('div', { style: { lineHeight: '1.7' } },
      t('Nothing will be checked afterwards, and blocked releases become possible immediately.'),
      h('div.mt-2.subtle', t('Current: {p0} v{p1}', { p0: tpl.name, p1: tpl.version }))),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Delete'), kind: 'danger',
        onClick: async ({ close }) => {
          try {
            await api.deleteControlTemplate();
            close();
            toast(t('Policy deleted'), { kind: 'success' });
            await load();
          } catch (ex) {
            toast(ex.message, { title: t('Delete failed'), kind: 'error' });
          }
        },
      },
    ],
  });
}

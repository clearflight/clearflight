/* Run ledger templates: the fields this application records about a pipeline run.
 *
 * One template per workflow — the question "which ledger does this run have" is answered by the
 * data, not by a preference, so the page does not offer a second one for the same pipeline.
 *
 * The editor is the same shape as the component template page (list pane + schema editor +
 * preview), because it is the same kind of object. The preview runs the **server's** resolver
 * against the workflow's latest run, so what is shown here is the tab, not an approximation of
 * it: artifact globbing, duplicate paths after a rerun and "which write of a context key wins"
 * are already implemented once, in Python.
 */

import { clear, h } from '../dom.js';
import { t } from '../i18n/index.js';
import { api } from '../api.js';
import { isAdmin } from '../auth.js';
import { state } from '../store.js';
import { LedgerView } from '../ledger-view.js';
import { FieldHint, Modal, confirmDialog, EmptyState, PageIntro, toast } from '../components.js';

/* Labels are getters, not strings: `t()` must run when the page is drawn, otherwise switching
   the language would leave this table in the language it was first imported in. */
const SOURCES = [
  ['run', () => t('Run attributes')],
  ['var', () => t('Startup variables')],
  ['context', () => t('Step output')],
  ['input', () => t('Form input')],
  ['report', () => t('Step report field')],
  ['artifact', () => t('Artifact')],
  ['literal', () => t('Fixed text')],
];

const FORMATS = [
  ['text', () => t('Text')],
  ['number', () => t('Number')],
  ['status', () => t('Status')],
  ['time', () => t('Time')],
  ['duration', () => t('Duration')],
  ['bytes', () => t('Size in bytes')],
  ['link', () => t('Link')],
  ['code', () => t('Code')],
  ['json', () => t('JSON')],
];

const ARTIFACT_PICKS = [
  ['path', () => t('Path')],
  ['size', () => t('Size')],
  ['sha256', () => t('SHA256')],
  ['count', () => t('Count')],
  ['exists', () => t('Exists')],
  ['all', () => t('All files')],
];

const REPORT_PICKS = [['value', () => t('Value')], ['status', () => t('Status')]];

const NEEDS_STAGE = new Set(['context', 'input', 'report', 'artifact']);
const NEEDS_STEP = new Set(['context', 'input']);

let root = null;
let items = [];
let current = null;
let error = '';
let mode = 'edit';           // 'edit' | 'preview'
let preview = null;
let previewError = '';
let suggest = null;
let creating = false;
let draft = null;            // the new-template form
let dirty = false;

export function mountLedgerTemplates(el) {
  root = el;
  if (!isAdmin()) {
    clear(root);
    root.appendChild(h('div.page-head',
      h('div', h('div.page-head__title', h('h2', t('Release evidence'))))));
    root.appendChild(EmptyState({
      icon: 'lock',
      title: t('Administrators only'),
      desc: t('Only an administrator of this application can define how its runs are read.'),
    }));
    return;
  }
  load();
}

export function unmountLedgerTemplates() {
  root = null;
  current = null;
  items = [];
  preview = null;
  creating = false;
  dirty = false;
}

/* ---------------------------------------------------------------- data */

async function load(selectId) {
  try {
    items = await api.ledgerTemplates();
  } catch (err) {
    error = err.message || t('Could not load release evidence templates');
    paint();
    return;
  }
  const wanted = selectId
    || (current && current.id)
    || ((state.route && state.route.query && state.route.query.workflow)
      ? (items.find((x) => x.workflow === state.route.query.workflow) || {}).id : '');
  current = clone(items.find((x) => x.id === wanted) || items[0] || null);
  error = '';
  dirty = false;
  preview = null;
  previewError = '';
  suggest = current ? await loadSuggest(current.workflow) : null;
  paint();
}

async function loadSuggest(workflow) {
  if (!workflow) return null;
  try {
    return await api.ledgerSuggest(workflow);
  } catch (err) {
    return null;
  }
}

function clone(value) {
  return value ? JSON.parse(JSON.stringify(value)) : null;
}

const fieldList = () => (current && current.fields) || [];
const sectionList = () => (current && current.sections) || [];

/* ---------------------------------------------------------------- layout */

function paint() {
  if (!root) return;
  clear(root);
  root.appendChild(pageHead());
  root.appendChild(h('div.tpl-layout',
    listPane(),
    creating ? createPane() : (current ? editorPane() : emptyPane())));
}

function pageHead() {
  return h('div.page-head',
    h('div',
      h('div.page-head__title', h('h2', t('Release evidence'))),
      PageIntro({
        desc: t('One release evidence sheet per pipeline: the fields this team reads a run by'),
        details: t('Each field reads one value: from the run, a startup variable, a step\'s output, an artifact, or a step report.') +
          t('Nothing is stored — the tab is rebuilt from the run every time you open it. A pipeline without a template has no Release evidence tab.'),
      })),
    h('div.page-head__actions',
      h('button.btn.btn--sm', {
        onclick: openImport,
        title: t('Create a template by importing a YAML file'),
      }, t('Import YAML')),
      h('button.btn.btn--sm.btn--primary', {
        onclick: () => {
          creating = true;
          draft = { name: '', workflow: '', display: '' };
          paint();
        },
        title: t('Create a release evidence template'),
      }, t('+ New template'))));
}

function listPane() {
  return h('aside.tpl-list-pane',
    items.length
      ? h('div.tpl-list', ...items.map((tpl) => h('button.tpl-list__item', {
        type: 'button',
        class: current && current.id === tpl.id && !creating ? 'tpl-list__item is-active' : 'tpl-list__item',
        onclick: async () => {
          if (!(await confirmDiscard())) return;
          creating = false;
          current = clone(tpl);
          dirty = false;
          mode = 'edit';
          preview = null;
          suggest = await loadSuggest(tpl.workflow);
          paint();
        },
      },
        h('span.tpl-list__name', tpl.display || tpl.name),
        h('span.tpl-list__meta',
          h('code', tpl.workflow),
          h('span.subtle', t('{p0} fields', { p0: tpl.field_count || 0 }))))))
      : h('div.subtle.tpl-list__empty', t('No release evidence templates yet')),
    h('span.field__hint', t('Release evidence belongs to one pipeline. Runs of any other pipeline keep the plain run page.')));
}

function emptyPane() {
  return EmptyState({
    icon: 'layers',
    title: t('No release evidence template yet'),
    desc: t('Pick a pipeline and decide which values its runs should show: version, package, approver, checks.'),
    action: h('button.btn.btn--primary.btn--sm', {
      onclick: () => { creating = true; draft = { name: '', workflow: '', display: '' }; paint(); },
    }, t('+ New template')),
  });
}

/* ---------------------------------------------------------------- create */

function createPane() {
  const taken = new Set(items.map((x) => x.workflow));
  const workflows = (state.workflows || []).filter((w) => !taken.has(w.name));
  const nameInput = h('input.input', {
    value: draft.name, maxlength: 64, placeholder: 'payment-api',
    oninput: (e) => { draft.name = e.target.value; },
  });
  const wfSelect = h('select.select', {
    onchange: (e) => {
      draft.workflow = e.target.value;
      // A name derived from the pipeline saves a decision; it stays editable above.
      if (!draft.name.trim()) {
        draft.name = (e.target.value || '').toLowerCase().replace(/[^a-z0-9._-]+/g, '-').slice(0, 64);
        nameInput.value = draft.name;
      }
    },
  },
    h('option', { value: '' }, t('Choose a pipeline')),
    ...workflows.map((w) => h('option', { value: w.name, selected: w.name === draft.workflow }, w.name)));

  return h('section.tpl-editor',
    h('h3.tpl-editor__title', t('New release evidence template')),
    h('div.stack',
      h('label.field',
        h('span.field__label', t('Pipeline'),
          workflows.length
            ? FieldHint(t('Each pipeline can have one release evidence template. Pipelines that already have one are not listed.'))
            : null),
        wfSelect,
        workflows.length
          ? null
          : h('span.field__hint', t('Every pipeline already has release evidence, or none is available.'))),
      h('label.field',
        h('span.field__label', t('Name'),
          FieldHint(t('Stable id, lowercase: letters, digits, dot, dash or underscore'))),
        nameInput),
      h('label.field',
        h('span.field__label', t('Display name')),
        h('input.input', {
          value: draft.display, maxlength: 120, placeholder: t('Payment API release'),
          oninput: (e) => { draft.display = e.target.value; },
        })),
      error ? h('div.field__error', error) : null,
      h('div.row.row--end',
        h('button.btn.btn--sm', { onclick: () => { creating = false; error = ''; paint(); } },
          t('Cancel')),
        h('button.btn.btn--sm.btn--primary', { onclick: create }, t('Create')))));
}

async function create() {
  error = '';
  if (!draft.workflow) {
    error = t('Choose a pipeline first');
    paint();
    return;
  }
  try {
    const row = await api.createLedgerTemplate({
      name: draft.name,
      workflow: draft.workflow,
      display: draft.display,
      sections: [{ key: 'details', label: 'Details', description: '', columns: 2 }],
      fields: [],
    });
    creating = false;
    dirty = false;
    toast(t('Release evidence template created'));
    await load(row.id);
  } catch (err) {
    error = apiMessage(err);
    paint();
  }
}

/* ---------------------------------------------------------------- editor */

function editorPane() {
  const fields = fieldList();
  return h('section.tpl-editor',
    h('div.row.row--between.row--wrap',
      h('div',
        h('h3.tpl-editor__title', current.display || current.name),
        h('div.row', h('code', current.name), h('code', current.workflow),
          h('span.chip', t('{p0} fields', { p0: fields.length })),
          dirty ? h('span.chip.chip--accent', t('Unsaved changes')) : null)),
      h('div.row',
        h('div.seg', { role: 'group', 'aria-label': t('View') },
          segButton(t('Edit'), mode === 'edit', () => { mode = 'edit'; paint(); }),
          segButton(t('Preview'), mode === 'preview', () => {
            mode = 'preview';
            paint();
            loadPreview();
          })),
        h('button.btn.btn--sm', {
          onclick: exportYaml,
          title: t('Download this template as YAML'),
        }, t('Export YAML')),
        h('button.btn.btn--sm.btn--primary', { onclick: save }, t('Save')),
        h('button.btn.btn--sm.btn--danger', { onclick: remove }, t('Delete')))),
    error ? h('div.field__error', error) : null,
    mode === 'preview' ? previewPane() : editPane());
}

function segButton(label, active, onclick) {
  return h('button.seg__item', {
    type: 'button',
    class: active ? 'seg__item is-active' : 'seg__item',
    'aria-pressed': active ? 'true' : 'false',
    onclick,
  }, label);
}

function editPane() {
  return h('div.stack',
    suggester(),
    h('div.tpl-field__grid',
      h('label.field',
        h('span.field__label', t('Display name')),
        h('input.input.input--sm', {
          value: current.display || '', maxlength: 120, placeholder: current.name,
          oninput: (e) => { current.display = e.target.value; markDirty(); },
        })),
      h('label.field',
        h('span.field__label', t('Pipeline')),
        h('select.select.select--sm', {
          onchange: (e) => { current.workflow = e.target.value; suggest = null; markDirty(); loadSuggestFor(e.target.value); },
        },
          h('option', { value: current.workflow, selected: true }, current.workflow),
          ...(state.workflows || []).filter((w) => w.name !== current.workflow
            && !items.some((x) => x.workflow === w.name && x.id !== current.id))
            .map((w) => h('option', { value: w.name }, w.name))))),
    h('label.field',
      h('span.field__label', t('Description')),
      h('input.input.input--sm', {
        value: current.description || '', maxlength: 500,
        placeholder: t('What this release evidence is for'),
        oninput: (e) => { current.description = e.target.value; markDirty(); },
      })),

    h('div.row.row--between',
      h('div.row',
        h('h4.tpl-editor__section', t('Sections')),
        FieldHint(t('Cards appear on the run page in this order.'))),
      h('button.btn.btn--sm', { type: 'button', onclick: addSection }, t('+ Add section'))),

    sectionList().length
      ? h('div.stack', ...sectionList().map((s, i) => sectionBlock(s, i)))
      : h('div.subtle', t('No sections yet. Add one, or the fields below render in a single card.')),
    looseFields());
}

function suggester() {
  const values = [];
  if (suggest) {
    values.push(...(suggest.run_fields || []), ...(suggest.vars || []),
      ...(suggest.context || []).map((c) => c.key),
      ...(suggest.artifacts || []).map((a) => a.path));
  }
  return h('datalist', { id: 'ledger-suggest' },
    ...Array.from(new Set(values)).filter(Boolean).map((v) => h('option', { value: v })));
}

function sectionBlock(section, index) {
  const fields = fieldList().filter((f) => (f.section || '') === section.key);
  return h('div.ledger-section',
    h('div.ledger-section__head',
      h('input.input.input--sm', {
        value: section.label || '', maxlength: 60, placeholder: t('Section label'),
        oninput: (e) => { section.label = e.target.value; markDirty(); },
      }),
      h('select.select.select--sm', {
        onchange: (e) => { section.columns = Number(e.target.value); markDirty(); },
      },
        h('option', { value: '2', selected: section.columns !== 1 }, t('Two columns')),
        h('option', { value: '1', selected: section.columns === 1 }, t('One column'))),
      h('span.grow'),
      h('button.btn.btn--sm', { type: 'button', onclick: () => addField(section.key) },
        t('+ Add field')),
      h('button.btn.btn--sm.btn--danger', {
        type: 'button',
        onclick: () => {
          // Removing a section leaves its fields in place, ungrouped: the values are still
          // wanted, and dropping them would be the kind of surprise "delete a heading" implies.
          current.sections.splice(index, 1);
          for (const f of fieldList()) if (f.section === section.key) f.section = '';
          markDirty();
          paint();
        },
      }, t('Remove section'))),
    h('div.ledger-section__body',
      fields.length
        ? h('div.stack.stack--sm', ...fields.map((f) => fieldCard(f)))
        : h('div.subtle', t('No fields in this section yet'))));
}

function looseFields() {
  const fields = fieldList().filter((f) => !f.section
    || !sectionList().some((s) => s.key === f.section));
  if (!fields.length) return null;
  return h('div.ledger-section',
    h('div.ledger-section__head', h('span.tpl-field__title', t('Ungrouped')),
      h('span.grow'),
      h('button.btn.btn--sm', { type: 'button', onclick: () => addField('') }, t('+ Add field'))),
    h('div.ledger-section__body',
      h('div.stack.stack--sm', ...fields.map((f) => fieldCard(f)))));
}

function fieldCard(field) {
  const open = field.__open ? 'open' : null;
  const index = fieldList().indexOf(field);
  const sourceEntry = SOURCES.find(([v]) => v === field.source);
  const formatEntry = FORMATS.find(([v]) => v === field.format);
  const sourceLabel = sourceEntry ? sourceEntry[1]() : field.source;
  const formatLabel = formatEntry ? formatEntry[1]() : field.format;

  return h('details.tpl-field', { open },
    h('summary.tpl-field__head',
      h('span.tpl-field__caret', '▸'),
      h('span.tpl-field__title', field.label || t('Untitled field')),
      h('code.tpl-field__key', field.key || '—'),
      h('span.chip', sourceLabel),
      h('span.chip', formatLabel),
      field.emphasis ? h('span.chip.chip--accent', t('Emphasised')) : null,
      h('span.grow'),
      h('span.subtle', `${index + 1} / ${fieldList().length}`)),
    h('div.tpl-field__body',
      h('div.tpl-field__grid',
        h('label.field',
          h('span.field__label', t('Field label')),
          h('input.input.input--sm', {
            value: field.label || '', maxlength: 60,
            oninput: (e) => {
              field.label = e.target.value;
              const title = e.target.closest('details').querySelector('.tpl-field__title');
              if (title) title.textContent = field.label || t('Untitled field');
              markDirty();
            },
          })),
        h('label.field',
          h('span.field__label', t('Key')),
          h('input.input.input--sm.mono', {
            value: field.key || '', maxlength: 41,
            disabled: field.key && !field.__new ? 'disabled' : undefined,
            title: field.__new ? '' : t('A key cannot be renamed: remove the field and add a new one'),
            oninput: (e) => {
              field.key = e.target.value;
              const code = e.target.closest('details').querySelector('.tpl-field__key');
              if (code) code.textContent = field.key || '—';
              markDirty();
            },
          })),
        h('label.field',
          h('span.field__label', t('Source')),
          h('select.select.select--sm', {
            onchange: (e) => {
              field.source = e.target.value;
              if (!NEEDS_STAGE.has(field.source)) { field.stage = ''; field.step = ''; }
              if (!NEEDS_STEP.has(field.source)) field.step = '';
              if (field.source !== 'artifact' && field.source !== 'report') field.pick = '';
              markDirty();
              paint();
            },
          }, ...SOURCES.map(([value, label]) => h('option', {
            value, selected: value === field.source,
          }, label())))),
        h('label.field',
          h('span.field__label', t('Ref'),
            FieldHint(refHint(field.source))),
          h('input.input.input--sm.mono', {
            value: field.ref || '', maxlength: 300, list: 'ledger-suggest',
            placeholder: refPlaceholder(field.source),
            oninput: (e) => { field.ref = e.target.value; markDirty(); },
          })),
        NEEDS_STAGE.has(field.source)
          ? h('label.field',
            h('span.field__label', t('Stage')),
            h('select.select.select--sm', {
              onchange: (e) => { field.stage = e.target.value; markDirty(); if (field.step) paint(); },
            },
              h('option', { value: '' }, t('Any stage')),
              ...((suggest && suggest.stages) || []).map((st) => h('option', {
                value: st.name, selected: st.name === field.stage,
              }, st.name))))
          : null,
        NEEDS_STEP.has(field.source) && field.stage
          ? h('label.field',
            h('span.field__label', t('Step')),
            h('input.input.input--sm.mono', {
              value: field.step || '', maxlength: 64, list: 'ledger-suggest',
              placeholder: t('Any step'),
              oninput: (e) => { field.step = e.target.value; markDirty(); },
            }))
          : null,
        field.source === 'artifact'
          ? h('label.field',
            h('span.field__label', t('Take')),
            h('select.select.select--sm', {
              onchange: (e) => { field.pick = e.target.value; markDirty(); },
            }, ...ARTIFACT_PICKS.map(([value, label]) => h('option', {
              value, selected: value === (field.pick || 'path'),
            }, label()))))
          : null,
        field.source === 'report'
          ? h('label.field',
            h('span.field__label', t('Take')),
            h('select.select.select--sm', {
              onchange: (e) => { field.pick = e.target.value; markDirty(); },
            }, ...REPORT_PICKS.map(([value, label]) => h('option', {
              value, selected: value === (field.pick || 'value'),
            }, label()))))
          : null,
        h('label.field',
          h('span.field__label', t('Format')),
          h('select.select.select--sm', {
            onchange: (e) => { field.format = e.target.value; markDirty(); paint(); },
          }, ...FORMATS.map(([value, label]) => h('option', {
            value, selected: value === (field.format || 'text'),
          }, label())))),
        h('label.field',
          h('span.field__label', t('When empty')),
          h('input.input.input--sm', {
            value: field.fallback === 'dash' || field.fallback === 'hide' ? '' : (field.fallback || ''),
            maxlength: 40, placeholder: t('Show a dash'),
            oninput: (e) => { field.fallback = e.target.value || 'dash'; markDirty(); },
          }),
          h('label.field.field--inline',
            h('input', {
              type: 'checkbox',
              checked: field.fallback === 'hide',
              onchange: (e) => { field.fallback = e.target.checked ? 'hide' : 'dash'; markDirty(); paint(); },
            }),
            h('span.field__label', t('Hide the field instead')))),
        h('label.field',
          h('span.field__label', t('Width')),
          h('select.select.select--sm', {
            onchange: (e) => { field.width = e.target.value; markDirty(); },
          },
            h('option', { value: 'full', selected: field.width !== 'half' }, t('Full row')),
            h('option', { value: 'half', selected: field.width === 'half' }, t('Half row')))),
        h('label.field',
          h('span.field__label', t('Section')),
          h('select.select.select--sm', {
            onchange: (e) => { field.section = e.target.value; markDirty(); paint(); },
          },
            h('option', { value: '', selected: !field.section }, t('Ungrouped')),
            ...sectionList().map((s) => h('option', {
              value: s.key, selected: s.key === field.section,
            }, s.label)))),
        h('label.field',
          h('span.field__label', t('Help text')),
          h('input.input.input--sm', {
            value: field.help || '', maxlength: 200,
            placeholder: t('Shown when hovering the label'),
            oninput: (e) => { field.help = e.target.value; markDirty(); },
          })),
        h('label.field.field--inline',
          h('input', {
            type: 'checkbox', checked: !!field.emphasis,
            onchange: (e) => { field.emphasis = e.target.checked; markDirty(); paint(); },
          }),
          h('span.field__label', t('Draw this value larger')))),

      h('div.row.row--end',
        h('button.btn.btn--sm', {
          type: 'button', onclick: () => move(field, -1),
        }, t('Move up')),
        h('button.btn.btn--sm', {
          type: 'button', onclick: () => move(field, 1),
        }, t('Move down')),
        h('button.btn.btn--sm.btn--danger', {
          type: 'button',
          onclick: () => {
            current.fields = fieldList().filter((f) => f !== field);
            markDirty();
            paint();
          },
        }, t('Remove field')))));
}

function refPlaceholder(source) {
  if (source === 'run') return 'actor';
  if (source === 'var' || source === 'context' || source === 'input') return 'version';
  if (source === 'report') return 'replicas';
  if (source === 'artifact') return 'dist/**/*.tar.gz';
  return t('Any text');
}

function refHint(source) {
  if (source === 'run') return t('A run attribute, or params.<key> for a value passed at start');
  if (source === 'var') return t('A workflow var, a run param or a built-in (run_id, user, now…)');
  if (source === 'context') return t('A key a step registered; pick a stage and step to be exact');
  if (source === 'input') return t('A field someone filled in on an approval form');
  if (source === 'report') return t('A field of clearflight.report.json, by its key');
  if (source === 'artifact') return t('A path or glob relative to the workspace, matched against collected artifacts');
  return t('Shown as written; no templating');
}

/* ---------------------------------------------------------------- edits */

function markDirty() {
  dirty = true;
}

async function loadSuggestFor(workflow) {
  suggest = await loadSuggest(workflow);
  paint();
}

function ensureUniqueSectionKey() {
  const used = new Set(sectionList().map((s) => s.key));
  let n = sectionList().length + 1;
  let key = `section_${n}`;
  while (used.has(key)) { n += 1; key = `section_${n}`; }
  return key;
}

function addSection() {
  if (!current.sections) current.sections = [];
  current.sections.push({
    key: ensureUniqueSectionKey(), label: 'New section', description: '', columns: 2,
  });
  markDirty();
  paint();
}

function addField(sectionKey) {
  if (!current.fields) current.fields = [];
  current.fields.push({
    key: '', label: '', source: 'context', ref: '', stage: '', step: '', pick: '',
    format: 'text', fallback: 'dash', section: sectionKey || '', width: 'half',
    emphasis: false, help: '', __new: true, __open: true,
  });
  markDirty();
  paint();
}

function move(field, direction) {
  const fields = current.fields || [];
  const siblings = fields.filter((f) => (f.section || '') === (field.section || ''));
  const at = siblings.indexOf(field);
  const swapWith = siblings[at + direction];
  if (!swapWith) return;
  const i = fields.indexOf(field);
  const j = fields.indexOf(swapWith);
  fields[i] = swapWith;
  fields[j] = field;
  markDirty();
  paint();
}

function apiMessage(err) {
  const first = err && err.details && err.details.errors && err.details.errors[0];
  if (first) {
    const where = (first.loc || []).filter((p) => typeof p === 'string').join(' › ');
    return where ? `${where}: ${first.msg}` : first.msg;
  }
  return (err && err.message) || t('Could not save the release evidence template');
}

/* ---------------------------------------------------------------- save / delete */

function payload() {
  return {
    display: current.display || '',
    description: current.description || '',
    workflow: current.workflow,
    sections: sectionList().map((s) => ({
      key: s.key, label: s.label, description: s.description || '', columns: s.columns || 2,
    })),
    fields: fieldList().map(({ __new, __open, ...rest }) => rest),
    expected_mtime_ns: current.mtime_ns,
  };
}

async function save() {
  error = '';
  try {
    const row = await api.updateLedgerTemplate(current.id, payload());
    dirty = false;
    toast(t('Release evidence template saved'));
    await load(row.id);
  } catch (err) {
    error = apiMessage(err);
    paint();
  }
}

async function remove() {
  const yes = await confirmDialog({
    title: t('Delete this release evidence template?'),
    message: t('The Release evidence tab disappears from this pipeline\'s runs. No run data is deleted — it never stored any.'),
    confirmLabel: t('Delete'),
    kind: 'danger',
    onConfirm: () => api.deleteLedgerTemplate(current.id),
  });
  if (!yes) return;
  toast(t('Release evidence template deleted'));
  current = null;
  await load();
}

async function confirmDiscard() {
  if (!dirty) return true;
  return Boolean(await confirmDialog({
    title: t('Discard unsaved changes?'),
    message: t('The fields you just edited have not been saved yet.'),
    confirmLabel: t('Discard'),
    kind: 'danger',
    onConfirm: () => true,
  }));
}

/* ---------------------------------------------------------------- YAML */

/** The template as a file. Export only; importing the text back is the other half. */
async function exportYaml() {
  try {
    const res = await api.exportLedgerTemplate(current.id);
    const text = (res && res.raw) || '';
    const url = URL.createObjectURL(new Blob([text], { type: 'text/yaml' }));
    const a = h('a', { href: url, download: `${current.name}.yml`, style: { display: 'none' } });
    document.body.appendChild(a);
    a.click();
    a.remove();
    // Revoking in the same tick cancels the download in some browsers; one second is plenty
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(t('Exported {p0}', { p0: `${current.name}.yml` }), { kind: 'success' });
  } catch (err) {
    toast(err.message || t('Export failed'), { kind: 'error' });
  }
}

/* A shape to copy, not prose: YAML keys are English identifiers, so this is not translated. */
const YAML_SAMPLE = [
  'name: payment-api',
  'display: Payment API release',
  'workflow: payment-api',
  'sections:',
  '  - key: details',
  '    label: Details',
  'fields:',
  '  - key: version',
  '    label: Version',
  '    source: context',
  '    ref: version',
].join('\n');

async function openImport() {
  if (!(await confirmDiscard())) return;

  const area = h('textarea.textarea', {
    rows: 14, spellcheck: 'false', placeholder: YAML_SAMPLE,
    'aria-label': t('Template YAML'),
  });
  const note = h('div');
  const file = h('input', {
    type: 'file', accept: '.yml,.yaml,text/yaml', style: { display: 'none' },
  });
  const picked = h('span.subtle', t('No file chosen'));

  const setNote = (text, kind) => {
    clear(note);
    if (!text) return;
    note.appendChild(kind === 'ok' ? h('div.subtle', text) : h('div.field__error', text));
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

  const modal = Modal({
    title: t('Import a template from YAML'),
    // `min(...)`: an inline width replaces the stylesheet's `min(640px, 100%)`, so a bare
    // `760px` would hang off a phone screen.
    width: 'min(760px, 100%)',
    body: h('div.stack.stack--sm',
      h('div.subtle', t('Paste a template YAML or choose a .yml file. It is checked exactly like the editor: a pipeline has one template, so importing over one asks first.')),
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
        onClick: ({ close }) => submit('', close),
      },
    ],
  });

  async function submit(templateId, close) {
    const text = area.value.trim();
    if (!text) {
      setNote(t('Paste a template YAML first'), 'danger');
      return;
    }
    try {
      const res = await api.importLedgerTemplate({
        yaml: text, template_id: templateId || '',
      });
      const row = res.template || res;
      toast(res.created
        ? t('Imported {p0}', { p0: row.name })
        : t('Replaced the fields of {p0}', { p0: row.name }), { kind: 'success' });
      creating = false;
      error = '';
      close();
      await load(row.id);
    } catch (err) {
      const details = err && err.details;
      if (err && err.status === 409 && details && details.template_id) {
        offerReplace(details);
        return;
      }
      setNote(apiMessage(err), 'danger');
    }
  }

  /** The 409 already names the template that owns the pipeline, so "replace" needs no lookup. */
  function offerReplace(details) {
    clear(note);
    note.appendChild(h('div.alert.alert--warn', { role: 'alert' },
      h('div',
        h('div', t('Pipeline {p0} already has a template: {p1}.', {
          p0: details.workflow,
          p1: details.template_display || details.template_name,
        })),
        h('div.subtle', t('Replacing overwrites its sections and fields with this file.'))),
      h('div.alert__actions',
        h('button.btn.btn--sm.btn--danger', {
          type: 'button',
          onclick: (e) => {
            e.currentTarget.disabled = true;
            submit(details.template_id, modal.close);
          },
        }, t('Replace it')))));
  }
}

/* ---------------------------------------------------------------- preview */

async function loadPreview() {
  previewError = '';
  preview = null;
  try {
    preview = await api.previewLedger({
      workflow: current.workflow,
      sections: payload().sections,
      fields: payload().fields,
    });
  } catch (err) {
    previewError = apiMessage(err);
  }
  paint();
}

function previewPane() {
  if (previewError) return h('div.field__error', previewError);
  if (!preview) return h('div.subtle', t('Rendering the draft…'));
  const stack = h('div.stack');
  const hasAny = (preview.sections || []).some((s) => (s.fields || []).length);
  if (!hasAny) {
    stack.appendChild(h('div.card', h('div.card__body',
      h('div.subtle', t('This draft has no fields yet; add one to see the release evidence here.')))));
  }
  stack.appendChild(LedgerView(preview));
  return stack;
}

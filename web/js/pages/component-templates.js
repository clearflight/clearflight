/* Component templates: define the fields this application's components carry.
 *
 * The page is an editor, not a list: a template is a schema, and the useful question is
 * "what does the component form look like after this change" -- hence the preview tab, which
 * renders the real form with the same renderer the component dialog uses.
 *
 * Schema edits are applied in place. Removing or retyping a field that components have filled
 * in is refused by the API (409 + the affected components); this page turns that into a second
 * confirmation and retries with `force`, rather than hiding the consequence.
 */

import { clear, h } from '../dom.js';
import { t } from '../i18n/index.js';
import { api } from '../api.js';
import { isAdmin } from '../auth.js';
import { FieldHint, confirmDialog, EmptyState, Modal, PageIntro, toast } from '../components.js';
import { SchemaForm } from '../schema-form.js';

const TYPES = [
  ['text', 'Text'],
  ['textarea', 'Long text'],
  ['number', 'Number'],
  ['select', 'Select'],
  ['radio', 'Radio'],
  ['multiselect', 'Multi-select'],
  ['checkbox', 'Checkbox'],
  ['date', 'Date'],
  ['url', 'URL'],
  ['tags', 'Tags'],
  ['json', 'JSON'],
];

const OPTION_TYPES = new Set(['select', 'radio', 'multiselect']);

let root = null;
let items = [];
let current = null;
let keyword = '';
let preview = false;
let error = '';

export function mountComponentTemplates(el) {
  root = el;
  if (!isAdmin()) {
    clear(root);
    root.appendChild(h('div.page-head',
      h('div', h('div.page-head__title', h('h2', t('Component templates'))))));
    root.appendChild(EmptyState({
      icon: 'lock',
      title: t('Administrators only'),
      desc: t('Only an administrator of this application can define its component templates.'),
    }));
    return;
  }
  load();
}

export function unmountComponentTemplates() {
  root = null;
}

async function load(selectId) {
  try {
    items = await api.componentTemplates();
  } catch (e) {
    error = e.message || t('Could not load component templates');
    paint();
    return;
  }
  if (selectId) current = items.find((tpl) => tpl.id === selectId) || null;
  else if (current) current = items.find((tpl) => tpl.id === current.id) || items[0] || null;
  else current = items[0] || null;
  paint();
}

/* ---------------------------------------------------------------- layout */

function paint() {
  if (!root) return;
  clear(root);
  root.appendChild(h('div.page-head',
    h('div',
      h('div.page-head__title', h('h2', t('Component templates'))),
      PageIntro({
        desc: t('Give the components of this application their own fields: runtime, replicas, owner of the on-call rota'),
        details: t('A template is an ordered list of typed fields. A component picks one template and fills it in; the card then shows the fields you mark "on card".') +
          t('A template only describes metadata: it never changes which pipelines a release runs, and a required field left empty is a hint on the card, not a blocked release.'),
      })),
    h('div.page-head__actions',
      h('button.btn.btn--sm', {
        onclick: openImport,
        title: t('Create a template by importing a YAML file'),
      }, t('Import YAML')),
      h('button.btn.btn--sm.btn--primary', {
        onclick: () => openCreate(),
        title: t('Create a component template'),
      }, t('+ New template')))));

  const layout = h('div.tpl-layout', listPane(), current ? editorPane() : emptyPane());
  root.appendChild(layout);
}

function listPane() {
  const q = keyword.trim().toLowerCase();
  const shown = q
    ? items.filter((tpl) => [tpl.name, tpl.display, tpl.description]
      .some((v) => String(v || '').toLowerCase().includes(q)))
    : items;

  return h('aside.tpl-list-pane',
    h('input.input.input--sm', {
      placeholder: t('Search templates'),
      value: keyword,
      oninput: (e) => { keyword = e.target.value; paint(); },
    }),
    shown.length
      ? h('div.tpl-list', ...shown.map((tpl) => h('button.tpl-list__item', {
        type: 'button',
        class: current && current.id === tpl.id ? 'tpl-list__item is-active' : 'tpl-list__item',
        onclick: () => { current = tpl; preview = false; error = ''; paint(); },
      },
        h('span.tpl-list__name', tpl.display || tpl.name),
        h('span.tpl-list__meta',
          h('code', tpl.name),
          h('span.subtle', t('{p0} fields', { p0: (tpl.fields || []).length })),
          tpl.usage ? h('span.chip', t('{p0} components', { p0: tpl.usage })) : null))))
      : h('div.subtle.tpl-list__empty', q ? t('No template matches') : t('No templates yet')),
    h('span.field__hint', t('A component without a template keeps working exactly as before.')));
}

function emptyPane() {
  return EmptyState({
    icon: 'layers',
    title: t('No component template yet'),
    desc: t('Create one to give components fields such as runtime, replicas or the on-call team.'),
    action: h('button.btn.btn--primary.btn--sm', { onclick: () => openCreate() },
      t('+ New template')),
  });
}

/* ---------------------------------------------------------------- editor */

function editorPane() {
  const fields = current.fields || [];
  return h('section.tpl-editor',
    h('div.row.row--between.row--wrap',
      h('div',
        h('h3.tpl-editor__title', current.display || current.name),
        h('div.row', h('code', current.name),
          h('span.chip', t('{p0} components', { p0: current.usage || 0 })))),
      h('div.row',
        h('div.seg', { role: 'group', 'aria-label': t('View') },
          segButton(t('Edit'), !preview, () => { preview = false; paint(); }),
          segButton(t('Preview'), preview, () => { preview = true; paint(); })),
        h('button.btn.btn--sm', {
          onclick: exportYaml,
          title: t('Download this template as YAML'),
        }, t('Export YAML')),
        h('button.btn.btn--sm.btn--primary', { onclick: save }, t('Save')),
        h('button.btn.btn--sm.btn--danger', { onclick: remove }, t('Delete')))),
    error ? h('div.field__error', error) : null,
    preview ? previewPane() : editPane(fields));
}

function segButton(label, active, onclick) {
  return h('button.seg__item', {
    type: 'button',
    class: active ? 'seg__item is-active' : 'seg__item',
    'aria-pressed': active ? 'true' : 'false',
    onclick,
  }, label);
}

function editPane(fields) {
  return h('div.stack',
    h('label.field',
      h('span.field__label', t('Display name')),
      h('input.input', {
        value: current.display || '', maxlength: 120,
        placeholder: current.name,
        oninput: (e) => { current.display = e.target.value; },
      })),
    h('label.field',
      h('span.field__label', t('Description')),
      h('input.input', {
        value: current.description || '', maxlength: 500,
        placeholder: t('What this kind of component is for'),
        oninput: (e) => { current.description = e.target.value; },
      })),
    h('div.row.row--between',
      h('div.row',
        h('h4.tpl-editor__section', t('Fields')),
        FieldHint(t('The order here is the order in the component form.'))),
      h('button.btn.btn--sm', { type: 'button', onclick: addField }, t('+ Add field'))),
    fields.length
      ? h('div.stack.stack--sm', ...fields.map((f, i) => fieldCard(f, i, fields.length)))
      : h('div.subtle', t('No fields yet. Add one to make the component form richer.')));
}

function fieldCard(field, index, total) {
  const summaryTitle = h('span.tpl-field__title', field.label || t('Untitled field'));
  const summaryType = h('span.chip', typeLabel(field.type));

  const syncHead = () => {
    summaryTitle.textContent = field.label || t('Untitled field');
    summaryType.textContent = typeLabel(field.type);
  };

  const card = h('details.tpl-field', { open: field.__open ? 'open' : null },
    h('summary.tpl-field__head',
      h('span.tpl-field__caret', '▸'),
      summaryTitle,
      h('code.tpl-field__key', field.key || '—'),
      summaryType,
      field.required ? h('span.chip.chip--accent', t('Required')) : null,
      field.show_on_card ? h('span.chip', t('On card')) : null,
      h('span.grow'),
      h('span.subtle', `${index + 1} / ${total}`)),
    h('div.tpl-field__body',
      h('div.tpl-field__grid',
        h('label.field',
          h('span.field__label', t('Field label')),
          h('input.input.input--sm', {
            value: field.label || '', maxlength: 60,
            oninput: (e) => { field.label = e.target.value; syncHead(); },
          })),
        h('label.field',
          h('span.field__label', t('Key'),
            FieldHint(t('Keys are stable; they cannot be renamed'))),
          h('input.input.input--sm.mono', {
            value: field.key || '', maxlength: 41,
            disabled: !field.__new ? 'disabled' : undefined,
            title: field.__new ? '' : t('A key cannot be renamed: remove the field and add a new one'),
            oninput: (e) => {
              field.key = e.target.value;
              card.querySelector('.tpl-field__key').textContent = field.key || '—';
            },
          })),
        h('label.field',
          h('span.field__label', t('Type')),
          h('select.select.select--sm', {
            onchange: (e) => {
              field.type = e.target.value;
              if (OPTION_TYPES.has(field.type) && !(field.options || []).length) {
                field.options = [{ value: '', label: '' }];
              }
              syncHead();
              paint();
            },
          }, ...TYPES.map(([value, label]) => h('option', {
            value, selected: value === field.type,
          }, t(label))))),
        h('label.field',
          h('span.field__label', t('Width')),
          h('select.select.select--sm', {
            onchange: (e) => { field.width = e.target.value; },
          },
            h('option', { value: 'full', selected: field.width !== 'half' }, t('Full row')),
            h('option', { value: 'half', selected: field.width === 'half' }, t('Half row')))),
        h('label.field',
          h('span.field__label', t('Group')),
          h('input.input.input--sm', {
            value: field.group || '', maxlength: 40,
            placeholder: t('Optional heading, e.g. Build'),
            oninput: (e) => { field.group = e.target.value; },
          })),
        h('label.field.field--inline',
          h('input', {
            type: 'checkbox', checked: !!field.required,
            onchange: (e) => { field.required = e.target.checked; syncHead(); paint(); },
          }),
          h('span.field__label', t('Required when saving a component'))),
        h('label.field.field--inline',
          h('input', {
            type: 'checkbox', checked: !!field.show_on_card,
            onchange: (e) => { field.show_on_card = e.target.checked; syncHead(); },
          }),
          h('span.field__label', t('Show on the component card')))),

      OPTION_TYPES.has(field.type) ? optionsEditor(field) : null,

      h('div.tpl-field__grid',
        h('label.field',
          h('span.field__label', t('Default value')),
          defaultValueControl(field)),
        h('label.field',
          h('span.field__label', t('Placeholder')),
          h('input.input.input--sm', {
            value: field.placeholder || '', maxlength: 120,
            oninput: (e) => { field.placeholder = e.target.value; },
          })),
        h('label.field',
          h('span.field__label', t('Help text')),
          h('input.input.input--sm', {
            value: field.help || '', maxlength: 200,
            placeholder: t('Shown behind the ? beside the label'),
            oninput: (e) => { field.help = e.target.value; },
          })),
        field.type === 'text' || field.type === 'textarea'
          ? h('label.field',
            h('span.field__label', t('Maximum length')),
            h('input.input.input--sm', {
              type: 'number', min: '1', max: '8000', value: field.max_length ?? '',
              oninput: (e) => { field.max_length = e.target.value; },
            }))
          : null,
        field.type === 'number'
          ? h('label.field',
            h('span.field__label', t('Range / step / unit')),
            h('div.row.row--wrap',
              h('input.input.input--sm', {
                type: 'number', placeholder: t('Min'), value: field.min ?? '',
                oninput: (e) => { field.min = e.target.value; },
              }),
              h('input.input.input--sm', {
                type: 'number', placeholder: t('Max'), value: field.max ?? '',
                oninput: (e) => { field.max = e.target.value; },
              }),
              h('input.input.input--sm', {
                type: 'number', placeholder: t('Step'), value: field.step ?? '',
                oninput: (e) => { field.step = e.target.value; },
              }),
              h('input.input.input--sm', {
                placeholder: t('Unit'), value: field.unit || '', maxlength: 20,
                oninput: (e) => { field.unit = e.target.value; },
              })))
          : null,
        field.type === 'tags' || field.type === 'multiselect'
          ? h('label.field',
            h('span.field__label', t('Maximum items')),
            h('input.input.input--sm', {
              type: 'number', min: '1', max: '100', value: field.max_items ?? '',
              oninput: (e) => { field.max_items = e.target.value; },
            }))
          : null),

      h('div.row.row--end',
        index > 0
          ? h('button.btn.btn--sm', { type: 'button', onclick: () => move(index, -1) }, t('Move up'))
          : null,
        index < total - 1
          ? h('button.btn.btn--sm', { type: 'button', onclick: () => move(index, 1) }, t('Move down'))
          : null,
        h('button.btn.btn--sm.btn--danger', {
          type: 'button',
          onclick: () => { current.fields.splice(index, 1); paint(); },
        }, t('Remove field')))));

  return card;
}

function optionsEditor(field) {
  const host = h('div.stack.stack--sm');
  const rows = field.options || (field.options = []);
  const repaint = () => {
    clear(host);
    host.appendChild(h('span.field__label', t('Options')));
    rows.forEach((option, i) => {
      host.appendChild(h('div.row.row--wrap',
        h('input.input.input--sm', {
          placeholder: t('Value (stored)'), value: option.value || '',
          oninput: (e) => { option.value = e.target.value; },
        }),
        h('input.input.input--sm', {
          placeholder: t('Label (shown)'), value: option.label || '',
          oninput: (e) => { option.label = e.target.value; },
        }),
        h('button.btn.btn--sm.btn--icon', {
          type: 'button', title: t('Remove option'),
          onclick: () => { rows.splice(i, 1); repaint(); },
        }, '×')));
    });
    host.appendChild(h('button.btn.btn--sm', {
      type: 'button',
      onclick: () => { rows.push({ value: '', label: '' }); repaint(); },
    }, t('+ Add option')));
  };
  repaint();
  return host;
}

function defaultValueControl(field) {
  const value = field.default;
  if (field.type === 'select' || field.type === 'radio') {
    return h('select.select.select--sm', {
      onchange: (e) => { field.default = e.target.value || null; },
    },
      h('option', { value: '' }, t('Not set')),
      ...(field.options || []).filter((o) => o.value).map((o) => h('option', {
        value: o.value, selected: o.value === value,
      }, o.label || o.value)));
  }
  if (field.type === 'checkbox') {
    return h('select.select.select--sm', {
      onchange: (e) => { field.default = e.target.value === '' ? null : e.target.value === 'true'; },
    },
      h('option', { value: '', selected: value == null }, t('Not set')),
      h('option', { value: 'true', selected: value === true }, t('Yes')),
      h('option', { value: 'false', selected: value === false }, t('No')));
  }
  if (field.type === 'multiselect') {
    return h('input.input.input--sm', {
      value: Array.isArray(value) ? value.join(', ') : '',
      placeholder: t('Comma separated option values'),
      oninput: (e) => { field.__defaultRaw = e.target.value; },
    });
  }
  if (field.type === 'json') {
    return h('textarea.textarea.textarea--sm', {
      rows: '2',
      placeholder: '{"key": "value"}',
      oninput: (e) => { field.__defaultRaw = e.target.value; },
    }, value == null ? '' : JSON.stringify(value));
  }
  return h('input.input.input--sm', {
    type: field.type === 'number' ? 'number' : 'text',
    value: value == null ? '' : String(value),
    placeholder: t('Optional'),
    oninput: (e) => { field.__defaultRaw = e.target.value; },
  });
}

function typeLabel(type) {
  const hit = TYPES.find(([value]) => value === type);
  return hit ? t(hit[1]) : type;
}

function move(index, delta) {
  const fields = current.fields;
  const [item] = fields.splice(index, 1);
  fields.splice(index + delta, 0, item);
  paint();
}

function addField() {
  if ((current.fields || []).length >= 40) {
    error = t('A template can have at most 40 fields');
    paint();
    return;
  }
  const n = (current.fields || []).length + 1;
  current.fields = current.fields || [];
  current.fields.push({
    key: `field_${n}`, label: '', type: 'text', required: false, options: [],
    placeholder: '', help: '', group: '', show_on_card: false, width: 'full',
    default: null, max_length: null, pattern: '', min: null, max: null, step: null,
    max_items: null, unit: '', __new: true, __open: true,
  });
  paint();
}

/* ---------------------------------------------------------------- YAML */

/** The template as a file. Export only; importing the text back is the other half. */
async function exportYaml() {
  try {
    const res = await api.exportComponentTemplate(current.id);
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
  'name: microservice',
  'display: Microservice',
  'fields:',
  '  - key: runtime',
  '    label: Runtime',
  '    type: select',
  '    options:',
  '      - jdk21',
  '      - node',
  '  - key: replicas',
  '    label: Replicas',
  '    type: number',
].join('\n');

function openImport() {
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
      h('div.subtle', t('Paste a template YAML or choose a .yml file. It is checked exactly like the editor: a template name can only exist once, so importing over one asks first.')),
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
        onClick: ({ close }) => submit({}, close),
      },
    ],
  });

  async function submit({ templateId = '', force = false } = {}, close) {
    const text = area.value.trim();
    if (!text) {
      setNote(t('Paste a template YAML first'), 'danger');
      return;
    }
    try {
      const res = await api.importComponentTemplate({
        yaml: text, template_id: templateId, force,
      });
      const row = res.template || res;
      toast(res.created
        ? t('Imported {p0}', { p0: row.name })
        : t('Replaced the fields of {p0}', { p0: row.name }), { kind: 'success' });
      error = '';
      close();
      await load(row.id);
    } catch (err) {
      const details = (err && err.details) || {};
      if (err && err.status === 409 && details.template_id) {
        offerReplace(details);
        return;
      }
      if (err && err.status === 409 && Array.isArray(details.blocking)
          && details.blocking.length) {
        // Same second confirmation the editor gives: the file is not wrong, it just drops data.
        if (await confirmForce(details)) await submit({ templateId, force: true }, close);
        return;
      }
      setNote(firstFieldError(err) || (err && err.message) || t('Import failed'), 'danger');
    }
  }

  /** The 409 already names the template that owns the name, so "replace" needs no lookup. */
  function offerReplace(details) {
    const used = Number(details.usage || 0);
    clear(note);
    note.appendChild(h('div.alert.alert--warn', { role: 'alert' },
      h('div',
        h('div', t('Template {p0} already exists ({p1}).', {
          p0: details.name,
          p1: details.template_display || details.name,
        })),
        h('div.subtle', used
          ? t('{p0} component(s) use it. Replacing overwrites its fields with this file; a value whose key stays keeps its value.', { p0: used })
          : t('Replacing overwrites its fields with this file.'))),
      h('div.alert__actions',
        h('button.btn.btn--sm.btn--danger', {
          type: 'button',
          onclick: (e) => {
            e.currentTarget.disabled = true;
            submit({ templateId: details.template_id }, modal.close);
          },
        }, t('Replace it')))));
  }
}

/** Confirm an import that would remove or retype a field some component has filled in. */
function confirmForce(details) {
  const lines = (details.blocking || []).slice(0, 8).map((b) => `${b.component} · ${b.field} · ${
    b.reason === 'removed' ? t('field removed') : t('type changed')}`);
  return confirmDialog({
    title: t('This change loses data on {p0} component(s)', { p0: details.components || '' }),
    message: h('div',
      h('p', t('Removed fields keep their values and can be restored by adding the key back. A retyped field loses its value, because the old value cannot be read as the new type.')),
      h('ul', ...lines.map((line) => h('li.mono', line)))),
    confirmLabel: t('Apply anyway'),
    busyLabel: t('Applying…'),
  });
}

/* ---------------------------------------------------------------- preview */

function previewPane() {
  const fields = collectFields({ validate: false }).fields;
  const value = {};
  for (const field of fields) {
    if (field.default != null) value[field.key] = field.default;
    else if (field.type === 'select' || field.type === 'radio') {
      const first = (field.options || [])[0];
      if (first) value[field.key] = first.value;
    }
  }
  const note = h('div.field__hint', t('This is the form a component sees. Nothing is saved here.'));
  // The preview renders a schema a person is in the middle of editing, inside a pane that also holds
  // their unsaved work. A field shape the form cannot draw is a problem with the preview, not a reason
  // to blank the page and lose the edit: say what went wrong right here and leave the editor standing.
  try {
    return h('div.stack', note, h('div.tpl-preview', SchemaForm({ fields, value, readOnly: true })));
  } catch (err) {
    return h('div.stack', note,
      h('div.field__error',
        t('This preview could not be drawn: {p0}', { p0: (err && err.message) || String(err) })));
  }
}

/* ---------------------------------------------------------------- save / delete */

function num(value) {
  const text = String(value ?? '').trim();
  if (!text) return null;
  const n = Number(text);
  return Number.isNaN(n) ? null : n;
}

/** Build the API payload. With validate=true, refuses to send an obviously broken schema. */
function collectFields({ validate = true } = {}) {
  const problems = [];
  const seen = new Set();
  const fields = (current.fields || []).map((field, index) => {
    const key = String(field.key || '').trim();
    const label = String(field.label || '').trim();
    if (!label) problems.push(t('Field {p0} needs a label', { p0: index + 1 }));
    if (!/^[a-z][a-z0-9_]{0,40}$/.test(key)) {
      problems.push(t('Field {p0} has an invalid key (lowercase letters, digits, _; must start with a letter)', { p0: index + 1 }));
    } else if (seen.has(key)) {
      problems.push(t('Duplicate key: {p0}', { p0: key }));
    }
    seen.add(key);

    const options = OPTION_TYPES.has(field.type)
      ? (field.options || []).filter((o) => String(o.value || '').trim())
        .map((o) => ({ value: String(o.value).trim(), label: String(o.label || '').trim() }))
      : [];
    if (OPTION_TYPES.has(field.type) && !options.length) {
      problems.push(t('Field {p0} needs at least one option', { p0: index + 1 }));
    }

    let def = field.__defaultRaw !== undefined ? field.__defaultRaw : field.default;
    if (typeof def === 'string') {
      const text = def.trim();
      if (text === '') def = null;
      else if (field.type === 'number') def = Number(text);
      else if (field.type === 'multiselect') def = text.split(/[,，]/).map((v) => v.trim()).filter(Boolean);
      else if (field.type === 'json') {
        try { def = JSON.parse(text); } catch { problems.push(t('Field {p0} has an invalid JSON default', { p0: index + 1 })); }
      }
    }

    return {
      key,
      label,
      type: field.type,
      required: !!field.required,
      default: def,
      options,
      placeholder: String(field.placeholder || ''),
      help: String(field.help || ''),
      group: String(field.group || ''),
      show_on_card: !!field.show_on_card,
      width: field.width === 'half' ? 'half' : 'full',
      max_length: (field.type === 'text' || field.type === 'textarea') ? num(field.max_length) : null,
      pattern: field.type === 'text' ? String(field.pattern || '') : '',
      min: field.type === 'number' ? num(field.min) : null,
      max: field.type === 'number' ? num(field.max) : null,
      step: field.type === 'number' ? num(field.step) : null,
      max_items: (field.type === 'tags' || field.type === 'multiselect') ? num(field.max_items) : null,
      unit: String(field.unit || ''),
    };
  });

  if (validate && problems.length) return { ok: false, problems, fields };
  return { ok: true, problems, fields };
}

async function save() {
  error = '';
  const collected = collectFields();
  if (!collected.ok) {
    error = collected.problems[0];
    paint();
    return;
  }
  const body = {
    display: current.display || '',
    description: current.description || '',
    fields: collected.fields,
  };
  try {
    await api.updateComponentTemplate(current.id, body);
  } catch (e) {
    if (e.status === 409 && e.details && Array.isArray(e.details.blocking) && e.details.blocking.length) {
      const lines = e.details.blocking
        .slice(0, 8)
        .map((b) => `${b.component} · ${b.field} · ${b.reason === 'removed' ? t('field removed') : t('type changed')}`);
      const ok = await confirmDialog({
        title: t('This change loses data on {p0} component(s)', { p0: e.details.components || '' }),
        message: h('div',
          h('p', t('Removed fields keep their values and can be restored by adding the key back. A retyped field loses its value, because the old value cannot be read as the new type.')),
          h('ul', ...lines.map((line) => h('li.mono', line)))),
        confirmLabel: t('Apply anyway'),
        busyLabel: t('Applying…'),
      });
      if (!ok) return;
      try {
        await api.updateComponentTemplate(current.id, { ...body, force: true });
      } catch (again) {
        error = again.message || t('Save failed');
        paint();
        return;
      }
    } else if (e.status === 422) {
      error = firstFieldError(e) || e.message || t('Save failed');
      paint();
      return;
    } else {
      error = e.message || t('Save failed');
      paint();
      return;
    }
  }
  toast(t('Template {p0} saved', { p0: current.display || current.name }), { kind: 'success' });
  await load(current.id);
}

function firstFieldError(e) {
  const list = e && e.details && e.details.errors;
  if (!Array.isArray(list) || !list.length) return '';
  const loc = list[0].loc || [];
  const index = loc.includes('fields') ? Number(loc[loc.indexOf('fields') + 1]) : -1;
  return index >= 0
    ? t('Field {p0}: {p1}', { p0: index + 1, p1: list[0].msg })
    : list[0].msg;
}

async function remove() {
  const usage = current.usage || 0;
  if (usage) {
    const ok = await confirmDialog({
      title: t('Delete {p0}?', { p0: current.display || current.name }),
      message: t('{p0} component(s) still use this template. They keep their values, but stop showing the form. This cannot be undone.', { p0: usage }),
      confirmLabel: t('Detach and delete'),
      busyLabel: t('Deleting…'),
    });
    if (!ok) return;
    try {
      await api.deleteComponentTemplate(current.id, true);
    } catch (e) {
      error = e.message || t('Delete failed');
      paint();
      return;
    }
  } else {
    const ok = await confirmDialog({
      title: t('Delete {p0}?', { p0: current.display || current.name }),
      message: t('The template is removed. This cannot be undone.'),
      confirmLabel: t('Delete'),
      busyLabel: t('Deleting…'),
    });
    if (!ok) return;
    try {
      await api.deleteComponentTemplate(current.id, false);
    } catch (e) {
      error = e.message || t('Delete failed');
      paint();
      return;
    }
  }
  toast(t('Template {p0} deleted', { p0: current.name }), { kind: 'success' });
  current = null;
  await load();
}

function openCreate() {
  const nameInput = h('input.input', {
    placeholder: 'microservice', autocomplete: 'off', maxlength: 64,
  });
  const displayInput = h('input.input', { placeholder: t('Optional; defaults to the name'), maxlength: 120 });
  const descInput = h('input.input', { placeholder: t('One line on what this kind of component is'), maxlength: 500 });
  const err = h('div.field__error');

  Modal({
    title: t('New component template'),
    width: 'min(520px, 100%)',
    body: h('div.stack',
      h('label.field',
        h('span.field__label', t('Template name'),
          FieldHint(t('Lowercase letters, digits, . / - / _ ; used in the exported yml and cannot be changed later'))),
        nameInput),
      h('label.field', h('span.field__label', t('Display name')), displayInput),
      h('label.field', h('span.field__label', t('Description')), descInput),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Create'), kind: 'primary',
        onClick: async ({ close }) => {
          const name = nameInput.value.trim();
          if (!/^[a-z0-9][a-z0-9._-]{0,63}$/.test(name)) {
            err.textContent = t('Template name may only contain lowercase letters, digits, . / - / _ and must start with a letter or digit');
            return;
          }
          try {
            const row = await api.createComponentTemplate({
              name,
              display: displayInput.value.trim(),
              description: descInput.value.trim(),
              fields: [],
            });
            close();
            toast(t('Template {p0} created', { p0: name }), { kind: 'success' });
            await load(row.id);
          } catch (e) {
            err.textContent = e.message || t('Create failed');
          }
        },
      },
    ],
  });
}

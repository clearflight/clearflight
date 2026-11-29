/* SchemaForm: render a component template's fields.
 *
 * This is deliberately separate from `params-form.js`. A run parameter is "empty = do not
 * override the workflow default", so an empty input is not a value; a component field is
 * stored data, an empty input is a real instruction to clear it, and `required` is a save-time
 * check. Sharing the two would mean one of them lies about what an empty box means.
 *
 * The form owns no persistence: it returns `{ok, values, bad}` and the caller decides whether
 * that becomes a create/update request. `values` only contains non-empty fields, which the
 * server reads as "cleared" for every declared key that is absent.
 */

import { h } from './dom.js';
import { FieldHint } from './components.js';
import { t } from './i18n/index.js';

const asList = (value) => (Array.isArray(value) ? value : []);

function groupFields(fields) {
  const groups = [];
  for (const field of fields || []) {
    const name = field.group || '';
    const last = groups[groups.length - 1];
    if (last && last.name === name) last.items.push(field);
    else groups.push({ name, items: [field] });
  }
  return groups;
}

/** Initial control state for one field. */
function rawOf(field, value) {
  if (field.type === 'checkbox') return !!value;
  if (field.type === 'multiselect') return asList(value).slice();
  if (field.type === 'tags') return asList(value).join(', ');
  if (field.type === 'json') return value == null ? '' : JSON.stringify(value, null, 2);
  if (field.type === 'number') return value == null || value === '' ? '' : String(value);
  return value == null ? '' : String(value);
}

/**
 * @param {object}   opts
 * @param {Array}    opts.fields   field definitions from the template
 * @param {object}   opts.value    current values ({key: value})
 * @param {object}   opts.errors   {key: message} from a 422
 * @param {boolean}  opts.readOnly render disabled controls
 * @param {Function} opts.onChange called after every edit
 * @returns HTMLElement with __getValue() / __setErrors()
 */
export function SchemaForm({ fields = [], value = {}, errors = {}, readOnly = false,
                             onChange } = {}) {
  const state = {};
  const errs = { ...(errors || {}) };
  const boxes = {};
  for (const field of fields) state[field.key] = rawOf(field, value[field.key]);

  const root = h('div.schema-form');

  function setValue(field, next) {
    state[field.key] = next;
    if (errs[field.key]) {
      errs[field.key] = '';
      if (boxes[field.key]) boxes[field.key].textContent = '';
    }
    if (typeof onChange === 'function') onChange();
  }

  function control(field) {
    const attrs = readOnly ? { disabled: 'disabled' } : {};
    const current = state[field.key];

    switch (field.type) {
      case 'textarea':
        return h('textarea.textarea', {
          ...attrs, rows: '3', placeholder: field.placeholder || '',
          oninput: (e) => setValue(field, e.target.value),
        }, current || '');

      case 'number':
        return h('div.row', { style: { flexWrap: 'nowrap' } },
          h('input.input', {
            ...attrs, type: 'number', value: current,
            min: field.min ?? undefined, max: field.max ?? undefined,
            step: field.step ?? 'any', placeholder: field.placeholder || '',
            style: { minWidth: '0', flex: '1 1 80px' },
            oninput: (e) => setValue(field, e.target.value),
          }),
          field.unit
            ? h('span.field__hint', { style: { whiteSpace: 'nowrap' } }, field.unit)
            : null);

      case 'select':
        return h('select.select', {
          ...attrs, onchange: (e) => setValue(field, e.target.value),
        },
          h('option', { value: '' }, t('Not set')),
          ...(field.options || []).map((o) => h('option', {
            value: o.value, selected: o.value === current,
          }, o.label || o.value)));

      case 'radio':
        return h('div.schema-form__picks', ...(field.options || []).map((o) => h('label.schema-form__pick',
          h('input', {
            ...attrs, type: 'radio', name: `sf-${field.key}`, value: o.value,
            checked: o.value === current,
            onchange: () => setValue(field, o.value),
          }),
          h('span', o.label || o.value))));

      case 'multiselect': {
        const picked = new Set(asList(current));
        return h('div.schema-form__picks', ...(field.options || []).map((o) => h('label.schema-form__pick',
          h('input', {
            ...attrs, type: 'checkbox', value: o.value, checked: picked.has(o.value),
            onchange: (e) => {
              const next = new Set(asList(state[field.key]));
              if (e.target.checked) next.add(o.value); else next.delete(o.value);
              setValue(field, Array.from(next));
            },
          }),
          h('span', o.label || o.value))));
      }

      case 'checkbox':
        return h('label.schema-form__check',
          h('input', {
            ...attrs, type: 'checkbox', checked: !!current,
            onchange: (e) => setValue(field, e.target.checked),
          }),
          h('span', current ? t('Yes') : t('No')));

      case 'date':
        return h('input.input', {
          ...attrs, type: 'date', value: current,
          min: field.min ?? undefined, max: field.max ?? undefined,
          oninput: (e) => setValue(field, e.target.value),
        });

      case 'url':
        return h('div.stack.stack--sm',
          h('input.input', {
            ...attrs, type: 'url', value: current, placeholder: field.placeholder || 'https://…',
            oninput: (e) => setValue(field, e.target.value),
          }),
          current && !readOnly
            ? h('a', { href: current, target: '_blank', rel: 'noopener noreferrer' },
                t('Open link'))
            : null);

      case 'tags':
        return h('input.input', {
          ...attrs, value: current, placeholder: t('Comma separated, e.g. core, pci'),
          oninput: (e) => setValue(field, e.target.value),
        });

      case 'json':
        return h('textarea.textarea.textarea--sm', {
          ...attrs, rows: '3', placeholder: '{"key": "value"}',
          oninput: (e) => setValue(field, e.target.value),
        }, current || '');

      default:
        return h('input.input', {
          ...attrs, type: 'text', value: current, placeholder: field.placeholder || '',
          maxlength: field.max_length ?? undefined,
          oninput: (e) => setValue(field, e.target.value),
        });
    }
  }

  function fieldRow(field) {
    const err = h('div.field__error', errs[field.key] || '');
    boxes[field.key] = err;
    return h('label.field', { class: field.width === 'half' ? 'field--half' : 'field--full' },
      h('span.field__label',
        field.label,
        field.required ? h('span.field__req', { title: t('Required') }, '*') : null,
        // The template author's help text: one hover away rather than a line under every box
        FieldHint(field.help)),
      control(field),
      err);
  }

  function body() {
    const groups = groupFields(fields);
    // Always a list. Returning a single node here and spreading it — `h('div', ...body())` — threw
    // "Spread syntax requires ...iterable[Symbol.iterator]" for a template with no fields, which is
    // every template in the moment right after it is created, and in the preview pane that took the
    // whole editor down with it.
    if (!groups.length) {
      return [h('div.subtle', t('This template has no fields yet.'))];
    }
    return groups.map((group) => h('div.schema-form__group',
      group.name ? h('div.schema-form__group-title', group.name) : null,
      h('div.schema-form__grid', ...group.items.map(fieldRow))));
  }

  root.appendChild(h('div', ...body()));

  /** Collect current values: {ok, values, bad} — bad lists keys whose JSON/numbers did not parse. */
  root.__getValue = () => {
    const values = {};
    const bad = [];
    for (const field of fields) {
      const raw = state[field.key];
      if (field.type === 'checkbox') { values[field.key] = !!raw; continue; }
      if (field.type === 'multiselect') {
        if (asList(raw).length) values[field.key] = asList(raw).slice();
        continue;
      }
      if (field.type === 'tags') {
        const list = String(raw || '').split(/[,，]/).map((v) => v.trim()).filter(Boolean);
        if (list.length) values[field.key] = list;
        continue;
      }
      if (field.type === 'json') {
        const text = String(raw || '').trim();
        if (!text) continue;
        try { values[field.key] = JSON.parse(text); } catch { bad.push(field.key); }
        continue;
      }
      if (field.type === 'number') {
        const text = String(raw ?? '').trim();
        if (!text) continue;
        const number = Number(text);
        if (Number.isNaN(number)) bad.push(field.key); else values[field.key] = number;
        continue;
      }
      const text = String(raw ?? '');
      if (text.trim() === '') continue;
      values[field.key] = text;
    }
    return { ok: !bad.length, values, bad };
  };

  root.__setErrors = (next) => {
    for (const [key, message] of Object.entries(next || {})) {
      if (!(key in boxes)) continue;
      errs[key] = message;
      boxes[key].textContent = message || '';
    }
  };

  return root;
}

/** Map a 422 envelope onto {field key: message}, for __setErrors(). */
export function schemaFieldErrors(error) {
  const list = error && error.details && error.details.errors;
  if (!Array.isArray(list)) return {};
  const out = {};
  for (const item of list) {
    const loc = (item && item.loc) || [];
    const index = loc.indexOf('custom');
    const key = index >= 0 ? loc[index + 1] : '';
    if (key && !out[key]) out[key] = item.msg || t('Invalid value');
  }
  return out;
}

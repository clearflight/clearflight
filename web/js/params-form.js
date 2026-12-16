/* Run parameter form (UI-P0-2)

   The three modals before this (release / new run / workflow run) had only a bare JSON
   textarea for parameters: the workflow declared vars (which ones, defaults) yet users had
   to guess field names and write JSON by hand, learning of typos only from a server 422 — one long red line.

   Here vars are rendered as a structured form:
   - one row per variable, type inferred from the default (bool → select, number → number input, object/array → small JSON box);
   - empty = do not pass that parameter (the workflow uses its own default), so Jinja defaults
     like `{{ clearflight_home }}/...` are never submitted as literals and dynamic evaluation keeps working;
   - JSON mode is kept as an "advanced" toggle for arbitrary structures; the two modes sync both ways;
   - setErrors() writes field-level 422 errors back under the matching input.

   **Parameters can only come from the workflow's vars; they cannot be added or removed in the UI.**
   The workflow YAML (usually in a git repo) is read-only in this tool: whichever variables it
   declares are the ones used. So there is no "+ add parameter" — inventing a key overrides
   nothing and only makes people think the workflow changed; no per-row "×" either — deleting a
   row cannot remove the variable from the workflow, while clearing the input already means "no override",
   the same thing with one more misleading button. The field list is driven entirely by vars (historical parameters carried in value are read-only). */

import { clear, h } from './dom.js';
import { FieldHint } from './components.js';
import { t } from './i18n/index.js';

const isPlainObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

/** Infer the control type from the default value. */
function kindOf(v) {
  if (typeof v === 'boolean') return 'bool';
  if (typeof v === 'number') return 'number';
  if (v === null || v === undefined) return 'text';
  if (typeof v === 'object') return 'json';
  return 'text';
}

/** Human-readable form of a default value (Jinja template values are flagged; do not submit them verbatim). */
function defaultText(v) {
  if (v === null || v === undefined) return '';
  const s = typeof v === 'object' ? JSON.stringify(v) : String(v);
  return s.length > 60 ? `${s.slice(0, 60)}…` : s;
}

/**
 * Create a parameter form.
 * @param {string} [opts.note] extra explanation for the "?" beside "Run parameters" (a release
 *   dialog also injects version / component / env, which a bare workflow run does not)
 * @returns HTMLElement with __getValue() / __setErrors().
 */
export function ParamsForm({ vars = {}, value = {}, errors = {}, onChange, note = '' } = {}) {
  const varKeys = Object.keys(vars || {});
  // Form mode only makes sense when the workflow actually declares vars; otherwise go straight to JSON
  let mode = varKeys.length ? 'form' : 'json';
  // key -> raw string in the control (bool uses 'true' / 'false' / '')
  let raw = {};
  let extra = [];      // historical parameters present in an existing binding but absent from this workflow's vars
  let errs = { ...errors };
  let json = JSON.stringify(value || {}, null, 2);
  // Keys the user edited in this form: resolved prefills must never overwrite them.
  const touched = new Set();
  // key -> the live input/select/textarea, so prefills can update a field without re-rendering
  let controls = {};

  const kinds = {};
  for (const [k, v] of Object.entries(vars || {})) kinds[k] = kindOf(v);
  for (const [k, v] of Object.entries(value || {})) {
    if (!(k in kinds)) kinds[k] = kindOf(v);
    raw[k] = toRaw(kinds[k], v);
    if (!varKeys.includes(k)) extra.push(k);
  }

  const root = h('div.params-form');

  function toRaw(kind, v) {
    if (v === undefined || v === null) return '';
    if (kind === 'bool') return v ? 'true' : 'false';
    if (typeof v === 'object') return JSON.stringify(v);
    return String(v);
  }

  function syncJson() {
    const { params } = collect();
    json = JSON.stringify(params, null, 2);
  }

  /** Collect current values: { ok, params, bad }. bad lists field names that failed to parse. */
  function collect() {
    if (mode === 'json') return collectJson();
    const params = {};
    const bad = [];
    for (const k of [...varKeys, ...extra]) {
      const r = raw[k];
      if (r === undefined || String(r).trim() === '') continue;   // empty = use the default
      const kind = kinds[k] || 'text';
      if (kind === 'bool') { params[k] = r === 'true'; continue; }
      if (kind === 'number') {
        const n = Number(r);
        if (Number.isNaN(n)) { bad.push(k); continue; }
        params[k] = n; continue;
      }
      if (kind === 'json') {
        try { params[k] = JSON.parse(r); } catch { bad.push(k); }
        continue;
      }
      params[k] = r;
    }
    return { ok: !bad.length, params, bad };
  }

  function collectJson() {
    const area = root.querySelector('textarea');
    const text = area ? area.value : json;
    json = text;
    try {
      const obj = text.trim() ? JSON.parse(text) : {};
      if (!isPlainObject(obj)) return { ok: false, params: {}, bad: [], error: t('Parameters must be a JSON object (e.g. {"version":"1.2.3"})') };
      return { ok: true, params: obj, bad: [] };
    } catch (e) {
      return { ok: false, params: {}, bad: [], error: t('Parameters are not valid JSON: {p0}', { p0: e.message }) };
    }
  }

  /* ------------------------------------------------------------ form mode */

  function row(key) {
    const kind = kinds[key] || 'text';
    const declared = Object.prototype.hasOwnProperty.call(vars || {}, key);
    const def = declared ? vars[key] : undefined;
    const noDefault = def === undefined || def === null || def === '';
    const err = h('div.field__error', errs[key] || '');

    let control;
    if (kind === 'bool') {
      control = h('select.select.select--sm', {
        onchange: (e) => { touched.add(key); raw[key] = e.target.value; errs[key] = ''; err.textContent = ''; emit(); },
      },
        option('', t('Default ({p0})', { p0: defaultText(def) || '—' }), raw[key]),
        option('true', 'true', raw[key]),
        option('false', 'false', raw[key]));
    } else if (kind === 'json') {
      control = h('textarea.textarea.textarea--sm', {
        placeholder: t('JSON, e.g. {"a":1}'),
        oninput: (e) => { touched.add(key); raw[key] = e.target.value; errs[key] = ''; err.textContent = ''; emit(); },
      }, raw[key] || '');
    } else {
      control = h('input.input', {
        type: kind === 'number' ? 'number' : 'text',
        value: raw[key] || '',
        placeholder: def === undefined ? '' : t('Default: {p0}', { p0: defaultText(def) }),
        oninput: (e) => { touched.add(key); raw[key] = e.target.value; errs[key] = ''; err.textContent = ''; emit(); },
      });
    }
    controls[key] = control;

    // Historical parameter: the workflow no longer declares this variable (YAML changed / pipeline
    // switched) but an existing binding still holds a value. Keep it editable — send it back on
    // save; do not silently drop the user's value just because the UI has no delete button. Clearing = not passing.
    const hint = !declared
      ? t('This variable is not declared in the workflow (legacy value kept; clear it to stop sending)')
      : (noDefault ? t('No default value in the workflow')
        : t('Default: {p0}{p1}', { p0: defaultText(def) || '—', p1: String(def).includes('{{') ? t(' (template, evaluated at runtime)') : '' }));

    return h('div.params-form__row',
      h('div.params-form__key',
        h('code', key),
        FieldHint(hint),
        declared ? null : h('span.params-form__req', { title: t('This variable is not declared in the workflow') }, t('Not declared')),
        declared && noDefault
          ? h('span.params-form__req', { title: t('No default in the workflow; please fill it in') }, t('Please fill in')) : null),
      h('div.params-form__val', control, err));
  }

  function formMode() {
    const rows = h('div.params-form__rows');
    for (const k of varKeys) rows.appendChild(row(k));
    for (const k of extra) rows.appendChild(row(k));

    return h('div',
      h('div.params-form__head',
        h('span.field__label',
          t('Run parameters'),
          FieldHint(note || t('Leave blank to keep the workflow default'))),
        h('div.grow'),
        h('button.btn.btn--ghost.btn--sm', {
          type: 'button',
          title: t('Fill the inputs with defaults declared in the workflow (templates are inserted verbatim)'),
          onclick: () => {
            for (const k of varKeys) raw[k] = toRaw(kinds[k], vars[k]);
            render();
            emit();
          },
        }, t('Fill defaults')),
        h('button.btn.btn--ghost.btn--sm', {
          type: 'button',
          onclick: () => { syncJson(); mode = 'json'; render(); emit(); },
        }, t('JSON mode'))),
      rows);
  }

  /* ------------------------------------------------------------ JSON mode */

  function jsonMode() {
    return h('div',
      h('div.params-form__head',
        h('span.field__label',
          t('Run parameters (JSON)'),
          FieldHint(t('JSON object; overrides same-named vars in the workflow'))),
        h('div.grow'),
        varKeys.length ? h('button.btn.btn--ghost.btn--sm', {
          type: 'button',
          onclick: () => {
            const r = collectJson();
            if (!r.ok) { render(); return; }
            raw = {}; extra = [];
            for (const [k, v] of Object.entries(r.params)) {
              if (!kinds[k]) kinds[k] = kindOf(v);
              raw[k] = toRaw(kinds[k], v);
              if (!varKeys.includes(k)) extra.push(k);
            }
            mode = 'form'; render(); emit();
          },
        }, t('Form mode')) : null),
      h('textarea.textarea', {
        placeholder: '{"version": "1.2.3"}',
        oninput: (e) => { json = e.target.value; emit(); },
      }, json));
  }

  function option(value, text, current) {
    const el = h('option', { value }, text);
    if (value === String(current ?? '')) el.selected = true;
    return el;
  }

  function emit() {
    if (typeof onChange === 'function') onChange(collect().params);
  }

  function render() {
    clear(root);
    controls = {};
    root.appendChild(mode === 'form' ? formMode() : jsonMode());
  }

  render();

  root.__getValue = () => collect();
  // Update fields whose workflow default is a template (e.g. {{ component_meta.custom.x }})
  // once the values they reference are known (branch chosen, version read). Only untouched
  // fields change; anything the user edited stays exactly as typed.
  root.__applyPrefills = (values) => {
    if (mode !== 'form') return;
    for (const [k, v] of Object.entries(values || {})) {
      if (!varKeys.includes(k) || touched.has(k)) continue;
      const kind = kinds[k] || 'text';
      const next = toRaw(kind, v);
      if (raw[k] === next) continue;
      raw[k] = next;
      const ctl = controls[k];
      if (ctl) {
        if (ctl.tagName === 'SELECT') ctl.value = next;
        else if (ctl.tagName === 'TEXTAREA') ctl.value = next;
        else ctl.value = next;
      }
    }
  };
  root.__setErrors = (next) => {
    errs = { ...(next || {}) };
    // In form mode, unknown fields (e.g. parameters submitted in JSON mode) must render too: add rows for them
    if (mode === 'form') {
      for (const k of Object.keys(errs)) {
        if (!kinds[k]) kinds[k] = 'text';
        if (!varKeys.includes(k) && !extra.includes(k)) extra.push(k);
      }
    }
    render();
  };
  return root;
}

/** Flatten the backend 422 details.errors into { parameter field name: error message }. */
export function paramFieldErrors(err) {
  const list = err && err.details && err.details.errors;
  if (!Array.isArray(list)) return {};
  const out = {};
  for (const e of list) {
    const loc = (e && e.loc) || [];
    // loc looks like ['body','params','version']; take the first key after params

    const i = loc.indexOf('params');
    const key = i >= 0 ? loc[i + 1] : loc[loc.length - 1];
    if (key && !out[key]) out[key] = (e && e.msg) || t('Invalid value');
  }
  return out;
}

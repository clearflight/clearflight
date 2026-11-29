/* One credential form, two owners.

   The application's credentials page and the personal "My credentials" page ask for exactly
   the same thing -- a type, a name, and the fields that type declares -- and differ only in
   who owns the row and whether an expiry date makes sense. Keeping two copies of this form
   would mean the "secret field stays $encrypted$ unless you type" rule has two chances to
   drift, so the page passes its save function in and this module owns the rest. */

import { FieldHint, Modal, toast } from './components.js';
import { h, mount } from './dom.js';
import { t } from './i18n/index.js';

export const PLACEHOLDER = '$encrypted$';

/* N1 (2.5.1): a type's display name is its identity in every dropdown, so it must be
   unambiguous. The API refuses a second type with the same display name, but rows written
   before that check still exist (fourteen types all labelled "QA"), so fall back to the unique
   technical name for the ambiguous ones only. */
export function typeLabelOf(ty, all) {
  const label = ty.display || ty.name;
  const twins = (all || []).filter((o) => (o.display || o.name) === label).length;
  return twins > 1 ? `${label} · ${ty.name}` : label;
}

/**
 * @param {object|null} cred        existing credential (edit) or null (create)
 * @param {Array}      types        credential type definitions
 * @param {Function}   save         async (payload) => void; throws on failure
 * @param {Function}   onSaved      called after a successful save
 * @param {boolean}    withExpiry   personal credentials carry an expiry date
 * @param {string}     hint         one line above the fields (optional)
 * @param {boolean}    lockName     personal credentials are named after their type: the name
 *                                  follows the type picker instead of being typed
 * @param {object}     existingByType  {type_name: credential} for the "this replaces it" note
 */
export function openCredentialForm({
  cred = null, types = [], save, onSaved = () => {}, withExpiry = false, hint = '',
  lockName = false, existingByType = {},
}) {
  const editing = Boolean(cred);
  const typeName = cred?.type_name || types[0]?.name || '';
  let currentType = types.find((ty) => ty.name === typeName) || null;

  const nameInput = h('input.input', {
    value: cred?.name || '',
    placeholder: 'prod-api',
    readOnly: lockName,
  });
  const descInput = h('input.input', { value: cred?.description || '', placeholder: t('Optional') });
  const expiryInput = withExpiry
    ? h('input.input', { type: 'date', value: cred?.expires_at || '' })
    : null;
  const fieldsBox = h('div.cred-form__fields');
  const replaceNote = h('div.field__hint');
  replaceNote.hidden = true;

  // Locked mode: the name IS the type. Keeping the two in sync here (rather than in the page)
  // means the payload can never carry a name the server would silently rewrite.
  const syncLockedName = () => {
    if (!lockName) return;
    nameInput.value = currentType?.name || '';
    if (editing) {                 // already this row: "saving replaces it" would be noise
      replaceNote.hidden = true;
      return;
    }
    const existing = existingByType[currentType?.name];
    replaceNote.textContent = existing
      ? t('You already have a {p0} credential — saving replaces its token.', { p0: existing.name })
      : t('A new {p0} credential will be created for you.', { p0: currentType?.name || '' });
    replaceNote.hidden = !currentType?.name;
  };

  const buildFields = () => {
    mount(fieldsBox);
    const spec = currentType?.inputs?.fields || [];
    if (!spec.length) {
      fieldsBox.appendChild(h('div.field__hint', t('This type defines no fields.')));
      return;
    }
    for (const f of spec) {
      const required = (currentType.inputs.required || []).includes(f.id);
      const stored = cred?.inputs?.[f.id];
      // Edit mode: show the placeholder when a value exists; leaving it untouched sends it
      // back and the server keeps the value.
      const value = (editing && f.secret && stored) ? PLACEHOLDER : (stored ?? f.default ?? '');
      let input;
      if (f.choices?.length) {
        input = h('select.select', {},
          ...f.choices.map((c) => {
            const o = h('option', { value: c }, c);
            if (String(value) === String(c)) o.selected = true;
            return o;
          }));
      } else if (f.multiline || (f.secret && String(f.id).includes('key'))) {
        input = h('textarea.textarea', { placeholder: f.help_text || '' }, value ?? '');
      } else {
        input = h('input.input', {
          type: f.secret ? 'password' : 'text',
          value: value ?? '',
          placeholder: f.help_text || '',
          autocomplete: 'off',
        });
      }
      input.dataset.field = f.id;
      fieldsBox.appendChild(h('label.field',
        h('span.field__label',
          f.label || f.id,
          required ? h('span.cred-form__req', ' *') : null,
          f.secret ? h('span.chip', 'secret') : null,
          FieldHint(f.secret
            ? t('Stored encrypted and never returned; keep $encrypted$ to leave it unchanged')
            : (f.help_text || ''))),
        input));
    }
  };

  const typeSelect = h('select.select', {
    disabled: editing,
    onchange: (e) => {
      currentType = types.find((ty) => ty.name === e.target.value) || null;
      buildFields();
      syncLockedName();
    },
  }, ...types.map((ty) => {
    const o = h('option', { value: ty.name }, typeLabelOf(ty, types));
    if (ty.name === typeName) o.selected = true;
    return o;
  }));

  buildFields();
  syncLockedName();

  const form = h('div.cred-form',
    hint ? h('div.field__hint', hint) : null,
    h('label.field',
      h('span.field__label', t('Name'),
        FieldHint(lockName
          ? t('Named after its type, so everyone references the same name: user_credentials: [api]')
          : t('Referenced by this name in YAML: credentials: [prod-api]'))),
      nameInput,
      lockName ? replaceNote : null),
    h('label.field', h('span.field__label', t('Credential types')), typeSelect),
    h('label.field', h('span.field__label', t('Description')), descInput),
    withExpiry
      ? h('label.field',
        h('span.field__label', t('Expires on'),
          FieldHint(t('Optional. A reminder for you: an expired token is reported before a run starts, not silently skipped'))),
        expiryInput)
      : null,
    h('div.cred-form__sep', t('Fields')),
    fieldsBox);

  const submit = async ({ close }) => {
    const inputs = {};
    for (const el of fieldsBox.querySelectorAll('[data-field]')) {
      inputs[el.dataset.field] = el.value;
    }
    const payload = {
      name: lockName ? typeSelect.value : nameInput.value.trim(),
      type: typeSelect.value,
      description: descInput.value.trim(),
      inputs,
    };
    if (withExpiry) payload.expires_at = expiryInput.value;
    try {
      await save(payload);
      // The server upserts by type, so "created" is only truthful when no row existed.
      const replaced = lockName && Boolean(existingByType[typeSelect.value]);
      toast((editing || replaced) ? t('Updated') : t('Created'), { kind: 'success' });
      close();
      onSaved();
    } catch (err) {
      toast(err.message, { title: t('Save failed'), kind: 'error' });
    }
  };

  return Modal({
    title: editing ? t('Edit credential {p0}', { p0: cred.name }) : t('New credential'),
    body: form,
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      { label: editing ? t('Save') : t('Create'), kind: 'primary', onClick: submit },
    ],
  });
}

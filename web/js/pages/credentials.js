/* Credentials page: two tabs — credential types (field schema + injector) and credential instances (encrypted values).

Security boundary (all the frontend can do):
- secret fields in the form always show the placeholder `$encrypted$` and **never echo the plaintext** (the backend does not return it)
- unchanged secret fields are sent back as the placeholder, and the server keeps the stored value
- no "reveal" path anywhere: the API never returns a stored secret, and there is no CLI to bypass that
*/

import { api } from '../api.js';
import { isAdmin, isSystemAdmin } from '../auth.js';
import {
  CodeBlock, EmptyState, ErrorAlert, Modal, PageIntro, Pager, SkeletonRows, StatCard,
  confirmDialog, toast,
  FieldHint,
} from '../components.js';
import { openCredentialForm, typeLabelOf } from '../credential-form.js';
import { h, mount, renderList } from '../dom.js';
import {
  createPager, pagerBegin, pagerCursor, pagerFail, pagerNext, pagerPrev, pagerQuery, pagerRange,
  pagerReset, pagerRestore, pagerSetSize, pagerWalk,
} from '../pagination.js';
import { setQuery } from '../router.js';
import { state } from '../store.js';
import { t } from '../i18n/index.js';

let root = null;
/* Cursor stack, page number, page size and the in-flight guard: pagination.js. */
const pager = createPager();

/* UI-P1-2: the tab and the filters sync with the URL (#/credentials?tab=types / ?tab=credentials&type=ssh&q=prod). */
const FILTER_KEYS = ['type', 'q'];

export function credentialsFilterFromQuery(query = {}) {
  state.credentialsTab = query.tab === 'types' ? 'types' : 'credentials';
  const f = state.credentialsFilter;
  for (const k of FILTER_KEYS) f[k] = query[k] || '';
  pagerRestore(pager, { page: query.page, size: query.size });
}

function writeQuery(extra = {}) {
  const f = state.credentialsFilter;
  setQuery({
    tab: state.credentialsTab === 'types' ? 'types' : '',
    ...Object.fromEntries(FILTER_KEYS.map((k) => [k, f[k] || ''])),
    ...pagerQuery(pager),
    ...extra,
  });
}

export function mountCredentials(el) {
  root = el;
  credentialsFilterFromQuery((state.route && state.route.query) || {});
  render();
  load();
}

export function unmountCredentials() {
  root = null;
}

/* ---------------------------------------------------------------- skeleton */

function render() {
  const tab = state.credentialsTab;
  const tabs = h('div.seg', { role: 'tablist' },
    tabBtn('credentials', t('Credentials'), tab),
    tabBtn('types', t('Credential types'), tab));

  const head = h('div.page-head',
    h('div',
      h('div.page-head__title', h('h2', t('Credentials'))),
      PageIntro({
        desc: t('Types define fields and injection; instances hold the values. Secret fields are encrypted and redacted from logs and artifacts'),
        details: t('A credential has two parts: a type (its fields, and how they are injected — env, extra_vars or file) and the values themselves.') +
          t('Fields marked secret are encrypted, never returned, and redacted wherever they appear in logs or artifacts.'),
      })));

  const body = h('div', { dataset: { role: 'tab-body' } }, skeleton());
  // Tabs below the title, left-aligned: in the header's action slot they sat exactly where "New
  // credential" sits on other pages, so a tab looked like the page's primary button.
  mount(root, head, h('div.page-tabs', tabs), body);
}

function tabBtn(name, label, current) {
  return h('button', {
    class: `seg__item${name === current ? ' is-active' : ''}`,
    role: 'tab',
    'aria-selected': String(name === current),
    onclick: () => {
      if (state.credentialsTab === name) return;
      state.credentialsTab = name;
      if (name === 'types') {
        Object.assign(state.credentialsFilter, { type: '', q: '' });
        pagerReset(pager);
      }
      writeQuery();
      render();
      load();
    },
  }, label);
}

function skeleton() {
  return h('div.stack--lg',
    h('div.stats', ...Array.from({ length: 4 }, () =>
      h('div.skeleton.skeleton--block', { style: { height: '68px' } }))),
    SkeletonRows(4));
}

/* ---------------------------------------------------------------- data */

async function load({ silent = false } = {}) {
  if (!root) return;
  const body = root.querySelector('[data-role="tab-body"]');
  if (!body) return;
  let token = 0;
  try {
    const [types, status] = await Promise.all([
      api.credentialTypes(), api.credentialStatus(),
    ]);
    state.credentialTypes = types;
    state.credentialCrypto = status;
    if (state.credentialsTab === 'types') {
      // No list on this tab: release the pager instead of leaving both buttons dead.
      pagerFail(pager, pagerBegin(pager));
      paintTypes(body);
      return;
    }
    const f = state.credentialsFilter;
    token = pagerBegin(pager);
    const query = { limit: pager.size, cursor: pagerCursor(pager), type: f.type, q: f.q };
    const [first, stats] = await Promise.all([
      api.credentials(query),
      api.credentialStats(),
    ]);
    // `?page=3` cannot be turned back into a cursor: walk forward from page 1 (bounded).
    const page = await pagerWalk(pager, token, first,
      (cursor, size) => api.credentials({ ...query, limit: size, cursor }));
    state.credentials.items = page.items;
    state.credentialStats = stats;
    paintCredentials(body);
  } catch (err) {
    pagerFail(pager, token);
    if (!silent) toast(err.message, { title: t('Failed to load credentials'), kind: 'error' });
    mount(body, ErrorAlert(err, { onRetry: () => load() }));
  }
}

/* Only the unhealthy state gets a banner. The healthy one used to print the mode, the key id and the
   key source above the list: the mode and the source are deployment detail nobody on this page can
   act on, and the key id is a fingerprint of the passphrase. Encryption is the expected state, so it
   stays quiet; plaintext storage is the thing worth interrupting someone for. */
function cryptoNote() {
  const c = state.credentialCrypto;
  if (!c || c.enabled) return null;
  return h('div.alert.alert--warn',
    h('span', t('Storing secret values in plaintext: {p0}.', { p0: c.reason || t('CLEARFLIGHT_SECRET_KEY is not configured and cryptography is unavailable') })
      + t('Install cryptography or set CLEARFLIGHT_SECRET_KEY before creating credentials.')));
}

/* ---------------------------------------------------------------- credential list */

function paintCredentials(body) {
  const stats = state.credentialStats || { total: 0, encrypted: 0, plaintext: 0, types: 0, by_type: {} };
  const f = state.credentialsFilter;
  const items = state.credentials.items || [];

  const toolbar = h('div.toolbar',
    h('label.field', { style: { minWidth: '160px' } },
      h('span.field__label', t('Type')),
      select((v) => { f.type = v; pagerReset(pager); writeQuery(); load(); },
        option('', t('All'), f.type),
        ...(state.credentialTypes || []).map((ty) => option(ty.name, typeLabelOf(ty, state.credentialTypes), f.type)))),
    h('label.field', { style: { minWidth: '200px' } },
      h('span.field__label', t('Search')),
      h('input.input.input--sm', {
        value: f.q, placeholder: t('Name or description'),
        onchange: (e) => { f.q = e.target.value; pagerReset(pager); writeQuery(); load(); },
      })),
    h('div.toolbar__spacer'),
    h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')),
    // Write permission: credential instances = application admin (Phase-3 review issue 6).
    // No button, so non-admins do not hit a 403 after clicking.
    ...(isAdmin() ? [h('button.btn.btn--primary.btn--sm',
      { onclick: () => openCredentialForm({
        types: state.credentialTypes || [],
        save: (payload) => api.createCredential(payload),
        onSaved: () => load({ silent: true }),
      }) }, t('+ New credential'))] : []));

  const statsRow = h('div.stats',
    StatCard({ label: t('Total credentials'), value: stats.total }),
    StatCard({ label: t('Stored encrypted'), value: stats.encrypted, tone: 'success' }),
    StatCard({ label: t('Stored in plaintext'), value: stats.plaintext, tone: stats.plaintext ? 'failed' : undefined }),
    StatCard({ label: t('Available types'), value: stats.types }));

  const list = h('div.cred-list.fill-scroll', { dataset: { fill: '1' } });
  if (!items.length) {
    list.appendChild(EmptyState({
      icon: '🔑',
      title: f.type || f.q ? t('No matching credentials') : t('No credentials yet'),
      desc: f.type || f.q ? t('Try a different filter.') : t('Create a credential, then reference it by name in the workflow\'s credentials.'),
      action: isAdmin()
        ? h('button.btn.btn--primary', {
          onclick: () => openCredentialForm({
            types: state.credentialTypes || [],
            save: (payload) => api.createCredential(payload),
            onSaved: () => load({ silent: true }),
          }),
        }, t('+ New credential'))
        : null,
    }));
  } else {
    renderList(list, items, {
      key: (c) => c.id,
      create: (c) => CredRow(c),
      update: (node, c) => updateCredRow(node, c),
    });
  }

  // Nothing to page when the list is empty: a row of "Previous / 0 items / Next" under the empty
  // state is three dead controls. Kept when a cursor is set, so stepping back out of an empty page
  // still works.
  // The stats above are unfiltered, so a total only belongs here while no filter is on.
  const pagerBar = (items.length || pager.page > 1) ? Pager({
    page: pager.page,
    size: pager.size,
    hasMore: pager.hasMore,
    busy: pager.busy,
    ...pagerRange(pager, items.length),
    total: (!f.type && !f.q) ? (stats.total || 0) : 0,
    onPrev: () => { if (pagerPrev(pager)) { writeQuery(); load(); } },
    onNext: () => { if (pagerNext(pager)) { writeQuery(); load(); } },
    onSize: (n) => { if (pagerSetSize(pager, n)) { writeQuery(); load(); } },
  }) : null;

  mount(body, cryptoNote() || '', toolbar, statsRow, list, pagerBar);
}

function CredRow(c) {
  const type = c.type || (state.credentialTypes || []).find((ty) => ty.name === c.type_name) || null;
  const secretCount = ((type?.inputs?.fields) || []).filter((f) => f.secret).length;
  return h('div.cred-item', { dataset: { key: c.id } },
    h('div.cred-item__main',
      h('div.cred-item__title',
        h('span', c.name),
        h('span.chip', c.type_name),
        c.encrypted
          ? h('span.badge.badge--success', t('Encrypted'))
          : h('span.badge.badge--neutral', secretCount ? t('Plaintext') : t('No secret fields'))),
      h('div.cred-item__meta',
        c.description || '—',
        h('span.cred-item__id', c.id),
        c.key_id ? h('span', `key_id ${c.key_id}`) : null)),
    h('div.cred-item__side',
      ...(isAdmin() ? [
        h('button.btn.btn--sm', {
          onclick: () => openCredentialForm({
            cred: c,
            types: state.credentialTypes || [],
            save: (payload) => api.updateCredential(c.name, payload),
            onSaved: () => load({ silent: true }),
          }),
        }, t('Edit')),
        h('button.btn.btn--sm.btn--danger', { onclick: () => askDelete(c) }, t('Delete')),
      ] : [])));
}

function updateCredRow(node, c) {
  const fresh = CredRow(c);
  node.replaceWith(fresh);
  return fresh;
}

/* ---------------------------------------------------------------- type list */

function paintTypes(body) {
  const items = state.credentialTypes || [];
  const toolbar = h('div.toolbar',
    h('div.toolbar__spacer'),
    h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')),
    // The type table is global: only system administrators may write (changing a type affects every tenant's credentials)
    ...(isSystemAdmin() ? [h('button.btn.btn--primary.btn--sm',
      { onclick: () => openTypeForm(null) }, t('+ New type'))] : []));

  const list = h('div.cred-list.fill-scroll', { dataset: { fill: '1' } });
  if (!items.length) {
    list.appendChild(EmptyState({ icon: '🧾', title: t('No credential types'), desc: t('Built-in types are seeded at start-up.') }));
  } else {
    renderList(list, items, {
      key: (row) => row.id,
      create: (row) => TypeRow(row),
      update: (node, row) => { const f = TypeRow(row); node.replaceWith(f); return f; },
    });
  }
  mount(body, toolbar, list);
}

function TypeRow(ty) {
  const fields = (ty.inputs?.fields) || [];
  const injectors = Object.keys(ty.injectors || {});
  return h('div.cred-item', { dataset: { key: ty.id } },
    h('div.cred-item__main',
      h('div.cred-item__title',
        h('span', ty.display || ty.name),
        h('span.chip', ty.kind),
        ty.managed ? h('span.badge.badge--brand', t('Built-in')) : h('span.badge.badge--neutral', t('Custom')),
        h('span.chip', t('{p0} credentials', { p0: ty.credential_count }))),
      h('div.cred-item__meta',
        h('span.cred-item__id', ty.name),
        ty.description || ''),
      h('div.cred-item__fields',
        ...fields.map((f) => h('span.chip',
          `${f.label || f.id}${f.secret ? ' · ' + t('secret') : ''}`,
          h('span.cred-item__fid', f.id))),
        ...injectors.map((k) => h('span.chip.chip--env', t('Inject {p0}', { p0: k }))))),
    h('div.cred-item__side',
      h('button.btn.btn--sm', { onclick: () => openTypeDetail(ty) }, t('Details')),
      (ty.managed || !isSystemAdmin())
        ? null
        : h('button.btn.btn--sm', { onclick: () => openTypeForm(ty) }, t('Edit')),
      (ty.managed || !isSystemAdmin())
        ? null
        : h('button.btn.btn--sm.btn--danger', { onclick: () => askDeleteType(ty) }, t('Delete'))));
}

/* ---------------------------------------------------------------- credential form */

/* ---------------------------------------------------------------- type form */

/* UI-P2-7: type definitions used to be two bare JSON textareas, and Jinja variable names had to be memorized.
   Now split into structured editors:
   - "fields" is a table with one row per field (id / display name / type / required / secret / help), with add, delete, move up, move down
   - "injector" is edited in three sections, env / extra_vars / file, one column each for key and value
   - each section keeps an "edit JSON directly" toggle — the structured form covers the common cases, complex ones can still be hand-written
   Field id validity (alphanumerics and underscore, not starting with a digit) and "choice needs options" are checked before submit,
   so you do not go all the way round only to be rejected with a 400. */

const FIELD_ID_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
/* Functions, not constants: labels must follow a language switch without a reload. */
const FIELD_TYPE_OPTIONS = () => [
  ['string', t('string (text)')],
  ['boolean', t('boolean')],
  ['number', t('number')],
  ['integer', t('integer')],
  ['choice', t('choice (enum)')],
];
const INJECTOR_SECTIONS = () => [
  ['env', t('env (environment variable)')],
  ['extra_vars', t('extra_vars (Ansible variables)')],
  ['file', t('file (write to disk)')],
];

/** One field row editor; returns { el, read() } */
function fieldRow(f = {}, onChange = () => {}) {
  const idInput = h('input.input.input--sm.mono', {
    value: f.id || '', placeholder: 'api_token', title: t('Field id (used as a Jinja variable name)'),
    oninput: onChange,
  });
  const labelInput = h('input.input.input--sm', { value: f.label || '', placeholder: 'Token', oninput: onChange });
  const typeSel = h('select.select.select--sm',
    ...FIELD_TYPE_OPTIONS().map(([v, label]) => {
      const o = h('option', { value: v }, label);
      if ((f.type || 'string') === v) o.selected = true;
      return o;
    }));
  typeSel.addEventListener('change', onChange);
  const reqCb = h('input', { type: 'checkbox', checked: Boolean(f.required), onchange: onChange });
  const secretCb = h('input', { type: 'checkbox', checked: Boolean(f.secret), onchange: onChange });
  const helpInput = h('input.input.input--sm', { value: f.help_text || '', placeholder: t('Description (optional)'), oninput: onChange });
  const choicesInput = h('input.input.input--sm', {
    value: (f.choices || []).join(','), placeholder: t('Options, comma separated'),
    style: { display: (f.type === 'choice') ? '' : 'none' },
    oninput: onChange,
  });
  typeSel.addEventListener('change', () => {
    choicesInput.style.display = typeSel.value === 'choice' ? '' : 'none';
    onChange();
  });

  const el = h('div.cred-field-row',
    h('div.cred-field-row__main',
      h('label.cred-field-mini', h('span', 'id'), idInput),
      h('label.cred-field-mini', h('span', t('Display name')), labelInput),
      h('label.cred-field-mini', h('span', t('Type')), typeSel),
      h('label.cred-field-mini.cred-field-mini--cb', h('span', t('Required')), reqCb),
      h('label.cred-field-mini.cred-field-mini--cb', h('span', t('Secret')), secretCb)),
    h('div.cred-field-row__sub',
      h('label.cred-field-mini', h('span', t('Description')), helpInput),
      h('label.cred-field-mini', h('span', t('Options')), choicesInput)),
    h('button.btn.btn--sm.btn--ghost.cred-field-row__del', {
      type: 'button', title: t('Remove this field'),
      onclick: () => { el.remove(); onChange(); },
    }, '×'));

  const read = () => ({
    id: idInput.value.trim(),
    label: labelInput.value.trim() || idInput.value.trim(),
    type: typeSel.value,
    required: reqCb.checked,
    secret: secretCb.checked,
    help_text: helpInput.value.trim(),
    choices: typeSel.value === 'choice'
      ? choicesInput.value.split(',').map((s) => s.trim()).filter(Boolean)
      : [],
  });
  return { el, read };
}

/** Key/value editor for one injector section (env / extra_vars / file); returns { el, read() } */
function injectorBlock(section, obj = {}, onChange = () => {}) {
  const rows = h('div.cred-inj__rows');
  const addRow = (k = '', v = '') => {
    const kIn = h('input.input.input--sm.mono', { value: k, placeholder: 'CLEARFLIGHT_TOKEN', oninput: onChange });
    const vIn = h('input.input.input--sm.mono', { value: v, placeholder: '{{ token }}', oninput: onChange });
    const row = h('div.cred-inj__row',
      kIn, h('span.cred-inj__eq', '='), vIn,
      h('button.btn.btn--sm.btn--ghost', {
        type: 'button', title: t('Remove this item'),
        onclick: () => { row.remove(); onChange(); },
      }, '×'));
    rows.appendChild(row);
  };
  for (const [k, v] of Object.entries(obj || {})) addRow(k, String(v ?? ''));

  const el = h('div.cred-inj',
    h('div.cred-inj__head',
      h('span.cred-inj__title', (INJECTOR_SECTIONS().find(([s]) => s === section) || [section, section])[1]),
      h('button.btn.btn--sm', { type: 'button', onclick: () => addRow() }, t('+ Variable'))),
    rows);

  const read = () => {
    const out = {};
    for (const row of rows.children) {
      const [kIn, , vIn] = row.children;
      const key = kIn.value.trim();
      if (key) out[key] = vIn.value;
    }
    return out;
  };
  return { el, read };
}

/** The whole structured editor: field table + injectors; returns { el, read() } */
function typeStructuredEditor(inputs = {}, injectors = {}, onChange = () => {}) {
  const fieldsBox = h('div.cred-fields');
  const requiredSet = new Set(inputs.required || []);
  const rows = [];
  const addField = (f = {}) => {
    const row = fieldRow({ ...f, required: f.required ?? requiredSet.has(f.id) }, onChange);
    rows.push(row);
    fieldsBox.appendChild(row.el);
  };
  for (const f of inputs.fields || []) addField(f);
  if (!(inputs.fields || []).length) addField({ id: '', label: '', type: 'string', secret: true });

  const injBox = h('div.cred-injs');
  const injBlocks = {};
  for (const [section] of INJECTOR_SECTIONS()) {
    const blk = injectorBlock(section, (injectors || {})[section] || {}, onChange);
    injBlocks[section] = blk;
    injBox.appendChild(blk.el);
  }

  const el = h('div.stack',
    h('div',
      h('div.cred-form__sep', t('Fields')),
      h('div.subtle.mb-3', t('The id becomes a Jinja variable name in the injector: letters, digits and underscores, not starting with a digit. Fields marked secret are encrypted and never returned.')),
      fieldsBox,
      h('div.row.mt-3', h('button.btn.btn--sm', { type: 'button', onclick: () => addField() }, t('+ Add field')))),
    h('div', h('div.cred-form__sep', t('Injector')), injBox));

  /** Read and run frontend validation; returns { ok, inputs, injectors, error } */
  const read = () => {
    const fields = [];
    const seen = new Set();
    for (const r of rows) {
      if (!r.el.isConnected) continue;          // already deleted
      const f = r.read();
      if (!f.id) return { ok: false, error: t('Some fields have no id') };
      if (!FIELD_ID_RE.test(f.id)) {
        return { ok: false, error: t('Field id `{p0}` is invalid: only letters, digits and underscores, and it cannot start with a digit', { p0: f.id }) };
      }
      if (seen.has(f.id)) return { ok: false, error: t('Duplicate field id: {p0}', { p0: f.id }) };
      seen.add(f.id);
      if (f.type === 'choice' && !f.choices.length) {
        return { ok: false, error: t('Field {p0} is a choice and needs options', { p0: f.id }) };
      }
      const item = { id: f.id, type: f.type, label: f.label, secret: f.secret };
      if (f.help_text) item.help_text = f.help_text;
      if (f.type === 'choice') item.choices = f.choices;
      fields.push(item);
    }
    // required is decided by each row's "required" checkbox (the backend only sees the id list)
    const required = rows.filter((r) => r.el.isConnected && r.read().required).map((r) => r.read().id);
    const inj = {};
    for (const [section] of INJECTOR_SECTIONS()) {
      const block = injBlocks[section].read();
      if (Object.keys(block).length) inj[section] = block;
    }
    return { ok: true, inputs: { fields, required }, injectors: inj };
  };

  return { el, read };
}

function openTypeForm(type) {
  const editing = Boolean(type);
  const nameInput = h('input.input', { value: type?.name || '', placeholder: 'slack' });
  const displayInput = h('input.input', { value: type?.display || '', placeholder: 'Slack' });
  const kindSelect = h('select.select', {},
    ...['custom', 'api', 'cloud', 'scm', 'ssh', 'vault'].map((k) => {
      const o = h('option', { value: k }, k);
      if ((type?.kind || 'custom') === k) o.selected = true;
      return o;
    }));
  const descInput = h('input.input', { value: type?.description || '' });

  // Structured editor or JSON view, one at a time; both share the same data source
  const editor = typeStructuredEditor(type?.inputs || {}, type?.injectors || {});
  const jsonTa = h('textarea.textarea', {
    style: { minHeight: '220px', display: 'none' },
    spellcheck: 'false',
  });
  let jsonMode = false;

  const toggleBtn = h('button.btn.btn--sm', {
    type: 'button',
    onclick: () => {
      jsonMode = !jsonMode;
      if (jsonMode) {
        const r = editor.read();
        if (r.ok) jsonTa.value = JSON.stringify({ inputs: r.inputs, injectors: r.injectors }, null, 2);
        else { toast(t('Fix the form errors before switching to JSON'), { kind: 'error' }); jsonMode = false; return; }
      }
      editor.el.style.display = jsonMode ? 'none' : '';
      jsonTa.style.display = jsonMode ? '' : 'none';
      toggleBtn.textContent = jsonMode ? t('← Back to form') : t('Edit JSON directly');
    },
  }, t('Edit JSON directly'));

  const form = h('div.cred-form',
    h('label.field',
      h('span.field__label', t('Type name'),
        FieldHint(t('Unique identifier, referenced by the credentials type field in YAML'))),
      nameInput),
    h('label.field', h('span.field__label', t('Label')), displayInput),
    h('label.field', h('span.field__label', t('Category')), kindSelect),
    h('label.field', h('span.field__label', t('Description')), descInput),
    h('div.row', h('div.grow',
      h('div.field__label', t('Fields and injector'),
        FieldHint(t('The injector supports env / extra_vars / file; file paths use {{ clearflight.filename.<key> }}.')))), toggleBtn),
    editor.el,
    jsonTa);

  const submit = async ({ close }) => {
    let inputs; let injectors;
    if (jsonMode) {
      let parsed;
      try {
        parsed = JSON.parse(jsonTa.value);
      } catch (err) {
        toast(t('JSON parse failed: {p0}', { p0: err.message }), { title: t('Save failed'), kind: 'error' });
        return;
      }
      inputs = parsed.inputs || parsed;      // tolerate pasting inputs directly
      injectors = parsed.injectors || {};
    } else {
      const r = editor.read();
      if (!r.ok) { toast(r.error, { title: t('Save failed'), kind: 'error' }); return; }
      inputs = r.inputs;
      injectors = r.injectors;
    }
    try {
      if (editing) {
        await api.updateCredentialType(type.name, { display: displayInput.value.trim(), description: descInput.value.trim(), inputs, injectors });
      } else {
        await api.createCredentialType({
          name: nameInput.value.trim(), kind: kindSelect.value,
          display: displayInput.value.trim(), description: descInput.value.trim(),
          inputs, injectors,
        });
      }
      toast(editing ? t('Updated') : t('Created'), { kind: 'success' });
      close();
      load({ silent: true });
    } catch (err) {
      toast(err.message, { title: t('Save failed'), kind: 'error' });
    }
  };

  ModalForm({
    title: editing ? t('Edit type {p0}', { p0: type.name }) : t('New credential type'),
    body: form,
    confirmLabel: editing ? t('Save') : t('Create'),
    onSubmit: submit,
    width: 'min(760px, 100%)',
  });
}

function openTypeDetail(ty) {
  ModalForm({
    title: t('Credential type · {p0}', { p0: ty.display || ty.name }),
    body: h('div.stack',
      h('div.kv',
        h('span.kv__k', t('Type name')), h('span.kv__v', ty.name),
        h('span.kv__k', t('Category')), h('span.kv__v', ty.kind),
        h('span.kv__k', t('Source')), h('span.kv__v', ty.managed ? t('Built-in (read-only)') : t('Custom')),
        h('span.kv__k', t('Credential count')), h('span.kv__v', String(ty.credential_count))),
      h('div', h('div.field__label', t('Field schema')), CodeBlock(JSON.stringify(ty.inputs, null, 2))),
      h('div', h('div.field__label', t('Injector')), CodeBlock(JSON.stringify(ty.injectors, null, 2)))),
    confirmLabel: t('Close'),
    onSubmit: ({ close }) => close(),
    width: 'min(760px, 100%)',
    showCancel: false,          // read-only: a single "close" is enough
  });
}

/* ---------------------------------------------------------------- actions */

/* UI-P1-3: deletes go through confirmDialog's onConfirm — the button is disabled while the request runs and failures show in the dialog. */

async function askDelete(cred) {
  const ok = await confirmDialog({
    title: t('Delete credential'),
    message: t('Deleting “{p0}” ({p1}) makes workflows that reference it fail preflight.', { p0: cred.name, p1: cred.type_name }),
    confirmLabel: t('Delete'),
    onConfirm: () => api.deleteCredential(cred.name),
  });
  if (!ok) return;
  toast(t('Deleted'), { kind: 'success' });
  load({ silent: true });
}

async function askDeleteType(ty) {
  const ok = await confirmDialog({
    title: t('Delete credential type'),
    message: t('Delete the {p1} credentials using “{p0}” first.', { p0: ty.name, p1: ty.credential_count }),
    confirmLabel: t('Delete'),
    onConfirm: () => api.deleteCredentialType(ty.name),
  });
  if (!ok) return;
  toast(t('Deleted'), { kind: 'success' });
  load({ silent: true });
}

/* ---------------------------------------------------------------- helpers */

function ModalForm({ title, body, confirmLabel, onSubmit, width, showCancel = true }) {
  return Modal({
    title,
    body,
    width,
    actions: [
      // A read-only dialog (e.g. "details") should not show both "cancel" and "close":
      // two buttons doing the same thing make users think there are two steps

      showCancel ? { label: t('Cancel'), onClick: ({ close }) => close() } : null,
      { label: confirmLabel, kind: 'primary', onClick: onSubmit },
    ].filter(Boolean),
  });
}

function option(value, text, current) {
  const el = h('option', { value }, text);
  if (value === current) el.selected = true;
  return el;
}

function select(onchange, ...options) {
  return h('select.select.select--sm', { onchange: (e) => onchange(e.target.value) }, ...options);
}

export { load as reloadCredentials };

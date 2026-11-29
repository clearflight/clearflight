/* Custom module page: modules discovered under modules/ (read-only projection).

   Extension point: drop a *.py into the module directory and the file name becomes the module
   name, callable from a workflow via `module: <name>`; hit refresh here to see it, no service restart.

   System administrators only: this is an inventory of the deployment's own code. A workflow author
   calls a module by name and never needs to know where the file sits, so for everyone else the
   entry is not drawn (the route answers 403 as well) -- see navGroups() in app.js. */

import { api } from '../api.js';
import {
  CodeBlock, EmptyState, ErrorAlert, Modal, PageIntro, Toolbar, toast,
} from '../components.js';
import { h, mount } from '../dom.js';
import { isSystemAdmin } from '../auth.js';
import { state } from '../store.js';
import { t } from '../i18n/index.js';

let root = null;
let items = [];

export function mountModules(el) {
  root = el;
  if (!isSystemAdmin()) {
    mount(root, EmptyState({
      icon: '🧩',
      title: t('System administrator required'),
      desc: t('Modules are the deployment\'s own code: whoever runs this instance drops a file into modules/. Everyone else calls one by name from a workflow, so there is nothing to do here.'),
    }));
    return;
  }
  mount(root, h('div.stack', h('div.skeleton.skeleton--title'), h('div.skeleton.skeleton--block')));
  load();
}

async function load() {
  try {
    const data = await api.modules();
    items = data.items || [];
    state.modules = { items, module_dirs: data.module_dirs || [] };
    paint();
  } catch (err) {
    mount(root, ErrorAlert(err, { onRetry: () => load() }));
  }
}

function paint() {
  /* No "scanned directories" subtitle and no Rescan button. Modules are system-level code that
     whoever maintains the deployment drops into modules/; nothing on this page changes them, and
     the listing already re-scans on its own — the cache is keyed by each file's mtime+size, so a
     new or edited file invalidates it and appears on the next visit. A button nobody needs reads
     as an unfinished chore, and the directory path is deployment detail, not something a reader
     of this page acts on. */
  const toolbar = Toolbar(h('div.grow.subtle', t('{p0} modules', { p0: items.length })));

  if (!items.length) {
    mount(root,
      h('div.page-head',
        h('div',
          h('div.page-head__title', h('h2', t('Custom modules'))),
          PageIntro({
            desc: t('A single-file script under modules/ is a custom module; the filename is the name'),
            details: t('Modules are extension actions: drop a *.py (or *.sh) into the module directory; the filename is the module name,') +
              t('then call it with `module: <name>` in a workflow; both backends support it.'),
          }))),
      toolbar,
      EmptyState({
        icon: '🧩',
        title: t('No custom modules found'),
        desc: t('Drop a *.py file into the module directory (modules/ by default) and reload.'),
      }));
    return;
  }

  mount(root,
    h('div.page-head',
      h('div',
        h('div.page-head__title', h('h2', t('Custom modules'))),
        PageIntro({
          desc: t('Drop a *.py into the module directory and call it as module: <filename> in a workflow'),
          details: t('The module name is the filename without its extension. Parameters come from the workflow\'s args, and the return value becomes step output for downstream steps. A new or edited file appears here on the next visit — no restart.'),
        }))),
    toolbar,
    h('div.card-grid', ...items.map(card)));
}

function card(m) {
  return h('div.card',
    h('div.card__head',
      h('div',
        h('div.card__title', h('span.mono', m.name)),
        h('div.card__sub', m.short_description || t('(no short_description)'))),
      h('div.row.row--wrap',
        h('span.chip', m.kind),
        m.has_docs ? h('span.chip.chip--env', t('Documented')) : h('span.chip', t('Undocumented')),
        m.syntax_ok ? null : h('span.chip', t('Syntax error')),
        h('button.btn.btn--sm', { onclick: () => openDetail(m.name) }, t('Details')))),
    h('div.card__body',
      h('div.row.row--wrap.subtle',
        h('span.mono', m.relative_path || m.path),
        h('span.grow'),
        m.interpreter ? h('span.subtle', m.interpreter) : null)));
}

async function openDetail(name) {
  let detail;
  try {
    detail = await api.module(name);
  } catch (err) {
    toast(err.message, { title: t('Failed to load'), kind: 'error' });
    return;
  }
  const doc = detail.documentation || {};
  const options = doc.options || {};

  const optRows = Object.entries(options).map(([key, opt]) => {
    opt = opt || {};
    const req = opt.required ? t('Required') : t('Default {p0}', { p0: JSON.stringify(opt.default ?? null) });
    const desc = Array.isArray(opt.description) ? opt.description.join(' ') : (opt.description || '');
    return h('div.card.card__body', { style: { padding: '10px 14px' } },
      h('div.row.row--wrap',
        h('span.mono', key),
        h('span.chip', opt.type || 'str'),
        h('span.subtle', req),
        opt.choices ? h('span.chip', `choices: ${opt.choices.join(' / ')}`) : null),
      desc ? h('div.subtle.mt-2', desc) : null);
  });

  Modal({
    title: h('span.mono', detail.name),
    width: '760px',
    body: h('div.stack--lg',
      h('div.subtle', detail.short_description || ''),
      h('div.row.row--wrap',
        h('span.chip', detail.kind),
        h('span.chip', detail.relative_path || detail.path),
        detail.interpreter ? h('span.chip', detail.interpreter) : null),
      optRows.length
        ? h('div', h('div.field__label', t('Parameters')), h('div.stack--sm', ...optRows))
        : h('div.subtle', t('(no options declared in DOCUMENTATION)')),
      detail.examples
        ? h('div', h('div.field__label', t('Usage example')), CodeBlock(detail.examples.trim()))
        : null,
      detail.source
        ? h('div',
          h('div.field__label', detail.source_truncated ? t('Source (truncated)') : t('Source code')),
          CodeBlock(detail.source))
        : null),
    actions: [{ label: t('Close'), onClick: ({ close }) => close() }],
  });
}

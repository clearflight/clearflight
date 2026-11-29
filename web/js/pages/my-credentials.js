/* My credentials: the tokens that belong to me, not to the application.

   A Jenkins or Jira token is issued to a person and expires with that person's access. It is
   kept here, resolved only for a run I start (or a schedule I own), and never shown to another
   member or to an administrator. The page says so plainly, because "my token is in the same
   list as the team's" is the misunderstanding that makes people paste a shared secret here. */

import { api } from '../api.js';
import { ErrorAlert, EmptyState, PageIntro, TimeText, confirmDialog, toast } from '../components.js';
import { openCredentialForm } from '../credential-form.js';
import { h, mount, renderList } from '../dom.js';
import { t } from '../i18n/index.js';

let root = null;

export function mountMyCredentials(el) {
  root = el;
  load();
}

export function unmountMyCredentials() {
  root = null;
}

function badness(c) {
  if (!c.expires_at) return '';
  if (c.expired) return 'failed';
  const days = Math.ceil((new Date(`${c.expires_at}T00:00:00`) - Date.now()) / 86400000);
  return days <= 7 ? 'warn' : '';
}

async function load() {
  if (!root) return;
  mount(root, h('div.subtle', t('Loading…')));
  try {
    const [types, rows] = await Promise.all([api.credentialTypes(), api.myCredentials()]);
    paint(types || [], rows || []);
  } catch (err) {
    mount(root, ErrorAlert(err, { onRetry: load }));
  }
}

function paint(types, rows) {
  // One row per type: this map is what lets the form say "saving replaces it" before the
  // person types a new token over an old one.
  const existingByType = Object.fromEntries(rows.map((c) => [c.type_name, c]));
  const head = h('div.page-head',
    h('div',
      h('div.page-head__title', h('h2', t('My credentials'))),
      PageIntro({
        desc: t('Your own Jenkins, Jira or registry tokens. Only runs you start can use them, and nobody else can read them.'),
        details: t('Each credential is named after its type, so a workflow can declare user_credentials: [api] once and it works for every member. If the token is missing or expired, the run stops before its first step and says which one — it does not fall back to the application\'s service account.'),
      })));

  const toolbar = h('div.toolbar',
    h('div.toolbar__spacer'),
    h('button.btn.btn--sm', { onclick: load }, t('Refresh')),
    h('button.btn.btn--primary.btn--sm', {
      onclick: () => openCredentialForm({
        types,
        withExpiry: true,
        lockName: true,
        existingByType,
        hint: t('This token belongs to you: it follows your account, not this application.'),
        save: (payload) => api.createMyCredential(payload),
        onSaved: load,
      }),
    }, t('+ New credential')));

  const list = h('div.cred-list');
  if (!rows.length) {
    list.appendChild(EmptyState({
      icon: '🔑',
      title: t('No personal credentials yet'),
      desc: t('Add a token here when a workflow asks for one with user_credentials.'),
      action: h('button.btn.btn--primary', {
        onclick: () => openCredentialForm({
          types,
          withExpiry: true,
          lockName: true,
          existingByType,
          save: (payload) => api.createMyCredential(payload),
          onSaved: load,
        }),
      }, t('+ New credential')),
    }));
  } else {
    renderList(list, rows, {
      key: (c) => c.id,
      create: (c) => row(c, types, existingByType),
      update: (node, c) => {
        const fresh = row(c, types, existingByType);
        node.replaceWith(fresh);
        return fresh;
      },
    });
  }

  mount(root, head, toolbar, list);
}

function row(c, types, existingByType) {
  const tone = badness(c);
  const type = c.type || types.find((ty) => ty.name === c.type_name) || null;
  const fieldCount = (type?.inputs?.fields || []).filter((f) => f.secret).length;
  // The name is the type, so the human label comes from the type's display name and the
  // technical name is the chip -- printing both would say "api api".
  const label = type?.display || c.name;
  return h('div.cred-item', { dataset: { key: c.id } },
    h('div.cred-item__main',
      h('div.cred-item__title',
        h('span', label),
        label !== c.type_name ? h('span.chip', c.type_name) : null,
        c.expires_at
          ? h('span.badge', {
            class: `badge badge--${tone === 'failed' ? 'failed' : (tone === 'warn' ? 'manual' : 'neutral')}`,
            title: t('Expiry is a reminder; the token itself is issued and revoked outside ClearFlight'),
          }, c.expired
            ? t('Expired {p0}', { p0: c.expires_at })
            : t('Expires {p0}', { p0: c.expires_at }))
          : h('span.badge.badge--neutral', t('No expiry')),
        c.encrypted && fieldCount
          ? h('span.badge.badge--success', t('Encrypted'))
          : null),
      h('div.cred-item__meta',
        c.description || '—',
        c.last_used_at
          ? h('span', t('Last used'), ' ', TimeText(c.last_used_at))
          : h('span', t('Never used'))),
      c.expired
        ? h('div.field__error', { style: { fontSize: '12px' } },
          t('A run that declares this credential will refuse to start until you update it.'))
        : null),
    h('div.cred-item__side',
      h('button.btn.btn--sm', {
        onclick: () => openCredentialForm({
          cred: c,
          types,
          withExpiry: true,
          lockName: true,
          existingByType,
          save: (payload) => api.updateMyCredential(c.name, payload),
          onSaved: load,
        }),
      }, t('Edit')),
      h('button.btn.btn--sm.btn--danger', { onclick: () => askDelete(c) }, t('Delete'))));
}

async function askDelete(c) {
  const ok = await confirmDialog({
    title: t('Delete my credential'),
    message: t('Deleting “{p0}” means runs that declare it will stop at preflight until you add it again.', { p0: c.name }),
    confirmLabel: t('Delete'),
    onConfirm: () => api.deleteMyCredential(c.name),
  });
  if (!ok) return;
  toast(t('Deleted'), { kind: 'success' });
  load();
}

/* Accounts: every login on this instance -- create, reset password, disable, delete.

Why this page exists: those operations used to live in a command line tool. When it was removed
(2.2.0), "an account created by a mistake" and "a colleague forgot their password and nobody can
reset it" became unfixable from the product -- the test report hit exactly that, with test
accounts left behind on the instance. They are back here, as UI, for **system administrators
only**: an account row reaches across applications, and resetting a password means choosing a
value someone else will use.

Not to be confused with "Members" (#/users), which manages "who belongs to *this* application
and with which role". An account can exist without belonging to the application you are looking
at -- that is what this page is for.
*/
import { api } from '../api.js';
import { authState, isSystemAdmin, personName } from '../auth.js';
import {
  EmptyState, ErrorAlert, Modal, PageIntro, StatCard, StatusBadge, TimeText,
  confirmDialog, toast,
  FieldHint,
} from '../components.js';
import { h, mount, renderList } from '../dom.js';
import { t } from '../i18n/index.js';
import { state } from '../store.js';

let root = null;
let accounts = [];
let apps = [];

const pw = () => `Af-${Math.random().toString(36).slice(2, 8)}${Math.floor(Math.random() * 90 + 10)}`;

export function mountAccounts(el) {
  root = el;
  if (!isSystemAdmin()) {
    mount(root, EmptyState({
      icon: 'lock',
      title: t('System administrator access required'),
      desc: t('Accounts, password resets and deletions are platform-level operations. Ask a system administrator.'),
    }));
    return;
  }
  load();
}

export function unmountAccounts() {
  root = null;
}

async function load({ silent = false } = {}) {
  try {
    const [users, applications] = await Promise.all([api.users({ withApps: true }), api.applications()]);
    accounts = users || [];
    apps = applications || [];
    paint();
  } catch (err) {
    if (!silent) toast(err.message, { title: t('Failed to load accounts'), kind: 'error' });
    if (root) mount(root, ErrorAlert(err, { onRetry: () => load() }));
  }
}

function appLabel(id) {
  const app = apps.find((a) => a.id === id);
  return app ? (app.name && app.name !== id ? `${app.name}（${id}）` : id) : id;
}

function paint() {
  if (!root) return;
  const me = authState.user || {};
  const disabled = accounts.filter((u) => u.disabled).length;
  const admins = accounts.filter((u) => u.is_system_admin).length;

  const head = h('div.page-head',
    h('div',
      h('div.page-head__title', h('h2', t('Accounts'))),
      PageIntro({
        desc: t('Every login on this instance: create accounts, reset passwords, disable or delete.'),
        details: t('For the cases nothing else covers: an account created by mistake, a forgotten password, someone who must lose access now. Membership and roles live on the Members page.'),
      })),
    h('div.page-head__actions',
      h('button.btn.btn--primary', { onclick: openCreate }, t('+ New account'))));

  const stats = h('div.stats',
    // UI-15: the card label used to repeat the page title ("Accounts" under a page called Accounts)
    StatCard({ label: t('Total accounts'), value: accounts.length }),
    StatCard({ label: t('Enabled'), value: accounts.length - disabled, tone: 'success' }),
    StatCard({ label: t('Disabled'), value: disabled, tone: disabled ? 'failed' : undefined }),
    StatCard({ label: t('System administrators'), value: admins }));

  const table = h('div.table-wrap.table-wrap--list', { dataset: { fill: '1' } },
    h('table.table.user-table.table--sticky-actions',
      h('thead', h('tr',
        h('th', t('Account')),
        h('th', { style: { width: '220px' } }, t('Applications')),
        h('th', { style: { width: '90px' } }, t('Status')),
        h('th', { style: { width: '130px' } }, t('Last sign-in')),
        // No fixed width: four buttons in Chinese need the room, and a fixed 300px made them
        // wrap out of the row. nowrap + the container's horizontal scroll handles narrow screens.
        h('th', t('Actions')))),
      (() => {
        const tbody = h('tbody');
        renderList(tbody, accounts, {
          key: (u) => u.id,
          create: (u) => row(u, me),
          update: (node, u) => node.replaceWith(row(u, me)),
        });
        return tbody;
      })()));

  mount(root, head, stats,
    accounts.length ? table : EmptyState({
      icon: 'users',
      title: t('No accounts yet'),
      desc: t('People can sign themselves up on the login page, or you can create an account here.'),
    }));
}

function row(u, me) {
  const isSelf = me.id && u.id === me.id;

  const act = (label, onclick, opts = {}) => h('button.btn.btn--sm', {
    ...opts, onclick, title: opts.title || label, disabled: opts.disabled || false,
  }, label);

  const actions = [
    { label: t('Reset password'), run: () => openReset(u) },
    {
      label: u.disabled ? t('Enable') : t('Disable'),
      run: () => setDisabled(u, !u.disabled),
      disabled: isSelf,
      why: isSelf ? t('You cannot disable your own account') : '',
    },
    {
      label: u.is_system_admin ? t('Revoke admin') : t('Make admin'),
      run: () => setAdmin(u, !u.is_system_admin),
      disabled: isSelf || u.disabled,
      why: isSelf ? t('You cannot demote yourself; ask another system administrator') : '',
    },
    {
      label: t('Delete'),
      run: () => askDelete(u, false),
      cls: 'btn.btn--sm.btn--danger',
      disabled: isSelf,
      why: isSelf ? t('You cannot delete your own account') : '',
    },
  ];

  return h('tr', { 'data-key': u.id },
    h('td',
      h('div.row',
        h('span.user-chip__avatar', personName(u).slice(0, 1).toUpperCase()),
        h('div',
          h('div.strong',
            personName(u),
            isSelf ? h('span.chip', { style: { marginLeft: '8px' } }, t('You')) : null,
            u.is_system_admin ? h('span.chip.chip--accent', { style: { marginLeft: '8px' } },
              t('System admin')) : null),
          h('div.mono', u.username)))),
    h('td', appChips(u)),
    h('td', u.disabled
      ? StatusBadge('canceled', { text: t('Disabled') })
      : StatusBadge('success', { text: t('Healthy') })),
    h('td', u.last_login_at ? TimeText(u.last_login_at) : h('span.subtle', '—')),
    h('td', { style: { whiteSpace: 'nowrap' } },
      h('div.row.acts', { style: { gap: '6px', alignItems: 'center' } },
        ...actions.map((a) => act(a.label, a.run, { disabled: a.disabled, title: a.why || a.label, class: a.cls }))),
      // UI-03: on a phone the four buttons sit ~350px to the right of the visible area. One
      // "actions" button in a sticky last column replaces them; the sheet lists the same four.
      h('button.btn.btn--sm.acts-more', {
        type: 'button',
        title: t('Account actions'),
        onclick: () => openActions(u, isSelf, actions),
      }, '⋯')));
}

/**
 * Application chips on one line (UI-18).
 *
 * Cells with two or three chips wrapped to a second line, so row heights were 48 / 66 / 86 and
 * the status badges bounced up and down. Show the first two, fold the rest into "+N" with every
 * entry in its tooltip: the column keeps one height and nothing becomes unreachable.
 */
function appChips(u) {
  const list = u.apps || [];
  if (!list.length) return h('span.subtle', t('No application'));
  // Name only in the chip: the id is 6-15 digits and made every chip overflow its cell.
  // The tooltip still carries name · id · role.
  const label = (a) => `${appLabel(a.id)} · ${a.role}`;
  const shown = list.slice(0, 2);
  const rest = list.length - shown.length;
  return h('div.row.app-chips',
    ...shown.map((a) => h('span.chip.app-chip', { title: label(a) }, appName(a.id))),
    rest > 0
      ? h('span.chip.app-chip', { title: list.slice(2).map(label).join('\n') }, `+${rest}`)
      : null);
}

/** Application display name without the id (the chip tooltip has both). */
function appName(id) {
  const app = apps.find((a) => a.id === id);
  return (app && app.name) || id;
}

/** The four account actions as a sheet, for narrow screens. */
function openActions(u, isSelf, actions) {
  let sheet = null;
  const sheet_ = Modal({
    title: t('Account actions · {p0}', { p0: personName(u) }),
    body: h('div.stack--sm',
      ...actions.map((a) => h('button', {
        // A sheet row, not a pill: the four actions read as a list, danger last
        class: `sheet-action${a.cls && a.cls.includes('danger') ? ' sheet-action--danger' : ''}`,
        disabled: a.disabled,
        title: a.why || '',
        onclick: () => {
          // Close first: every action opens its own dialog or toast on top
          if (sheet) sheet.close();
          a.run();
        },
      }, a.label))),
    actions: [{ label: t('Cancel'), onClick: ({ close }) => close() }],
  });
  sheet = sheet_;
}

/* ---------------------------------------------------------------- create */

function openCreate() {
  const username = h('input.input', { placeholder: 'alice', autocomplete: 'off' });
  const display = h('input.input', { placeholder: t('Alice (optional)') });
  const password = h('input.input', { type: 'text', value: pw() });
  const app = h('select.select',
    ...apps.map((a) => h('option', {
      value: a.id, selected: a.id === state.applicationId,
    }, appLabel(a.id))));
  const role = h('select.select',
    h('option', { value: 'developer' }, t('Developer')),
    h('option', { value: 'admin' }, t('Admin')));
  const err = h('div.field__error');
  const dice = h('button.btn.btn--sm', {
    type: 'button',
    onclick: () => { password.value = pw(); },
  }, t('Generate'));

  Modal({
    title: t('New account'),
    width: 'min(560px, 100%)',
    body: h('div.stack',
      h('label.field',
        h('span.field__label', t('Username'),
          FieldHint(t('2-32 characters: letters, digits, dot, underscore, hyphen. Letters are stored in lowercase.'))),
        username),
      h('label.field', h('span.field__label', t('Display name (optional)')), display),
      h('label.field',
        h('span.field__label', t('Initial password'),
          FieldHint(t('Shown only here — hand it over out of band. The user can change it after signing in.'))),
        h('div.row', { style: { gap: '8px' } }, password, dice)),
      h('div.row', { style: { gap: '10px' } },
        h('label.field.grow',
          h('span.field__label', t('Join application'),
            FieldHint(t('An account that belongs to no application can sign in but sees nothing.'))),
          app),
        h('label.field.grow', h('span.field__label', t('Role')), role)),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Create'), kind: 'primary',
        onClick: async ({ close }) => {
          try {
            await api.createUser({
              username: username.value.trim(),
              password: password.value,
              display_name: display.value.trim(),
              application_id: app.value,
              role: role.value,
            });
            close();
            const created = username.value.trim();
            if (!(authState.user || {}).id) {
              // Zero-config instance: the moment the first account exists, anonymous access
              // ends. Say so, instead of letting the next request 401 into the login page
              // with no explanation.
              Modal({
                title: t('Account created'),
                body: h('div.stack',
                  h('div', t('{p0} can sign in now. This instance requires signing in from here on.',
                    { p0: created })),
                  h('div.field__hint', t('Hand over the password first — it is not shown again.'))),
                actions: [{ label: t('Go to sign-in'), kind: 'primary',
                  onClick: () => location.reload() }],
              });
              return;
            }
            toast(t('Account {p0} created', { p0: created }), {
              title: t('Remember the password'), kind: 'success',
            });
            await load({ silent: true });
          } catch (ex) {
            err.textContent = ex.message;
          }
        },
      },
    ],
  });
}

/* ---------------------------------------------------------------- password / disable */

function openReset(u) {
  const password = h('input.input', { type: 'text', value: pw() });
  const err = h('div.field__error');

  Modal({
    title: t('Reset password · {p0}', { p0: u.username }),
    body: h('div.stack',
      h('div.subtle', t('All of this account\'s sessions are signed out immediately.')),
      h('label.field',
        h('span.field__label', t('New password'),
          FieldHint(t('At least 8 characters, not all digits, no username inside.'))),
        password),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Reset'), kind: 'primary',
        onClick: async ({ close }) => {
          try {
            await api.updateUser(u.id, { password: password.value });
            toast(t('Password reset for {p0}', { p0: u.username }), { kind: 'success' });
            close();
            await load({ silent: true });
          } catch (ex) {
            err.textContent = ex.message;
          }
        },
      },
    ],
  });
}

async function setDisabled(u, disabled) {
  const ok = await confirmDialog({
    title: disabled ? t('Disable {p0}?', { p0: u.username }) : t('Enable {p0}?', { p0: u.username }),
    message: disabled
      ? t('They are signed out at once and cannot sign in again until re-enabled. Their data stays.')
      : t('They can sign in again with their existing password.'),
    confirmLabel: disabled ? t('Disable') : t('Enable'),
  });
  if (!ok) return;
  try {
    await api.updateUser(u.id, { disabled });
    toast(disabled ? t('{p0} disabled', { p0: u.username }) : t('{p0} enabled', { p0: u.username }),
      { kind: 'success' });
    await load({ silent: true });
  } catch (ex) {
    toast(ex.message, { title: t('Action failed'), kind: 'error' });
  }
}

async function setAdmin(u, enabled) {
  try {
    await api.setSystemAdmin(u.id, enabled);
    toast(enabled ? t('Now a system administrator') : t('System administrator revoked'),
      { kind: 'success' });
    await load({ silent: true });
  } catch (ex) {
    toast(ex.message, { title: t('Action failed'), kind: 'error' });
  }
}

/* ---------------------------------------------------------------- delete */

/** Two steps on purpose: the backend refuses (409) when this is the only administrator of some
 *  application, and the second dialog spells out what that means instead of failing silently. */
async function askDelete(u, force) {
  const ok = await confirmDialog({
    title: force ? t('Delete {p0} anyway?', { p0: u.username }) : t('Delete {p0}?', { p0: u.username }),
    message: force
      ? t('This account is the only administrator of an application: after deletion nobody can manage that application until another administrator is added. Runs, logs and releases are kept.')
      : t('The account, its sessions and its memberships are deleted. Runs, logs and releases are kept. This cannot be undone.'),
    confirmLabel: force ? t('Delete anyway') : t('Delete'),
  });
  if (!ok) return;
  try {
    await api.deleteUser(u.id, force);
    toast(t('Account {p0} deleted', { p0: u.username }), { kind: 'success' });
    await load({ silent: true });
  } catch (ex) {
    if (ex.status === 409 && !force) {
      await askDelete(u, true);   // the guard spoke; ask again with the consequence spelled out
      return;
    }
    toast(ex.message, { title: t('Delete failed'), kind: 'error' });
  }
}

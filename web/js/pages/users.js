/* Application members: who is in the current application and with which role.

**Roles do not hang off the person, they hang off the "person belongs to this application" relation.** So this page
always belongs to one application (switch in the top-right corner) rather than being a global user list: the same person
can be admin in A, just a developer in B, and absent in C.

Only this application's admin can add people / change roles / remove members; developers can see the roster (knowing
who your colleagues are is no secret) but the action buttons are not drawn — the backend returns 403 anyway. */
import { api } from '../api.js';
import { appRole, authState, isAdmin, isOperator, personName } from '../auth.js';
import {
  EmptyState, ErrorAlert, Modal, PageIntro, StatCard, StatusBadge, TimeText,
  confirmDialog, toast,
  FieldHint,
} from '../components.js';
import { h, mount } from '../dom.js';
import { t } from '../i18n/index.js';
import { on, state } from '../store.js';

let root = null;
let members = [];
let roleDefs = [];    // this application's role definitions (built-in + custom)
let offApp = null;

const ROLE_LABEL = () => ({ admin: t('Admin'), developer: t('Developer') });

/* Built-in roles are seeded rows with English display names and descriptions (from
   clearflight/repositories/roles.py). They are data -- an admin cannot rename them -- so the only place that
   can show them in the reader's language is here. Custom roles keep whatever the admin typed:
   translating user-entered text would be guessing. */
const BUILTIN_ROLE = () => ({
  admin: {
    display: t('Administrator'),
    desc: t('Manage application members and clean up data; can approve any approval gate'),
  },
  developer: {
    display: t('Developer'),
    desc: t('Day-to-day work: release, run, edit components and credentials'),
  },
});

function roleText(r) {
  const builtin = r.builtin ? BUILTIN_ROLE()[r.name] : null;
  return {
    display: (builtin && builtin.display) || r.display || r.name,
    desc: (builtin && builtin.desc) || r.description || '',
  };
}

export function mountUsers(el) {
  root = el;
  // The roster is admin-only too (backend also 403): a developer sees an explanation rather
  // than an empty table — an empty table would suggest "this application has no members".
  if (!isAdmin()) {
    mount(root, EmptyState({
      icon: 'lock',
      title: t('Administrator access required'),
      desc: t('Only administrators of this application can view and manage its member list and roles.'),
    }));
    return;
  }
  load();
  // Switching applications swaps the whole roster, so it must be re-fetched
  offApp = on('applicationId', () => load());
}

export function unmountUsers() {
  if (offApp) offApp();
  offApp = null;
  root = null;
}

function currentApp() {
  return (state.applications || []).find((a) => a.id === state.applicationId) || null;
}

async function load({ silent = false } = {}) {
  try {
    const [m, r] = await Promise.all([
      api.members(state.applicationId),
      api.roles(state.applicationId),
    ]);
    members = m;
    roleDefs = r || [];
    paint();
  } catch (err) {
    if (!silent) toast(err.message, { title: t('Failed to load members'), kind: 'error' });
    if (root) mount(root, ErrorAlert(err, { onRetry: () => load() }));
  }
}

function paint() {
  if (!root) return;
  const app = currentApp();
  const appName = app ? app.name : state.applicationId;
  const admin = isAdmin();
  const admins = members.filter((m) => m.role === 'admin').length;
  const me = authState.user || {};

  const head = h('div.page-head',
    h('div',
      h('div.page-head__title',
        h('h2', t('Members')),
        h('span.chip', { style: { marginLeft: '10px' } },
          // Do not repeat the name when it equals the id (default)
          appName === state.applicationId ? appName : `${appName}（${state.applicationId}）`)),
      PageIntro({
        desc: t('Roles belong to an application: the same person can hold different roles in different applications. Administrators can add members, change roles, and remove members.'),
        details: t('You can only add existing accounts. People sign up themselves, or a system administrator creates the account under Accounts. Passwords are never set here.'),
      })),
    admin
      ? h('div.page-head__actions',
        h('button.btn.btn--primary', { onclick: () => openAdd() }, t('+ Add member')))
      : null);

  const stats = h('div.stats',
    StatCard({ label: t('Total members'), value: members.length }),
    StatCard({ label: t('Admin'), value: admins, tone: 'success' }),
    StatCard({ label: t('Developer'), value: members.length - admins }),
    // UI-12: a role is a label, not a quantity -- render it as the same tag the table uses, so the
    // card and the row for "me" cannot disagree visually.
    StatCard({
      label: t('My role'),
      badge: h('span.role-tag', { class: `role-tag${appRole() === 'admin' ? ' role-tag--admin' : ''}` },
        ROLE_LABEL()[appRole()] || t('Not a member')),
    }));

  if (!members.length) {
    mount(root, head, stats,
      h('div.card', h('div.card__body', EmptyState({
        icon: 'users',
        title: t('This application has no members yet'),
        desc: t('Click "Add member" to bring in a registered colleague and pick administrator or developer.'),
      }))));
    return;
  }

  const table = h('div.table-wrap.table-wrap--list', { dataset: { fill: '1' } },
    h('table.table.user-table',
      h('thead', h('tr',
        h('th', t('Members')),
        h('th', { style: { width: '140px' } }, t('Role')),
        h('th', { style: { width: '90px' } }, t('Status')),
        h('th', { style: { width: '130px' } }, t('Last sign-in')),
        admin ? h('th', { style: { width: '110px' } }, t('Actions')) : null)),
      h('tbody', ...members.map((m) => row(m, me, admin)))));

  mount(root, head, stats, table, rolesCard());
}

/* "Who is a system administrator" used to live here. It now sits on the Accounts page (#/accounts),
   next to create / reset password / delete: those are the same kind of platform-level operation,
   and keeping them in two places meant two places to keep in sync. */

function row(m, me, admin) {
  const isSelf = me.id && m.user_id === me.id;
  const roles = ROLE_LABEL();

  // One person can hold several roles at once (developer + qa), so this is no longer a single dropdown:
  // the primary role is emphasised with role-tag, custom roles follow, editing goes through a modal.
  const held = (m.roles && m.roles.length) ? m.roles : [m.role];
  const roleCell = h('div.row.row--wrap',
    ...held.map((name) => {
      const def = roleDefs.find((x) => x.name === name);
      const label = roles[name] || (def && def.display) || name;
      return h('span.role-tag',
        { class: `role-tag${name === 'admin' ? ' role-tag--admin' : ''}` }, label);
    }),
    admin
      ? h('button.btn.btn--sm.btn--icon', {
        title: t('Edit roles'),
        'aria-label': t('Edit roles'),
        onclick: () => openRoleEditor(m),
      }, '✎')
      : null);

  return h('tr',
    h('td',
      h('div.row',
        h('span.user-chip__avatar',
          personName(m).slice(0, 1).toUpperCase()),
        h('div',
          h('div.strong',
            personName(m),
            isSelf ? h('span.chip', { style: { marginLeft: '8px' } }, t('You')) : null),
          h('div.mono', m.username)))),
    h('td', roleCell),
    h('td', m.disabled
      ? StatusBadge('canceled', { text: t('Disabled') })
      : StatusBadge('success', { text: t('Healthy') })),
    h('td', m.last_login_at ? TimeText(m.last_login_at) : h('span.subtle', '—')),
    admin
      ? h('td',
        h('button.btn.btn--sm.btn--danger', {
          disabled: isSelf,
          title: isSelf ? t('You cannot remove yourself') : t('Remove from this application'),
          onclick: () => askRemove(m),
        }, t('Remove')))
      : null);
}

/* ---------------------------------------------------------------- roles */

/** Edit someone's roles: primary role single-select + custom roles multi-select.
 *
 * The primary role is only admin / developer (it decides management rights); custom roles (qa etc.) are merely
 * "business qualifications". Merged into one modal because an admin thinks "what can this person do",
 * not "first change the role, then the extra roles".
 */
function openRoleEditor(m) {
  const primary = m.role === 'admin' ? 'admin' : 'developer';
  const sel = h('select.select', { 'aria-label': t('Primary role') },
    h('option', { value: 'developer', selected: primary === 'developer' }, t('Developer')),
    h('option', { value: 'admin', selected: primary === 'admin' }, t('Admin')));

  const custom = roleDefs.filter((r) => !r.builtin);
  const held = new Set(m.roles || [primary]);
  const picks = custom.map((r) => {
    const el = h('input', { type: 'checkbox', checked: held.has(r.name) });
    const row = h('label.row', { style: { gap: '8px', alignItems: 'center', padding: '5px 0' } },
      el,
      h('span', roleText(r).display),
      h('span.mono.subtle', { style: { fontSize: '12px' } }, r.name));
    return { name: r.name, el, row };
  });

  const err = h('div.field__error');

  Modal({
    title: t('Edit roles for {p0}', { p0: m.username }),
    width: 'min(520px, 100%)',
    body: h('div.stack',
      h('label.field',
        h('span.field__label', t('Primary role'),
          FieldHint(t('Admins manage members and data; developers do day-to-day work. Admins can always approve any gate.'))),
        sel),
      h('div.field', h('span.field__label', t('Additional roles')),
        picks.length
          ? h('div', ...picks.map((p) => p.row))
          : h('div.field__hint', t('No custom roles yet — create one in “Roles” below'))),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Save'), kind: 'primary',
        onClick: async ({ close }) => {
          const roles = [sel.value,
            ...picks.filter((p) => p.el.checked).map((p) => p.name)];
          try {
            await api.setMemberRoles(state.applicationId, m.user_id, roles);
            toast(t('Roles updated for {p0}', { p0: m.username }), { kind: 'success' });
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

/** Role list + create / delete. Built-in roles are read-only. */
function rolesCard() {
  const admin = isAdmin();
  const rows = roleDefs.map((r) => h('div.role-row',
    h('div.row.row--wrap', { style: { gap: '8px', alignItems: 'center' } },
      h('span.strong', roleText(r).display),
      h('span.mono.subtle', { style: { fontSize: '12px' } }, r.name),
      r.builtin ? h('span.chip', t('Built-in')) : null,
      r.holders ? h('span.chip', t('{p0}', { p0: r.holders })) : null),
    h('div.subtle', { style: { fontSize: '12.5px' } }, roleText(r).desc),
    admin && !r.builtin
      ? h('button.btn.btn--sm.btn--danger', {
        onclick: () => askDeleteRole(r),
      }, t('Delete'))
      : null));

  // The members table and this card used to sit flush against each other (gap 0), so the two table
  // headers read as one long card with a stray title in the middle.
  return h('div.card.mt-4',
    h('div.card__head',
      h('div',
        h('div.card__title', t('Role')),
        h('div.card__sub',
          t('A step can declare roles; only people holding one of them can approve that gate'))),
      admin
        ? h('button.btn.btn--sm', { onclick: () => openRoleForm() }, t('+ New role'))
        : null),
    h('div.card__body',
      rows.length ? h('div.stack--sm', ...rows) : h('div.subtle', t('No roles yet'))));
}

function openRoleForm() {
  const name = h('input.input', { placeholder: 'qa' });
  const display = h('input.input', { placeholder: t('QA') });
  const desc = h('input.input', { placeholder: t('Who can approve the UAT gate (optional)') });
  const err = h('div.field__error');

  Modal({
    title: t('New role'),
    body: h('div.stack',
      h('label.field',
        h('span.field__label', t('Role name'),
          FieldHint(t('Starts with a lowercase letter; may contain digits / _ / -. In workflows write roles: [this-name]'))),
        name),
      h('label.field', h('span.field__label', t('Display name')), display),
      h('label.field', h('span.field__label', t('Description (optional)')), desc),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Create'), kind: 'primary',
        onClick: async ({ close }) => {
          try {
            await api.createRole(state.applicationId, {
              name: name.value.trim(),
              display: display.value.trim(),
              description: desc.value.trim(),
            });
            toast(t('Role created'), { kind: 'success' });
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

async function askDeleteRole(r) {
  const ok = await confirmDialog({
    title: t('Delete role {p0}?', { p0: r.display || r.name }),
    message: t('After deletion, steps declaring roles: [{p0}] will have nobody who can approve them. Make sure no workflow depends on it.',
      { p0: r.name }),
    confirmLabel: t('Delete'),
  });
  if (!ok) return;
  try {
    await api.deleteRole(state.applicationId, r.name);
    toast(t('Role deleted'), { kind: 'success' });
    await load({ silent: true });
  } catch (ex) {
    toast(ex.message, { title: t('Delete failed'), kind: 'error' });
  }
}

function askRemove(m) {
  Modal({
    title: t('Remove member'),
    body: h('div.stack',
      h('div', t('Remove "{p0}" from application {p1}?', { p0: m.username, p1: state.applicationId })),
      h('div.field__hint',
        t('They lose access to everything in this application immediately; the account itself stays and can be added back.'))),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Remove'), kind: 'primary',
        onClick: async ({ close }) => {
          try {
            await api.removeMember(state.applicationId, m.user_id);
            toast(t('Removed {p0} from the application', { p0: m.username }), { kind: 'success' });
            close();
            await load({ silent: true });
          } catch (ex) {
            toast(ex.message, { title: t('Remove failed'), kind: 'error' });
          }
        },
      },
    ],
  });
}

/* Add members: only **already registered** users can be picked. The list comes from /users (global directory);
   people already in this application are hidden — adding twice also returns 409, but filtering up front is simpler. */
function openAdd() {
  const err = h('div.field__error');
  const nameInput = h('input.input', {
    list: 'clearflight-user-directory',
    placeholder: t('Username (registered users only)'),
    autocomplete: 'off',
  });
  const list = h('datalist', { id: 'clearflight-user-directory' });
  const role = h('select.select',
    h('option', { value: 'developer' }, t('Developer')),
    h('option', { value: 'admin' }, t('Admin')));

  Modal({
    title: t('Add member · {p0}', { p0: state.applicationId }),
    body: h('div.stack',
      h('label.field',
        h('span.field__label', t('Username'),
          FieldHint(t('Only registered users who are not members yet are listed. No account yet? Ask them to sign up on the login page.'))),
        nameInput,
        list),
      h('label.field',
        h('span.field__label', t('Role'),
          FieldHint(t('Administrators manage members, cleanup and run deletion. Developers can see everything and run day-to-day releases.'))),
        role),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Add'), kind: 'primary',
        onClick: async ({ close }) => {
          const name = nameInput.value.trim();
          if (!name) { err.textContent = t('Enter a username'); return; }
          try {
            await api.addMember(state.applicationId, name, role.value);
            toast(t('Added {p0} to the application', { p0: name }), { kind: 'success' });
            close();
            await load({ silent: true });
          } catch (ex) {
            err.textContent = ex.message;
          }
        },
      },
    ],
  });

  // The directory is an admin-only endpoint; if it is unavailable, degrade to typing by hand without blocking
  if (isOperator() || isAdmin()) {
    api.users().then((all) => {
      const have = new Set(members.map((m) => m.username));
      list.replaceChildren(...(all || [])
        .filter((u) => !have.has(u.username))
        .map((u) => h('option', {
          value: u.username,
          label: u.display_name ? `${u.display_name}（${u.username}）` : u.username,
        })));
    }).catch(() => { /* ignore: the datalist is a convenience, not a requirement */ });

  }
}

/* Applications page: the multi-tenant entry point — register, view, switch. */

import { api } from '../api.js';
import { canCreateApp, isOperator, isSystemAdmin, loadMe } from '../auth.js';
import {
  ActionMenu, EmptyState, ErrorAlert, Modal, PageIntro, TimeText, Toolbar, confirmDialog, toast,
  FieldHint,
} from '../components.js';
import { h, mount } from '../dom.js';
import {
  getApplicationSecret, setApplicationId, setApplicationSecret, state,
} from '../store.js';
import { t } from '../i18n/index.js';

let root = null;

/* UI-P2-8: switching / registering an application no longer reloads the whole page.
   app.js needs mountApplications from this page, and importing it directly would create
   a cycle, so app.js injects a callback at bootstrap (see setAppSwitcher). */
let requestReload = null;

export function setAppSwitcher(fn) { requestReload = fn; }

/* The register entry in the top bar's "⋯" menu reuses the same modal as this page:
   two implementations would drift sooner or later (one sets a workflow repo, the other does not). */
export function openRegisterDialog() { openRegister(); }

export function mountApplications(el) {
  root = el;
  mount(root, h('div.stack', h('div.skeleton.skeleton--title'), h('div.skeleton.skeleton--block')));
  load();
}

async function load() {
  try {
    const apps = await api.applications();
    paint(apps || []);
  } catch (err) {
    mount(root, ErrorAlert(err, { onRetry: () => load() }));
  }
}

function paint(apps) {
  const current = apps.find((a) => a.id === state.applicationId);
  // UI-15: the built-in tenant has the same name and id ("default"), so the old template read
  // "current: default（default）" — say it once when the name adds nothing.
  const curLabel = current
    ? (current.name && current.name !== current.id ? `${current.name}（${current.id}）` : (current.name || current.id))
    : state.applicationId;
  const toolbar = Toolbar(
    h('div.grow.subtle',
      t('{p0} applications · current: {p1}', { p0: apps.length, p1: curLabel })),
    // Creating an application requires "admin in some application": no entry for developers (403 anyway)
    canCreateApp()
      ? h('button.btn.btn--sm.btn--primary', { onclick: () => openRegister() }, t('+ Register application'))
      : null,
    h('button.btn.btn--sm', { onclick: () => load() }, t('Refresh')));

  mount(root,
    h('div.page-head',
      h('div',
        h('div.page-head__title', h('h2', t('Applications'))),
        PageIntro({
          desc: t('Like an Ansible Tower project: register an Application (6-15-digit ID + name); its components, credentials, pipelines and runs are isolated from other applications'),
          details: t('Switching applications swaps to a fully isolated resource view (top right). A new application starts empty,') +
            t('so open Components and create one with "+ New component", or load the example workflows. If the application uses a secret, enter it in the top bar first.'),
        }))),
    toolbar,
    apps.length
      // Two or three cards per row on a wide window rather than one 1600px strip; the column count
      // is the grid's job (see `.card-grid`). The height is not: a card list is read by scrolling
      // the page, and a pane here would cut the last row in half and hide the scrollbar inside the
      // card area (see the note above `fitFills`).
      ? h('div.card-grid.card-grid--narrow', ...apps.map(card))
      : EmptyState({
        icon: '🏢',
        title: t('No applications registered'),
        desc: t('Click "+ Register application" to create the first one: a 6-15-digit Application ID and a name.'),
      }));
}

function card(a) {
  const isCurrent = a.id === state.applicationId;
  const hasLocal = !!getApplicationSecret(a.id);
  const isGit = a.workflow_source === 'git';
  // A developer sees only "switch here" (plus the local secret, which never leaves the browser)
  const menu = appMenuItems(a, isCurrent, isGit, hasLocal);
  return h('div.card', isCurrent ? { style: { borderColor: 'var(--brand-500)' } } : null,
    h('div.card__head.app-card__head',
      h('div',
        h('div.card__title',
          h('span.mono', a.id),
          // Do not print the name twice when it equals the id (default)
          a.name === a.id ? null : h('span', { style: { marginLeft: '10px' } }, a.name),
          a.has_secret ? h('span.chip', { style: { marginLeft: '10px' } }, t('Secret set')) : null,
          hasLocal ? h('span.chip.chip--env', { style: { marginLeft: '10px' } }, t('Secret stored locally')) : null,
          // My role: the same person may differ per application, so show it right on the card
          h('span.role-tag', {
            class: `role-tag${a.role === 'admin' ? ' role-tag--admin' : ''}`,
            style: { marginLeft: '10px' },
          }, a.role === 'admin' ? t('Admin') : t('Developer'))),
        h('div.card__sub', t('Created '), TimeText(a.created_at, { ago: false }),
          a.created_by ? ` · by ${a.created_by}` : ''),
        workflowSourceLine(a)),
      // One visible action (switch) plus "⋯": seven pills of equal weight made the card read like a
      // toolbar, and put the red Delete right beside Switch, two opposite intentions shoulder to
      // shoulder. Settings and the destructive action move into the menu, Delete last and red.
      h('div.row.row--wrap.app-card__actions',
        isCurrent
          ? h('span.chip.chip--env', t('Current application'))
          : h('button.btn.btn--sm.btn--primary', {
            onclick: () => switchTo(a),
          }, t('Switch to this application')),
        menu.length
          ? ActionMenu({ label: t('Application actions'), items: menu })
          : null)));
}

/**
 * Can I change this application's settings?
 *
 * The same rule as the backend's check_app_admin(): an operator token or a system administrator
 * passes across tenants, a signed-in user only with role "admin" **in this application**. A
 * developer is a member — they release here, they do not configure the tenant.
 *
 * Why it matters: every entry used to be drawn for everyone, so a developer's card carried
 * "Workflow source", "Sync repository" and "Rotate secret", and each one answered 403. A menu
 * whose items all fail is worse than no menu: it reads as a broken page rather than as a
 * permission the reader does not have.
 */
function canManageApp(a) {
  return a.role === 'admin' || isOperator() || isSystemAdmin();
}

/**
 * The "⋯" items, already narrowed to what this reader may do.
 *
 * "Local secret" stays for a developer on purpose: it is not a change to the application, it is
 * the key kept in **this browser** and sent as X-Application-Secret. Someone who has to enter a
 * protected application needs it, and hiding it would leave the switch button failing silently.
 * It is offered only when there is something to hold (the application has a secret, or one is
 * already stored here), so an unprotected application leaves a developer with nothing but
 * "switch" — which is exactly the rule.
 */
function appMenuItems(a, isCurrent, isGit, hasLocal) {
  const manage = canManageApp(a);
  const deleteTenant = isSystemAdmin() && a.id !== 'default';
  return compactMenu([
    manage ? { label: t('Members'), onClick: () => openMembers(a) } : null,
    manage ? { label: t('Workflow source'), onClick: () => openWorkflowRepo(a) } : null,
    (manage || a.has_secret || hasLocal)
      ? { label: t('Local secret'), onClick: () => openLocalSecret(a) }
      : null,
    manage && isGit ? { label: t('Sync repository'), onClick: () => syncRepo(a) } : null,
    manage
      ? {
        label: t('Integration credentials'),
        title: t('client_id + client_secret for CI / scripts'),
        onClick: () => openClients(a),
      }
      : null,
    manage && isCurrent ? { label: t('Rotate secret'), onClick: () => openRotateSecret(a) } : null,
    // Deleting a tenant is platform-level: it removes data other teams may depend on
    deleteTenant ? '-' : null,
    deleteTenant ? {
      label: t('Delete application'),
      title: t('Delete this application and everything inside it'),
      danger: true,
      onClick: () => openDelete(a),
    } : null,
  ]);
}

/** Drop the not-applicable items and any separator that would be left dangling at either end. */
function compactMenu(items) {
  const out = [];
  for (const item of items) {
    if (!item) continue;
    if (item === '-' && (!out.length || out[out.length - 1] === '-')) continue;
    out.push(item);
  }
  while (out.length && out[out.length - 1] === '-') out.pop();
  return out;
}

/* workflow source: a git repo (with pinned rev and sync error) or a server-side local directory. */
function workflowSourceLine(a) {
  if (a.workflow_source !== 'git') {
    return h('div.card__sub', t('Workflow source: server-local directory'));
  }
  const short = (a.workflow_rev || '').slice(0, 12);
  return h('div.card__sub',
    t('Workflow source: git · '),
    h('span.mono', short || '—'),
    a.workflow_branch ? ` @ ${a.workflow_branch}` : '',
    a.workflow_subdir ? ` · ${a.workflow_subdir}/` : '',
    a.workflow_synced_at ? h('span', { style: { marginLeft: '6px' } },
      t('(synced {p0})', { p0: a.workflow_synced_at.slice(0, 19).replace('T', ' ') })) : '',
    a.workflow_sync_error
      ? h('div.field__error', { style: { marginTop: '4px' } },
        t('Last sync failed: {p0}', { p0: a.workflow_sync_error }))
      : null);
}

async function syncRepo(a) {
  try {
    const out = await api.syncWorkflowRepo(a.id);
    if (out.ok) {
      toast(t('Synced to {p0}', { p0: (out.rev || '').slice(0, 12) }), { kind: 'success' });
    } else {
      toast(t('Sync failed: {p0}', { p0: out.error || t('Unknown error') }), { kind: 'error' });
    }
    load();
  } catch (e) {
    toast(e.message || t('Sync failed'), { kind: 'error' });
  }
}

/* Configure / change / clear the workflow's git source.
 *
 * The credential field is a picker, not free text: a typo only surfaces as "git failed:
 * Authentication failed" after a full clone attempt, and the value must name a credential
 * that lives in *this* application anyway. `scmNames === null` means the lookup itself
 * failed -- fall back to a text input rather than hiding a working field behind a flaky GET.
 */
async function openWorkflowRepo(a) {
  const err = h('div.field__error');
  const isGit = a.workflow_source === 'git';
  // `name` on each box: these three sit in a fixed order, but a dialog that re-renders while a
  // reader is typing must still be addressable by identity, not by index.
  const repoInput = h('input.input', {
    name: 'workflow_repo',
    placeholder: 'https://git.example.com/team/workflows.git',
    maxlength: 2048,
    value: a.workflow_repo || '',
  });
  const branchInput = h('input.input', {
    name: 'workflow_branch',
    placeholder: 'main', maxlength: 200, value: a.workflow_branch || 'main',
  });
  const subdirInput = h('input.input', {
    name: 'workflow_subdir',
    placeholder: t('Defaults to the repository root'), maxlength: 200, value: a.workflow_subdir || '',
  });
  let scmNames = null;
  try {
    // The card may not be the application the user is currently in -- ask for *its* credentials
    const page = await api.credentials({ type: 'scm', limit: 100 }, { appId: a.id });
    scmNames = (page.items || []).map((c) => c.name);
  } catch {
    scmNames = null;
  }
  const currentCred = (a.scm_credential || '').trim();
  const credInput = scmNames === null
    ? h('input.input', {
      placeholder: t('Use an SCM credential name for private repositories, or leave blank for a public one.'),
      maxlength: 100, value: currentCred,
    })
    : h('select.input',
      h('option', { value: '' }, t('None (public repository)')),
      ...scmNames.map((n) => h('option', { value: n, selected: n === currentCred }, n)),
      // A value that no longer exists must stay visible: silently switching to "none" would
      // look like the save dropped it, and the next sync would fail for a different reason
      ...(currentCred && !scmNames.includes(currentCred)
        ? [h('option', { value: currentCred, selected: true },
          `${currentCred} ${t('(not found)')}`)]
        : []));
  const credHint = scmNames === null
    ? h('span.field__hint', t('Create an SCM credential under Credentials, then enter its name here.'))
    : (scmNames.length
      ? null
      : h('span.field__hint', t('No SCM credentials in this application yet.'), ' — ',
        h('a', { href: '#/credentials' }, t('create one first'))));
  Modal({
    title: t('Workflow source · {p0}', { p0: a.name }),
    width: 'min(560px, 100%)',
    body: h('div.stack',
      h('label.field',
        h('span.field__label', t('Git repository URL'),
          FieldHint(t('Leave blank to use the server directory. Accepts http(s)://, git://, ssh://, user@host:path and absolute paths.'))),
        repoInput),
      h('label.field',
        h('span.field__label', t('Branch / tag / commit')),
        branchInput),
      h('label.field',
        h('span.field__label', t('Subdirectory in repository'),
          FieldHint(t('Set when workflow YAML is not at the repository root, e.g. pipelines'))),
        subdirInput),
      h('label.field',
        h('span.field__label', t('SCM credential (optional)'),
          FieldHint(t("Only for private repositories. This list holds the application's SCM credentials."))),
        credInput,
        credHint),
      h('div.field__hint',
        t('Saving syncs once immediately. Later repository changes do not apply automatically — click "Sync repository" to pin a new revision,') +
        t('so runs already started are not affected by later edits.')),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: isGit ? t('Save and sync') : t('Save'), kind: 'primary',
        busyLabel: isGit ? t('Syncing…') : '',
        onClick: async ({ close }) => {
          const repo = repoInput.value.trim();
          if (repo && !branchInput.value.trim()) {
            err.textContent = t('Choose a branch for this repository.'); return;
          }
          try {
            const saved = await api.updateWorkflowRepo(a.id, {
              repo,
              branch: branchInput.value.trim() || 'main',
              subdir: subdirInput.value.trim(),
              credential: credInput.value.trim(),
            });
            // 200 with an error field: the configuration is saved, the clone is not. Closing
            // with a success toast here is how "saved and synced" got reported for a repository
            // that never arrived -- keep the dialog open and show git's own message.
            if (saved && saved.workflow_sync_error) {
              err.textContent = saved.workflow_sync_error;
              load();
              return;
            }
            close();
            toast(repo ? t('Workflow repository saved and synced') : t('Now using the server directory'), { kind: 'success' });
            load();
          } catch (e) {
            // The save happens before the clone, so a timeout here means "config stored, sync
            // still running on the server". Say that instead of implying nothing was saved.
            err.textContent = (e && e.message === t('Request timed out') && repo)
              ? t('The repository was saved, but cloning took too long. It may still be running — click "Sync repository" in a moment to check.')
              : (e.message || t('Save failed'));
          }
        },
      },
    ],
  });
}

/* ---------------------------------------------------------------- API clients */

/**
 * Show client_secret once.
 *
 * After closing, the server can never produce the plaintext again (only a sha256 is stored), so be blunt:
 * if you did not save it, the only option is to rotate.
 */
export function showClientSecret(client, title) {
  if (!client || !client.client_secret) return;
  const copy = async (text) => {
    try {
      await navigator.clipboard.writeText(text);
      toast(t('Copied'), { kind: 'success' });
    } catch {
      toast(t('Your browser blocked the clipboard. Select the text and copy it manually.'), { kind: 'error' });
    }
  };
  const line = (label, value) => h('label.field',
    h('span.field__label', label),
    h('div.row',
      h('input.input.mono', {
        value, readonly: 'readonly', spellcheck: 'false',
        style: { flex: '1 1 auto', minWidth: '0' },
        onfocus: (e) => e.target.select(),
      }),
      h('button.btn.btn--sm', { type: 'button', onclick: () => copy(value) }, t('Copy'))));

  Modal({
    title: title || t('API credentials'),
    width: 'min(600px, 100%)',
    body: h('div.stack',
      h('div.card__sub', { style: { color: 'var(--failed-fg, #b42318)' } },
        t('client_secret is shown only once. After closing you cannot view it again — if lost, rotate it.')),
      line('Client ID', client.client_id),
      line('Client Secret', client.client_secret),
      h('div.field__hint',
        t('Usage: exchange for a token (valid 1 hour), then call the Open API with it:')),
      h('pre.code-block', { style: { margin: 0, whiteSpace: 'pre-wrap' } },
        `# Values are shown above (Client ID / Client Secret)
BASE=https://your-host
CLIENT_ID=${client.client_id}
CLIENT_SECRET=<secret>

TOKEN=$(curl -s -X POST $BASE/api/v1/auth/client-token \\
  -H 'Content-Type: application/json' \\
  -d "{\\"client_id\\":\\"$CLIENT_ID\\",\\"client_secret\\":\\"$CLIENT_SECRET\\"}" \\
  | jq -r .access_token)

curl -s -X POST $BASE/api/v1/components \\
  -H "Authorization: Bearer $TOKEN" \\
  -H 'Content-Type: application/json' \\
  -d '{"name":"my-app","pipelines":[{"name":"my-pipeline"}]}'`),
    ),
    actions: [{ label: t('I saved it'), kind: 'primary', onClick: ({ close }) => close() }],
  });
}

/** Client list: create / rotate / revoke. */
function openClients(a) {
  const host = h('div.stack--sm');
  const reload = async () => {
    try {
      const rows = await api.clients(a.id);
      host.replaceChildren(...(rows.length
        ? rows.map((c) => clientRow(a, c, reload))
        : [h('div.subtle', t('No clients yet'))]));
    } catch (e) {
      host.replaceChildren(h('div.field__error', e.message || t('Failed to load')));
    }
  };

  Modal({
    title: t('API clients · {p0}', { p0: a.name }),
    width: 'min(680px, 100%)',
    body: h('div.stack',
      h('div.field__hint',
        t('Machine credentials for CI / scripts: holding the client_secret makes you an **admin** of this application, ') +
        t('It can call the component and release Open APIs. Use one client per purpose so you can revoke them separately.')),
      host,
      h('div.row',
        h('button.btn.btn--sm.btn--primary', {
          onclick: async () => {
            try {
              const c = await api.createClient(a.id, { name: 'ci' });
              showClientSecret(c, t('Client created'));
              reload();
            } catch (e) {
              toast(e.message || t('Create failed'), { kind: 'error' });
            }
          },
        }, t('+ New client')))),
    actions: [{ label: t('Close'), onClick: ({ close }) => close() }],
  });
  reload();
}

function clientRow(a, c, reload) {
  const when = c.last_used_at
    ? t('Last used {p0}', { p0: c.last_used_at.slice(0, 16).replace('T', ' ') })
    : t('Never used');
  return h('div.row.row--wrap', { style: { alignItems: 'center' } },
    h('div', { style: { flex: '1 1 240px', minWidth: '0' } },
      h('div.mono', { style: { fontSize: '12.5px' } }, c.client_id),
      h('div.subtle', { style: { fontSize: '12px' } },
        c.name || t('Untitled'), ' · ', h('span.mono', c.secret_hint + '…'), ' · ', when)),
    h('button.btn.btn--sm', {
      onclick: async () => {
        const ok = await confirmDialog({
          title: t('Rotate the secret?'),
          message: t('The old secret stops working immediately; tokens already issued keep working for at most 1 hour.'),
          confirmLabel: t('Rotate'),
          kind: 'primary',
        });
        if (!ok) return;
        try {
          const out = await api.rotateClient(a.id, c.client_id);
          showClientSecret(out, t('New client secret'));
          reload();
        } catch (e) {
          toast(e.message || t('Rotation failed'), { kind: 'error' });
        }
      },
    }, t('Rotate')),
    h('button.btn.btn--sm.btn--danger', {
      onclick: async () => {
        const ok = await confirmDialog({
          title: t('Revoke this client?'),
          message: t('It stops working immediately, and issued tokens are invalidated too. This cannot be undone.'),
          confirmLabel: t('Revoke'),
        });
        if (!ok) return;
        try {
          await api.revokeClient(a.id, c.client_id);
          toast(t('Revoked'), { kind: 'success' });
          reload();
        } catch (e) {
          toast(e.message || t('Revoke failed'), { kind: 'error' });
        }
      },
    }, t('Revoke')));
}

/* Local key: stored only in the browser's localStorage and sent in a header (no server change). */
function openLocalSecret(a) {
  const input = h('input.input', {
    type: 'password',
    placeholder: a.has_secret ? t('Enter this application\'s access secret') : t('No secret set. Leave blank to keep it that way.'),
    value: getApplicationSecret(a.id),
    maxlength: 128,
  });
  Modal({
    title: t('Local secret · {p0}', { p0: a.name }),
    width: '460px',
    body: h('div.stack',
      h('label.field',
        h('span.field__label', t('Access secret'),
          FieldHint(t('Stored only in this browser, sent as the X-Application-Secret header; leave blank to remove it'))),
        input)),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Save'), kind: 'primary',
        onClick: ({ close }) => {
          setApplicationSecret(a.id, input.value.trim());
          toast(input.value.trim() ? t('Local secret saved') : t('Local secret cleared'), { kind: 'success' });
          close();
          load();
        },
      },
    ],
  });
}

/* Rotate the key: changes the server-side secret. Requires the current context to be inside that application (old key) or an admin token. */
function openRotateSecret(a) {
  const err = h('div.field__error');
  const input = h('input.input', {
    type: 'password',
    placeholder: t('New secret. Leave blank to remove the current one.'),
    maxlength: 128,
  });
  Modal({
    title: t('Rotate access secret · {p0}', { p0: a.name }),
    width: '460px',
    body: h('div.stack',
      h('label.field',
        h('span.field__label', t('New secret'),
          FieldHint(t('After setting it, every request to this application must carry it; this browser stores it automatically'))),
        input),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Confirm rotation'), kind: 'primary',
        onClick: async ({ close }) => {
          try {
            await api.rotateApplicationSecret(a.id, input.value.trim());
            setApplicationSecret(a.id, input.value.trim());
            toast(input.value.trim() ? t('Secret rotated and stored locally') : t('Secret cleared'), { kind: 'success' });
            close();
            load();
          } catch (e) {
            err.textContent = e.message || t('Rotation failed');
          }
        },
      },
    ],
  });
}

/* Members is an "inside the application" concept: if the target application is not the current one, switch first,
   then land on the members page. The order cannot be reversed — the members page always reads the current applicationId. */
async function openMembers(a) {
  if (a.id !== state.applicationId) {
    setApplicationId(a.id);
    if (requestReload) {
      await requestReload({ announce: t('Switched to application {p0}', { p0: a.name || a.id }) });
    }
  }
  location.hash = '#/users';
}

function switchTo(a) {
  setApplicationId(a.id);
  if (requestReload) {
    requestReload({ announce: t('Switched to application {p0} ({p1})', { p0: a.name, p1: a.id }) });
    return;
  }
  // Fallback (should not happen in theory): revert to the old behaviour when the callback is not injected yet
  toast(t('Switched to application {p0} ({p1})', { p0: a.name, p1: a.id }), { kind: 'success' });
  setTimeout(() => location.reload(), 400);
}

/* ---------------------------------------------------------------- delete */

/* Deleting a tenant is a system-administrator operation (it is cross-application, and it
   destroys history that other people may be reading). The 409 from the API is not an error
   to hide: it lists what is still inside, and the second dialog is the explicit "yes, I
   know" -- the same shape as deleting an account that still owns an application. */
async function openDelete(a) {
  if (a.id === 'default') return;
  const ok = await confirmDialog({
    title: t('Delete {p0}?', { p0: a.name || a.id }),
    message: h('div',
      h('div', t('Application {p0} ({p1}) will be deleted together with its members, clients, credentials, schedules, pipelines and run history. This cannot be undone.', { p0: a.name || a.id, p1: a.id })),
      h('div.field__hint', { style: { marginTop: '8px' } },
        t('This also deletes the workflow and component directories on the server.'))),
    confirmLabel: t('Delete'),
  });
  if (!ok) return;
  try {
    await api.deleteApplication(a.id, false);
  } catch (ex) {
    if (ex.status !== 409) {
      toast(ex.message, { title: t('Could not delete'), kind: 'danger' });
      return;
    }
    const confirmAnyway = await confirmDialog({
      title: t('Delete {p0} anyway?', { p0: a.name || a.id }),
      message: h('div',
        h('div', ex.message),
        h('div.field__hint', { style: { marginTop: '8px' } },
          t('The run logs, releases and schedules above disappear with it. This cannot be undone.'))),
      confirmLabel: t('Delete anyway'),
    });
    if (!confirmAnyway) return;
    await api.deleteApplication(a.id, true);
  }
  if (a.id === state.applicationId) {
    // The tenant we were looking at is gone: fall back to the built-in one before reloading,
    // otherwise every request on the next page load carries a dead X-Application-ID.
    setApplicationId('default');
  }
  toast(t('Application {p0} deleted', { p0: a.name || a.id }), { kind: 'success' });
  if (requestReload) {
    await requestReload({ announce: t('Application {p0} deleted', { p0: a.name || a.id }) });
  } else {
    await load();
  }
}

function openRegister() {
  const err = h('div.field__error');
  const idInput = h('input.input', {
    placeholder: t('6-15 digits'),
    maxlength: 15,
    inputmode: 'numeric',
    oninput: (e) => { e.target.value = e.target.value.replace(/\D/g, '').slice(0, 15); },
  });
  const nameInput = h('input.input', {
    placeholder: t('Application name, e.g. team-pay'),
    maxlength: 64,
  });
  const secretInput = h('input.input', {
    type: 'password',
    placeholder: t('Optional. Once set, every request for this application must include it.'),
    maxlength: 128,
  });
  const repoInput = h('input.input', {
    placeholder: t('Optional: https://git.example.com/team/workflows.git'),
    maxlength: 2048,
  });
  const branchInput = h('input.input', { placeholder: 'main', maxlength: 200, value: 'main' });
  const subdirInput = h('input.input', {
    placeholder: t('Optional: subdirectory holding the workflows'), maxlength: 200,
  });
  // A brand-new application has no credentials yet, so a credential *name* can never resolve
  // here -- that field always failed. This box takes the token itself: the server stores it as
  // an scm credential named after the repository host and binds it before the first sync.
  const tokenInput = h('input.input', {
    type: 'password',
    placeholder: 'ghp_… / glpat-…',
    maxlength: 1024,
    autocomplete: 'new-password',
  });
  Modal({
    title: t('Register application'),
    width: 'min(560px, 100%)',
    body: h('div.stack',
      h('div.field__hint',
        t('The creator automatically becomes an administrator of this application; add people later from Members.')),
      h('label.field',
        h('span.field__label', 'Application ID',
          FieldHint(t('6-15 digits, unique across the service. This ID is permanent.'))),
        idInput),
      h('label.field',
        h('span.field__label', t('Application name'),
          FieldHint(t('Must also be unique'))),
        nameInput),
      h('label.field',
        h('span.field__label', t('Access secret (optional)'),
          FieldHint(t('Once set, other browsers and callers need it; rotate it from the card anytime'))),
        secretInput),
      h('div', { style: { borderTop: '1px solid var(--border)', margin: '4px 0' } }),
      h('div.field__label', t('Workflow source (optional)')),
      h('label.field',
        h('span.field__label', t('Git repository URL'),
          FieldHint(t('Blank uses the server-local directory; a repository syncs once on registration, then only on "Sync repository"'))),
        repoInput),
      h('label.field',
        h('span.field__label', t('Branch / tag / commit')),
        branchInput),
      h('label.field',
        h('span.field__label', t('Subdirectory (optional)')),
        subdirInput),
      h('label.field',
        h('span.field__label', t('SCM access token (optional)'),
          FieldHint(t('Only for private repositories. The token is saved as an SCM credential named after the repository host and bound to this application. You can replace it later under Workflow source.'))),
        tokenInput),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Register'), kind: 'primary',
        onClick: async ({ close }) => {
          const id = idInput.value.trim();
          const name = nameInput.value.trim();
          if (!/^\d{6,15}$/.test(id)) { err.textContent = t('Application ID must be 6-15 digits'); return; }
          if (!name) { err.textContent = t('Enter an application name'); return; }
          const repo = repoInput.value.trim();
          if (repo && !branchInput.value.trim()) {
            err.textContent = t('A workflow repository requires a branch'); return;
          }
          const token = tokenInput.value.trim();
          if (token && !repo) {
            err.textContent = t('An SCM token needs a repository URL'); return;
          }
          try {
            const created = await api.registerApplication(id, name, secretInput.value.trim(), {
              repo,
              branch: branchInput.value.trim() || 'main',
              subdir: subdirInput.value.trim(),
              token,
            });
            if (secretInput.value.trim()) setApplicationSecret(id, secretInput.value.trim());
            close();
            // Creating an application also issues a machine credential pair server-side: the secret is visible only now,
            // so show it first, then switch application — in the other order the modal would be wiped by the repaint
            if (created && created.client && created.client.client_secret) {
              showClientSecret(created.client,
                t('Application created · API credentials'));
            }
            // A new application = I gained an admin identity. Without re-fetching /auth/me,
            // appRole(newId) stays empty — the sidebar "members" entry would not appear, and switching would not let me manage people.
            await loadMe().catch(() => {});
            setApplicationId(id);
            // UI-P2-8: switch straight to the new application after registering, no full page reload

            if (requestReload) {
              requestReload({ announce: t('Registered application {p0} ({p1})', { p0: name, p1: id }) });
            } else {
              toast(t('Registered application {p0} ({p1})', { p0: name, p1: id }), { kind: 'success' });
              setTimeout(() => location.reload(), 400);
            }
          } catch (e) {
            err.textContent = e.message || t('Registration failed');
          }
        },
      },
    ],
  });
}

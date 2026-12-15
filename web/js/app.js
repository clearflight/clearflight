/* App shell: theme, navigation, route dispatch, global error boundary, keyboard accessibility. */

import { api, lastDownWasFault, serviceHealth, setScopeSignal, setUnsubscribedHook } from './api.js';
import { FieldHint, Modal, PageSkeleton, initToasts, StatusIcon, toast } from './components.js';
import { $, h, mount } from './dom.js';
import { installPolish } from './polish.js';
import { setQuery, start as startRouter } from './router.js';
import { on, set, setApplicationId, setBadge, setTheme, state, toggleTheme } from './store.js';
import { mountApplications, openRegisterDialog, setAppSwitcher } from './pages/applications.js';
import { hideLogin, showLogin } from './pages/login.js';
import { appRole, authState, canCreateApp, isAdmin, isOperator, isSystemAdmin, loadMe, logout, personName } from './auth.js';
import {
  LOCALES, applyLocaleAttrs, getLocale, onLocaleChange, setLocale, t,
} from './i18n/index.js';

/* Navigation: release flow (default landing) / components / pipelines · runs · credentials + ops.
   UI-P1-6: the run list has exactly one entry, #/runs (the releases page's "all runs" tab is gone);
   run detail #/runs/<id> keeps the "runs" nav item highlighted. */
/* Theme icon in the top bar's "⋯" menu (half black / half white circle, matching ◐) */
const THEME_SVG = '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">'
  + '<circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-width="1.5"/>'
  + '<path d="M8 2a6 6 0 0 1 0 12z" fill="currentColor"/></svg>';

/* Nav icons use inline SVG: emoji degrade to tofu boxes on some Android/desktop browsers.
   One drawing system: 24×24 grid, 1.6 stroke, round caps and joins, aligned to grid lines —
   only then do the icons share weight and visual centre in the sidebar (the old set used
   1.7 with mixed sources, some centred and some flush, which read as a ragged column).

   Every entry in navGroups() needs one here: navIcon() falls back to an empty <span.icon>,
   which keeps the text aligned but leaves a hole in the column, so a missing key showed up as
   a menu where some rows had a drawing and some did not. Related pairs are told apart by what
   is inside the shared outline — a play mark vs. clock hands, one person vs. two. */
const ICONS = {
  // components: 2×2 grid (registry)
  components: 'M4.5 4.5h5.5v5.5H4.5zM14 4.5h5.5V10H14zM4.5 14h5.5v5.5H4.5zM14 14h5.5v5.5H14z',
  // component-templates: the same grid, but one cell is the field you are about to add
  'component-templates': 'M4.5 4.5h6v6h-6zM13.5 4.5h6v6h-6zM4.5 13.5h6v6h-6zM16.5 13.5v6M13.5 16.5h6',
  // applications: a window (multi-tenancy = one workspace)
  applications: 'M5.5 4h13A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 18.5v-13A1.5 1.5 0 0 1 5.5 4zM4 9h16',
  // releases: tray lifting up
  releases: 'M12 4v9M8.5 7.5 12 4l3.5 3.5M4.5 13.5v4a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-4',
  // ledger-templates: a document with a tick (what every run must record)
  'ledger-templates': 'M6 3.5h7l5 5V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1zM13 3.5V9h5M8 15.3l2 2 3.6-3.8',
  // workflows: YAML document + folded corner
  workflows: 'M6 3.5h7l5 5V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1zM13 3.5V9h5M8.5 13h7M8.5 16.5h4.5',
  // runs: a play mark in a circle (one execution of a pipeline)
  runs: 'M12 3.5a8.5 8.5 0 1 1 0 17 8.5 8.5 0 0 1 0-17M10.2 8.6l5.6 3.4-5.6 3.4z',
  // schedules: a clock (a run that starts itself)
  schedules: 'M12 3.5a8.5 8.5 0 1 1 0 17 8.5 8.5 0 0 1 0-17M12 7.5V12l3.2 2',
  // modules: cube
  modules: 'M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3zM12 3v18M4 7.5l8 4.5 8-4.5',
  // credentials: lock
  credentials: 'M7.5 10.5V8a4.5 4.5 0 0 1 9 0v2.5M6 10.5h12a1.5 1.5 0 0 1 1.5 1.5v7a1.5 1.5 0 0 1-1.5 1.5H6A1.5 1.5 0 0 1 4.5 19v-7A1.5 1.5 0 0 1 6 10.5z',
  // users: two people (members of this application)
  users: 'M9.2 11.2a3.6 3.6 0 1 0 0-7.2 3.6 3.6 0 0 0 0 7.2M2.8 20c0-3.5 2.9-6.4 6.4-6.4s6.4 2.9 6.4 6.4M16 4.6a3.6 3.6 0 0 1 0 6.9M17.8 13.9c2.1.9 3.4 2.9 3.4 5.2',
  // accounts: one person + a plus (accounts are created, not joined)
  accounts: 'M9.2 11.2a3.6 3.6 0 1 0 0-7.2 3.6 3.6 0 0 0 0 7.2M2.8 20c0-3.5 2.9-6.4 6.4-6.4 1.1 0 2.2.3 3.1.8M17 14v6M14 17h6',
  // control: a shield with a tick (the platform-wide release baseline)
  control: 'M12 3.2 19 6v6.2c0 4.3-2.9 7.4-7 8.8-4.1-1.4-7-4.5-7-8.8V6l7-2.8zM9.2 12.1l2 2 3.9-4',
  // my-credentials: a key (a token that belongs to one person, not the application)
  'my-credentials': 'M15.6 4.4a4.1 4.1 0 1 1-3.9 5.9L4.5 17.4V20h2.6l1-1v-2h2v-2h2l1.7-1.7'
    + 'a4.1 4.1 0 0 1 1.8-8.9zM16.4 8.5h.01',
  // ops: three sliders + knobs
  ops: 'M4 7.5h3.5M11.5 7.5h6.5M4 12h6M14 12h6M4 16.5h3.5M11.5 16.5h6.5'
    + 'M11.5 7.5a2 2 0 1 0-4 0 2 2 0 1 0 4 0M14 12a2 2 0 1 0-4 0 2 2 0 1 0 4 0M11.5 16.5a2 2 0 1 0-4 0 2 2 0 1 0 4 0',
};

function navIcon(name) {
  const d = ICONS[name];
  if (!d) return h('span.icon');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.6');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.classList.add('icon');
  const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  p.setAttribute('d', d);
  svg.appendChild(p);
  return svg;
}

const navGroups = () => [
  {
    title: t('Applications'),
    items: [
      { name: 'applications', path: '/applications', label: t('Applications'), hint: t('Multi-tenant isolation: register an Application (6-15-digit ID); resources are scoped to it') },
    ],
  },
  {
    title: t('Components & releases'),
    items: [
      // Default landing page (UI-P0-1): in-flight flows are the daily high-frequency view, so put them before the component grid
      { name: 'releases', path: '/releases', label: t('Releases'), badge: 'active', hint: t('A release records one evidence sheet and starts one pipeline run.') },
      { name: 'components', path: '/', label: t('Components'), hint: t('Components you can release. Open a card to start.') },
      // Defining fields changes what every component form looks like: admin-only, like the
      // component writes themselves (the backend returns 403 regardless of this entry)
      ...(isAdmin() ? [{
        name: 'component-templates', path: '/component-templates',
        label: t('Component templates'),
        hint: t('Custom fields shared by this application\'s components'),
      }] : []),
      // How a run is read: the same kind of schema as a component template, and the same
      // admin-only line, because it decides what everybody sees on the run page
      ...(isAdmin() ? [{
        name: 'ledger-templates', path: '/ledger-templates',
        label: t('Release evidence'),
        hint: t('What every run records'),
      }] : []),
    ],
  },
  {
    title: t('Pipelines'),
    items: [
      { name: 'workflows', path: '/workflows', label: t('Pipelines'), hint: t('YAML workflow definitions. Start a run here.') },
      { name: 'runs', path: '/runs', label: t('Runs'), hint: t('Runs across all pipelines') },
      { name: 'schedules', path: '/schedules', label: t('Scheduled tasks'), hint: t('Release on a cron schedule') },
    ],
  },
  {
    title: t('System'),
    items: [
      { name: 'credentials', path: '/credentials', label: t('Credentials'), hint: t('Credential types and the values they hold. Secrets are encrypted.') },
      // Member management is visible only to the **current application**'s admin (the backend blocks it too).
      // Note the test is "am I admin in the current application", not "am I admin anywhere".
      ...(isAdmin() ? [{ name: 'users', path: '/users', label: t('Members'), hint: t('Who belongs here, and what they can do') }] : []),
      // Account lifecycle (create / reset password / disable / delete) is platform-level: it
      // reaches across applications, so only system administrators see it (backend enforces it)
      ...(isSystemAdmin() ? [{ name: 'accounts', path: '/accounts', label: t('Accounts'), hint: t('Every login on this instance: create accounts, reset passwords, disable or delete') }] : []),
      // Release policy is a **system-level** resource: only system administrators see the entry (backend require_system_admin)
      ...(isSystemAdmin() ? [{ name: 'control', path: '/control', label: t('Release policy'), hint: t('Platform-wide baseline: required stages, steps and modules for every workflow') }] : []),
      // Modules are the deployment's own code (dropped into modules/ by whoever runs this instance):
      // a system-level inventory, not something a workflow author acts on here. Everyone else calls
      // them by name from a workflow and needs no page. The API answers system administrators only.
      ...(isSystemAdmin() ? [{ name: 'modules', path: '/modules', label: t('Modules'), hint: t('Extension modules under modules/; the filename is the module name') }] : []),
      { name: 'ops', path: '/ops', label: t('Operations'), hint: t('Service health, database, audit log and metrics') },
    ],
  },
  // Personal tokens are not an application resource: no admin manages them, and they are
  // invisible to every other member. A signed-in account is the only requirement.
  ...(authState.user && authState.user.id ? [{
    title: t('Personal'),
    items: [{
      name: 'my-credentials', path: '/my-credentials', label: t('My credentials'),
      hint: t('Your own Jenkins / Jira tokens; used only by runs you start'),
    }],
  }] : []),
];


let outlet = null;
let currentUnmount = null;

/* Page lifecycle: each navigation creates a new AbortController and aborts the previous one.
   In-flight requests end at once and never write to the DOM — otherwise a late response from
   the old page would overwrite the new page's data (Phase-6 review issue 5). Every "leave the page" path calls this. */
let currentScope = null;

function beginPageScope() {
  if (currentScope) {
    try { currentScope.abort(); } catch { /* ignore */ }
  }
  currentScope = new AbortController();
  setScopeSignal(currentScope.signal);
}
let routerStarted = false;

/* Start the router once. While unauthenticated bootstrap returns early and onLoggedIn starts it later;
   when the session expires and the user logs in again, a second start() would bind hashchange twice. */
function startRouterOnce() {
  if (routerStarted) return;
  routerStarted = true;
  startRouter();
}

export async function bootstrap() {
  setTheme(state.theme);
  applyLocaleAttrs();
  initToasts();

  /* All subscriptions must be registered before asking for the identity. on('route', onRoute) used to be
     registered after the login check: bootstrap returned early while unauthenticated, so nothing was
     subscribed; after login hashchange fired but no page listened — the address bar changed, the UI did not. */
  onLocaleChange(() => {
    const route = state.route;
    if (currentUnmount) { currentUnmount(); currentUnmount = null; }
    beginPageScope();
    buildShell();
    onRoute(route || { name: 'components', params: {}, query: {} });
    paintStatus();
  });
  setAppSwitcher(reloadApp);   // UI-P2-8: switching/registering on the applications page transitions without a reload
  setUnsubscribedHook(noteLiveUnsubscribed);   // an explicit SSE unsubscribe is not a disconnect
  on('route', onRoute);
  on('badge', paintBadges);
  on('live', syncLive);   // SSE connection state → live indicator in the UI (UI-P0-3)
  addEventListener('online', () => { state.online = true; paintStatus(); });
  addEventListener('offline', () => { state.online = false; paintStatus(); });
  // Any 401 (session expired / disabled / password changed) → show the login page everywhere
  addEventListener('clearflight:unauthorized', () => {
    showLogin({
      reason: authState.user ? t('Your session expired — sign in again.') : '',
      onSuccess: onLoggedIn,
    });
  });

  // Ask for the identity before building the shell: nav items ("members" is visible only to the current
  // application's admin) and the top bar user chip are evaluated at build time, so building early means rebuilding.
  const me = await loadMe().catch(() => null);
  buildShell();
  // Unauthenticated: show only the login page, **do not start the router**.
  // Starting it would make the first page immediately fetch from 401 endpoints — the user sees the login
  // page while the console fills with 401s, which is very confusing when debugging.
  if (!me) {
    showLogin({ onSuccess: onLoggedIn });
    return;
  }
  startRouterOnce();
  boot();
}

/** Login succeeded: nav items change with the role (only admins see "users"), so rebuild the shell and remount. */
function onLoggedIn() {
  hideLogin();
  startRouterOnce();   // the router has not started yet on first login
  const route = state.route;
  if (currentUnmount) { currentUnmount(); currentUnmount = null; }
  beginPageScope();
  buildShell();
  onRoute(route || { name: 'components', params: {}, query: {} });
  boot();
  paintStatus();
}

async function boot() {
  try {
    const [info, workflows, releaseStats, apps] = await Promise.all([
      api.info(), api.workflows(), api.releaseStats(),
      api.applications().catch(() => []),
    ]);
    state.system = info;
    state.workflows = workflows;
    state.releaseStats = releaseStats;
    set('applications', apps || []);
    setBadge('active', releaseStats?.active ?? 0);
    paintStatus();
  } catch (err) {
    toast(t('Cannot reach the backend: {p0}', { p0: err.message }), { title: t('Startup check'), kind: 'error', timeout: 8000 });
    paintStatus(err);
  }
}

/* UI-P2-8: switching applications no longer calls location.reload().
   A hard reload costs a white screen plus re-negotiating every static asset, painful on mobile and weak networks.
   Multi-tenant isolation rides on the X-Application-ID header, so "clear the previous application's frontend
   cache → refetch global data for the new app → remount the current route" is equivalent to a reload.
   Clear each page's cache fields explicitly (leftover lists in state would flash old data under the new app). */
let switching = false;

export async function reloadApp({ announce = '' } = {}) {
  if (switching) return;
  switching = true;
  document.documentElement.classList.add('is-app-switching');
  // The previous application's page may still have polling / SSE running, unmount before clearing
  if (currentUnmount) { currentUnmount(); currentUnmount = null; }
  beginPageScope();
  resetAppScopedState();
  try {
    await boot();
    // Roles are application-scoped: after switching, "am I an admin" may change —
    // the sidebar "members" entry and the top bar register button redraw too, instead of waiting for the next login.
    buildShell();
    repaintRoute();
    if (announce) toast(announce, { kind: 'success' });
  } catch (err) {
    toast(t('Failed to switch application: {p0}', { p0: err.message }), { title: t('Switch application'), kind: 'error' });
  } finally {
    switching = false;
    document.documentElement.classList.remove('is-app-switching');
  }
}

/** Clear every frontend cache scoped to an application; keep the theme, the route and the saved application list. */
function resetAppScopedState() {
  state.components = [];
  state.releaseStats = null;
  // A page number only means something inside one application: page 3 of the old one is very
  // likely past the end of the new one. The page's own pager re-reads this on remount.
  setQuery({ page: '', size: '' });
  state.badges = {};
  state.releases = { items: [] };
  state.releasesFilter = { status: '', component: '', env: '' };
  state.credentialTypes = [];
  state.credentialStats = null;
  state.credentialCrypto = null;
  state.credentials = { items: [] };
  state.credentialsFilter = { type: '', q: '' };
  state.runs = { items: [], loading: false, error: null };
  state.runsFilter = { status: '', workflow: '' };
  state.runStats = null;
  state.current = { id: null, data: null, loading: false, error: null, logs: [], artifacts: [], context: null };
  // Zero the nav badges immediately so the new application does not show the old one's open counts
  for (const [key] of Object.entries(state.badges)) state.badges[key] = 0;
  paintBadges();
}

/* Remount the current route directly. The router dedupes on hash (the same hash does not fire hashchange),
   so do not go through the hash here — call onRoute, which unmounts and rebuilds the content area itself. */
function repaintRoute() {
  onRoute(state.route || { name: 'releases', params: {}, query: {} });
}

/* Application switcher: the entry point to multi-tenant isolation.
   UI-P2-8: switching used to call location.reload() and blank the page; now it only swaps
   X-Application-ID, refetches data and remounts the current route (see reloadApp). */
function appSwitcher() {
  const sel = h('select.select.select--sm', {
    'aria-label': t('Switch application'),
    title: t('Current application (multi-tenant)'),
    onchange: (e) => {
      const id = e.target.value;
      const name = (state.applications || []).find((a) => a.id === id)?.name || id;
      setApplicationId(id);
      reloadApp({ announce: t('Switched to application {p0} ({p1})', { p0: name, p1: id }) });
    },
  });
  const paint = () => {
    sel.innerHTML = '';
    const apps = (state.applications || []).slice();
    if (!apps.some((a) => a.id === state.applicationId)) {
      apps.unshift({ id: state.applicationId, name: state.applicationId });
    }
    for (const a of apps) {
      const o = h('option', { value: a.id }, a.name || a.id);
      if (a.id === state.applicationId) o.selected = true;
      sel.appendChild(o);
    }
  };
  paint();
  on('applications', paint);
  return sel;
}

/* Register application: reuse the applications page modal (one implementation, so the two cannot drift). */
function openRegisterApp() { openRegisterDialog(); }

function buildShell() {
  // The version chip is filled from the running service, never hardcoded: a literal here kept
  // showing "v2.1" while /health reported 2.1.4 -- the same "reported version is wrong" bug the
  // black-box report filed against the API.
  const versionChip = h('div.app__brand-ver', 'v');
  // serviceHealth() is cached and lives outside the page scope: a route switch aborts that
  // scope, which used to kill this request and leave the chip stuck at "v2".
  serviceHealth().then((h) => {
    if (h && h.version) versionChip.textContent = `v${h.version}`;
  }).catch(() => { /* chip stays generic; a banner here would be noise */ });

  const brand = h('div.app__brand',
    h('div.app__brand-mark', 'CF'),
    h('div',
      h('div.app__brand-name', 'ClearFlight'),
      versionChip));

  const nav = h('nav.nav', { 'aria-label': t('Main navigation') });
  for (const group of navGroups()) {
    nav.appendChild(h('div.nav__group-title', group.title));
    for (const item of group.items) {
      nav.appendChild(h('a', {
        class: 'nav__item', href: `#${item.path}`, dataset: { nav: item.name },
        title: item.hint || '',
      },
        navIcon(item.name),
        h('span', item.label),
        item.badge ? h('span.nav__badge', { dataset: { badge: item.badge } }, '0') : null));
    }
  }

  // Connectivity only: whether the engine behind the API is ansible or built-in is an operator
  // concern and lives on the Operations page, so nothing here changes when ansible appears.
  const status = h('div.row.live-dot', { dataset: { role: 'status' }, title: t('Service connection status') },
    h('i.dot'), h('span', { dataset: { role: 'status-text' } }, t('Connecting…')));

  // Small-screen nav entry: the sidebar collapses into a drawer at ≤900px, this button opens it
  const menuBtn = h('button.btn.btn--sm.btn--icon.nav-toggle', {
    type: 'button',
    'aria-label': t('Open navigation'),
    'aria-expanded': 'false',
    'aria-controls': 'app-nav',
    title: t('Navigation'),
    onclick: () => toggleDrawer(),
  }, '☰');

  /* The three secondary actions on the right of the top bar (UI-P1-5): inline on wide screens,
     folded into the "⋯" menu at ≤900px. Both DOM trees exist and CSS decides which to show — steadier
     than reflowing from a resize listener, and it does not lose focus/aria state across the breakpoint. */
  // Creating an application requires "admin in some application"; a developer would only get 403, so do not draw it
  const registerBtn = () => (canCreateApp() ? h('button.btn.btn--sm.btn--icon', {
    title: t('Register application'), 'aria-label': t('Register application'),
    onclick: () => openRegisterApp(),
  }, '＋') : null);
  const themeBtn = () => h('button.btn.btn--sm.btn--icon', {
    title: t('Toggle theme'), 'aria-label': t('Toggle theme'),
    onclick: () => toggleTheme(),
  }, '◐');
  const apiLink = () => h('a.btn.btn--sm', { href: '/api/docs', target: '_blank', rel: 'noopener', title: t('OpenAPI docs') }, 'API');

  // Theme switching has no matching state semantics, so give it a dedicated half-circle icon (echoing ◐)
  const themeIcon = () => h('span.topbar__menu-icon', { html: THEME_SVG });

  /* UI language: a short dropdown on wide screens (zh-CN / zh-TW / EN), three short buttons inside "⋯" on small ones.
     After switching, setLocale fires onLocaleChange → rebuild the shell + remount the current route. */
  const localeSelect = () => h('select.select.select--sm.topbar__locale', {
    'aria-label': t('Language'),
    title: t('Language'),
    onchange: (e) => setLocale(e.target.value),
  }, ...LOCALES.map((l) => h('option', {
    value: l.id, selected: l.id === getLocale(),
  }, l.short)));

  const localeRow = () => h('div.topbar__locales', ...LOCALES.map((l) => h('button.btn.btn--sm', {
    type: 'button',
    class: l.id === getLocale() ? 'is-active' : '',
    onclick: () => { closeMore(); setLocale(l.id); },
  }, l.short)));

  const moreMenu = h('div.topbar__more', { dataset: { role: 'more' } },
    h('button.btn.btn--sm.btn--icon', {
      type: 'button',
      'aria-label': t('More actions'),
      'aria-expanded': 'false',
      'aria-haspopup': 'menu',
      title: t('More actions'),
      onclick: (e) => {
        e.stopPropagation();
        const open = !moreMenu.classList.contains('is-open');
        moreMenu.classList.toggle('is-open', open);
        e.currentTarget.setAttribute('aria-expanded', String(open));
        if (open) {
          setTimeout(() => document.addEventListener('click', onAway), 0);
        }
      },
    }, '⋯'),
    h('div.topbar__menu', { role: 'menu' },
      canCreateApp() ? h('button.topbar__menu-item', {
        type: 'button', role: 'menuitem',
        onclick: () => { closeMore(); openRegisterApp(); },
      }, StatusIcon('pending', { size: 13 }), t('Register application')) : null,
      h('button.topbar__menu-item', {
        type: 'button', role: 'menuitem',
        onclick: () => { closeMore(); toggleTheme(); },
      }, themeIcon(), t('Toggle theme')),
      h('a.topbar__menu-item', {
        href: '/api/docs', target: '_blank', rel: 'noopener', role: 'menuitem',
        onclick: () => closeMore(),
      }, StatusIcon('running', { size: 13 }), t('API docs')),
      // Language: no room for a dropdown on small screens, so three short buttons
      h('div.topbar__menu-item.topbar__menu-item--locale', h('span', t('Language')), localeRow())));

  function closeMore() {
    if (!moreMenu.classList.contains('is-open')) return;
    moreMenu.classList.remove('is-open');
    const btn = moreMenu.querySelector('button');
    if (btn) btn.setAttribute('aria-expanded', 'false');
    document.removeEventListener('click', onAway);
  }
  function onAway(e) {
    if (!moreMenu.contains(e.target)) closeMore();
  }
  moreMenu.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeMore(); });

  const topbar = h('header.app__topbar',
    h('div.topbar__left',
      menuBtn,
      h('div.topbar__heading',
        h('div.topbar__title', { dataset: { role: 'page-title' } }, t('Runs')),
        h('div.topbar__sub', { dataset: { role: 'page-sub' } }, t('CI/CD pipelines defined in YAML')))),
    h('div.topbar__right',
      status,
      userChip(),
      appSwitcher(),
      h('div.topbar__wide', localeSelect(), registerBtn(), themeBtn(), apiLink()),
      moreMenu));

  nav.id = 'app-nav';
  const scrim = h('div.nav-scrim', {
    'aria-hidden': 'true', onclick: () => toggleDrawer(false),
  });
  const sidebar = h('aside.app__sidebar', nav);
  outlet = h('main.app__main', h('div.app__content'));

  // Replace only .app, not body: the toast container hangs off body and a full mount would wipe it
  const app = h('div.app', brand, topbar, sidebar, scrim, outlet);
  const old = document.querySelector('.app');
  if (old) old.replaceWith(app); else document.body.appendChild(app);
  fitTopbar(app);
}

/* UI-01 (2.5.1): the wide-screen group of secondary actions has to fold into "⋯" when it does not
 * fit -- and "does not fit" depends on things a media query cannot see: the application name in the
 * switcher, the account name in the user chip, the interface language ("Registration" is 60px wider
 * than its Chinese counterpart). A fixed breakpoint was always one content change behind: 2.5.0 still cut "API" in half
 * at 1024px in English while Chinese happened to fit.
 *
 * So measure instead of guessing. Show the group, look at where the right cluster actually ends, and
 * collapse when it passes the top bar's padding box. Runs before first paint (buildShell) and on
 * resize, so the user never sees the overflowing frame.
 */
function fitTopbar(root) {
  const bar = root.querySelector('.app__topbar');
  if (!bar) return;
  const right = bar.querySelector('.topbar__right');
  const wide = bar.querySelector('.topbar__wide');
  if (!right || !wide) return;

  const measure = () => {
    const cs = getComputedStyle(bar);
    const limit = bar.getBoundingClientRect().right - parseFloat(cs.paddingRight || '0');
    // the right cluster's own box may be narrower than its children (nowrap), so look at the last
    // visible child -- that is where the clipping happens
    const kids = [...right.children].filter((k) => getComputedStyle(k).display !== 'none');
    if (!kids.length) return 0;
    return kids[kids.length - 1].getBoundingClientRect().right - limit;
  };

  // Collapse state is derived, never toggled blindly: drop it, measure the wide layout, and put it
  // back only if that layout overflows. This also means growing the window restores the group.
  bar.classList.remove('is-cramped');
  if (measure() > 0.5) bar.classList.add('is-cramped');

  if (!fitTopbar.bound) {
    fitTopbar.bound = true;
    let queued = false;
    const refit = () => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => {
        queued = false;
        const current = document.querySelector('.app__topbar');
        if (current) fitTopbar(document);
      });
    };
    addEventListener('resize', refit);
    // Web fonts land after first paint and are a few pixels wider or narrower
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(refit).catch(() => {});
  }
}

/* ------------------------------------------------------------- account */

function userChip() {
  const u = authState.user;
  if (!u) return null;
  // Zero-config anonymous / operator token: no account entity, but the UI still needs a "login" entry,
  // otherwise once the DB has users an anonymous user could never get in again.
  const label = u.id ? personName(u) : t('Not signed in');
  return h('button.user-chip', {
    type: 'button',
    title: u.id ? t('Account and permissions') : t('Sign in / Sign up'),
    onclick: () => openAccount(),
  },
    h('span.user-chip__avatar', (u.id ? label : '?').slice(0, 1).toUpperCase()),
    h('span.user-chip__name', label),
    h('span.user-chip__role',
      // Anonymous (empty DB) and operator token both "have no account" but differ in nature, so do not label both as operator channel
      (isOperator() && !u.id && u.username === 'anonymous')
        ? t('Anonymous')
        : (isOperator()
          ? t('Operator')
          : (appRole() === 'admin' ? t('Admin') : (appRole() ? t('Developer') : t('Not a member'))))));
}

function openAccount() {
  const u = authState.user;
  if (!u) return;
  const label = personName(u);

  const modal = Modal({
    title: label,
    body: h('div.stack',
      // Anonymous / operator identity: no account to edit, only an exit to "log in or register"
      u.id ? null : h('div.field__hint',
        isOperator() && !u.username.startsWith('anonymous')
          ? t('You are acting as the operator token (cross-application, equivalent to admin). Sign in to act as a personal account.')
          : t('No accounts exist yet; the service runs in anonymous admin mode. Once the first account is created, signing in is required.')),
      u.id ? null : h('div.field__hint',
        t('Self sign-up lives on the login page: use "Sign in / Sign up" below. The first person to sign up becomes an administrator of the default application.')),
      h('div.row',
        h('span.role-tag', { class: `role-tag${appRole() === 'admin' ? ' role-tag--admin' : ''}` },
          isOperator() ? t('Operator')
            : (appRole() === 'admin' ? t('Admin') : (appRole() ? t('Developer') : t('Not a member')))),
        h('span.mono', u.username),
        h('span.chip', state.applicationId)),
      h('div.field__hint',
        appRole() === 'admin'
          ? t('You are an administrator of this application: you can manage its members, clean up data, delete runs, and perform all day-to-day operations')
          : t('You are a developer of this application: you can view everything, start releases and runs, cancel / rerun / submit inputs')),
      h('div.row',
        u.id ? null : h('button.btn.btn--sm.btn--primary', {
          onclick: () => { modal.close(); showLogin({ onSuccess: onLoggedIn }); },
        }, t('Sign in / Sign up')),
        isAdmin() && u.id
          ? h('a.btn.btn--sm', {
            href: '#/users',
            onclick: () => modal.close(),
          }, t('Member management'))
          : null,
        u.id
          ? h('button.btn.btn--sm', { onclick: () => { modal.close(); openChangePassword(); } },
            t('Change password'))
          : null)),
    actions: [
      { label: t('Close'), onClick: ({ close: c }) => c() },
      {
        label: t('Sign out'), kind: 'primary',
        onClick: async ({ close: c }) => {
          c();
          await logout();
          authState.user = null;
          // After logging out we are unauthenticated again: clear page data and hand over to the login page
          state.user = null;
          buildShell();
          onRoute(state.route || { name: 'components', params: {}, query: {} });
          showLogin({ onSuccess: onLoggedIn });
        },
      },
    ],
  });
}

function openChangePassword() {
  const oldPw = h('input.input', { type: 'password', autocomplete: 'current-password' });
  const newPw = h('input.input', { type: 'password', autocomplete: 'new-password' });
  const again = h('input.input', { type: 'password', autocomplete: 'new-password' });
  const err = h('div.field__error');

  Modal({
    title: t('Change password'),
    body: h('div.stack',
      h('label.field', h('span.field__label', t('Current password')), oldPw),
      h('label.field',
        h('span.field__label', t('New password'),
          FieldHint(t('At least 8 characters; all sessions are revoked and you must sign in again'))),
        newPw),
      h('label.field', h('span.field__label', t('Confirm new password')), again),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t('Save'), kind: 'primary',
        onClick: async ({ close }) => {
          if (newPw.value.length < 8) { err.textContent = t('Password must be at least 8 characters'); return; }
          if (newPw.value !== again.value) { err.textContent = t('The two entries do not match'); return; }
          try {
            await api.changePassword(oldPw.value, newPw.value);
            close();
            toast(t('Password changed. Please sign in again.'), { kind: 'success' });
            await logout();
            buildShell();
            onRoute(state.route || { name: 'components', params: {}, query: {} });
            showLogin({ reason: t('Sign in with your new password'), onSuccess: onLoggedIn });
          } catch (ex) {
            err.textContent = ex.message;
          }
        },
      },
    ],
  });
}

/* Drawer navigation: only effective on small screens; on desktop the button is hidden and the sidebar is permanent */
function toggleDrawer(force) {
  const open = force === undefined ? !document.body.classList.contains('nav-open') : force;
  document.body.classList.toggle('nav-open', open);
  const btn = $('.nav-toggle');
  if (btn) btn.setAttribute('aria-expanded', String(open));
}

function closeDrawer() {
  toggleDrawer(false);
}

/* Page modules are lazily loaded by route.
 *
 * With no build step every page is a separate ES module: importing them all statically would make the
 * first paint fetch 25 files at once (4 entries + 20 submodules + the current page). If any one fails,
 * the whole module graph fails to load — on a weak network or a flaky gateway the page just goes blank (a real incident).
 *
 * With lazy loading the first paint loads only "shell + current page" and adds one request per navigation;
 * one page module failing to load affects only that page, not the whole site.
 *
 * applications / login stay static: the setAppSwitcher / showLogin they provide are part of the
 * shell and are needed on first paint.
 */
// Pages whose content is a grid of cards rather than a table -- their skeleton says so.
const CARD_PAGES = new Set(['components', 'workflows', 'applications']);

/* Pages that earn more than the reading width.
 *
 * The release ledger is seventeen columns wide, and at 1920 it scrolled sideways while the window
 * still had ~500px of unused air either side. Members / accounts / schedules are narrower, but the
 * same 250px of dead margin sat on each side of them, and a table is the one layout where an extra
 * column of pixels is not wasted: it goes into the cells rather than into a longer line of prose.
 * The same is true of the pages whose body is a list of rows (runs, credentials), a dashboard of
 * cards (operations) or a two-pane editor (the template pages): the extra width lands in the row,
 * not in a longer sentence.
 *
 * Card pages use the window by *adding columns*, not by stretching one card: measured at 1920, a
 * single application card put its name at one edge and its buttons at the other with 1400px of
 * nothing between (see `.card-grid`). Their grids reflow instead, so what grows is the number of
 * cards per row.
 *
 * The run detail page is the exception among detail pages: its busiest tabs are a console, an
 * artifact table and the evidence grid, and at 1920 the reading width left 260px of air on each
 * side while long log lines wrapped. It keeps one column, so the extra width goes into the content
 * rather than spreading a card's title and buttons apart.
 *
 * The component registry and the operations dashboard take it in every view as well: the audit
 * table's details and the component grid both gain information from the extra width rather than
 * just longer lines. Forms keep the reading width: a label and its input 1600px apart is not a
 * wider form, it is a worse one. `control` is the page that stays. */
const WIDE_PAGES = new Set(['releases', 'components', 'users', 'accounts', 'schedules', 'run',
  'runs', 'credentials', 'ops', 'applications', 'workflows', 'modules',
  'component-templates', 'ledger-templates']);

const PAGE_MODULES = {
  components: () => import('./pages/components.js'),
  'component-templates': () => import('./pages/component-templates.js'),
  'ledger-templates': () => import('./pages/ledger-templates.js'),
  releases: () => import('./pages/releases.js'),
  runs: () => import('./pages/runs.js'),
  run: () => import('./pages/run-detail.js'),
  workflows: () => import('./pages/workflows.js'),
  modules: () => import('./pages/modules.js'),
  credentials: () => import('./pages/credentials.js'),
  'my-credentials': () => import('./pages/my-credentials.js'),
  ops: () => import('./pages/ops.js'),
  schedules: () => import('./pages/schedules.js'),
  users: () => import('./pages/users.js'),
  accounts: () => import('./pages/accounts.js'),
  control: () => import('./pages/control.js'),
};

/** Export names of a page module. Pages without an unmount hook use null. */
const PAGE_ENTRY = {
  components: ['mountComponents', 'unmountComponents'],
  'component-templates': ['mountComponentTemplates', 'unmountComponentTemplates'],
  'ledger-templates': ['mountLedgerTemplates', 'unmountLedgerTemplates'],
  releases: ['mountReleases', 'unmountReleases'],
  runs: ['mountRunsPage', 'unmountRunsPage'],
  run: ['mountRunDetail', 'unmountRunDetail'],
  workflows: ['mountWorkflows', null],
  modules: ['mountModules', null],
  credentials: ['mountCredentials', 'unmountCredentials'],
  'my-credentials': ['mountMyCredentials', 'unmountMyCredentials'],
  ops: ['mountOps', 'unmountOps'],
  schedules: ['mountSchedules', 'unmountSchedules'],
  users: ['mountUsers', 'unmountUsers'],
  accounts: ['mountAccounts', 'unmountAccounts'],
  control: ['mountControl', 'unmountControl'],
};

/* Read on every route change, so make it a function — a constant would freeze the language at module load. */
const titlesOf = (name) => ({
  components: [t('Components'), t('Components · open a card to start a release')],
  'component-templates': [t('Component templates'), t('The fields a component of this application carries')],
  'ledger-templates': [t('Release evidence'), t('What every run records')],
  applications: [t('Applications'), t('Multi-tenant isolation: register an Application; resources are scoped to it')],
  releases: [t('Releases'), t('Releases and the pipeline run behind each')],
  runs: [t('Runs'), t('Runs across all pipelines')],
  run: [t('Run details'), t('stage / step / logs / artifacts')],
  workflows: [t('Pipelines'), t('Available workflow definitions')],
  modules: [t('Custom modules'), t('Extension modules under modules/; the filename is the module name')],
  credentials: [t('Credentials'), t('Credential types define fields and injection; instances are stored encrypted')],
  'my-credentials': [t('My credentials'), t('Your own tokens; used only by runs you start')],
  ops: [t('Operations'), t('Service health, database, audit log and metrics')],
  users: [t('Members'), t('Who belongs to this application and what role they have')],
  accounts: [t('Accounts'), t('Every login on this instance: create, reset password, disable, delete')],
  schedules: [t('Scheduled tasks'), t('Release on a cron schedule')],
  control: [t('Release policy'), t('Platform-wide baseline: required stages, steps and modules for every workflow')],
}[name]);

let navToken = 0;

/** Reload the whole page but keep the current hash route.
 *
 * Do not use `location.reload()`: it makes the browser revalidate every subresource, whereas
 * "navigate to the same path + a different query string" lets cached ES submodules hit directly.
 */
function reloadPage() {
  const u = new URL(location.href);
  u.searchParams.set('__r', String(Date.now()));
  location.replace(u.pathname + u.search + u.hash);
}

async function onRoute(route) {
  // Rapid nav clicks can deliver an earlier import later; use a token to drop stale renders
  const token = ++navToken;
  closeDrawer();
  document.title = t('ClearFlight · YAML CI/CD pipelines');
  const [title, sub] = titlesOf(route.name) || titlesOf('components');
  const titleEl = $('[data-role="page-title"]');
  const subEl = $('[data-role="page-sub"]');
  if (titleEl) titleEl.textContent = title;
  if (subEl) subEl.textContent = sub;

  // Run detail belongs to the "runs" nav item
  const navName = route.name === 'run' ? 'runs' : route.name;
  for (const a of document.querySelectorAll('[data-nav]')) {
    a.classList.toggle('is-active', a.dataset.nav === navName);
  }

  if (currentUnmount) { currentUnmount(); currentUnmount = null; }
  beginPageScope();
  const content = h('div.app__content');
  content.classList.toggle('app__content--wide', WIDE_PAGES.has(route.name));
  mount(outlet, content);
  // UI-04: the page module is imported lazily and then fetches data; without this the main area
  // stayed blank for 1–4s (8s on a cold cache) and the click looked like it had been swallowed.
  // The shape follows the page (N3): a grid of cards or a table, not one generic grey block.
  mount(content, PageSkeleton({ shape: CARD_PAGES.has(route.name) ? 'cards' : 'table' }));
  installPolish(outlet);

  try {
    if (route.name === 'applications') {
      mountApplications(content);
      return;
    }
    const load = PAGE_MODULES[route.name];
    if (!load) return;

    const mod = await load();
    if (token !== navToken) return;        // already navigated to another page meanwhile
    const [mountName, unmountName] = PAGE_ENTRY[route.name] || [];
    if (typeof mod[mountName] !== 'function') {
      throw new Error(`Page module ${route.name} does not export ${mountName}`);
    }
    // Run detail also needs a run id, other pages only take the container
    if (route.name === 'run') mod[mountName](content, route.params.id);
    else mod[mountName](content);
    currentUnmount = unmountName ? mod[unmountName] : null;
  } catch (err) {
    if (token !== navToken) return;
    console.error('[clearflight] page error', err);
    mount(content, h('div.alert',
      t('Failed to load page: {p0}', { p0: err.message }),
      h('div.row', { style: { marginTop: '12px' } },
        h('button.btn.btn--sm', { onclick: reloadPage }, t('Reload page')))));
  }
}

/* Live connection state (UI-P0-3): on disconnect turn every .js-live indicator grey and change the text,
   and toast only once — otherwise polling/SSE jitter would keep popping notifications. */
let _liveToastAt = 0;
/* UI-P2-8: explicitly leaving a page (route switch / application switch) unsubscribes SSE first, so that
   down is expected and must not toast "connection lost". api.js distinguishes it: only "connected then dropped" is a real fault. */
let _liveUnsubAt = 0;
function noteLiveUnsubscribed() { _liveUnsubAt = Date.now(); }

function syncLive() {
  const down = !state.live;
  for (const el of document.querySelectorAll('.js-live')) {
    el.classList.toggle('is-down', down);
    const text = el.querySelector('[data-role="live-text"]');
    if (text) text.textContent = down ? (el.dataset.down || t('Disconnected, reconnecting…')) : (el.dataset.label || t('Live'));
    const dot = el.querySelector('.dot');
    if (dot) dot.classList.toggle('dot--pulse', !down);
  }
  const now = Date.now();
  if (switching) return;
  if (down) {
    // Down after an explicit unsubscribe, or never connected: no banner (the latter is covered by onError's backoff)
    if (now - _liveUnsubAt < 10000 || !lastDownWasFault()) return;
    if (now - _liveToastAt <= 20000) return;     // throttle: at most one notice per 20s

    _liveToastAt = now;
    toast(t('Live event stream lost. Reconnecting automatically; polling keeps data fresh.'), { title: t('Connection lost'), kind: 'warn' });
  } else if (_liveToastAt && now - _liveToastAt < 60000) {
    _liveToastAt = 0;
    toast(t('Live connection restored.'), { kind: 'success', timeout: 2600 });
  }
}

function paintStatus(err) {
  const text = document.querySelector('[data-role="status-text"]');
  // .app__topbar, not .topbar: the shorter selector matched nothing, so the offline colour never applied
  const dot = document.querySelector('.app__topbar .live-dot .dot');
  if (!text) return;
  if (err || !state.online) {
    text.textContent = t('Service unreachable');
    if (dot) dot.style.background = 'var(--failed-fg)';
    return;
  }
  // Never render the engine name here: "backend: local" looked like a defect to end users who
  // cannot act on it. The Operations page reports mode / effective / ansible availability.
  text.textContent = t('Connected');
  if (dot) dot.style.background = 'var(--success-fg)';
}

function paintBadges() {
  for (const [key, value] of Object.entries(state.badges || {})) {
    const badge = document.querySelector(`[data-badge="${key}"]`);
    if (!badge) continue;
    badge.textContent = String(value);
    badge.classList.toggle('is-live', Number(value) > 0);
  }
}

/* Global error boundary: surface any uncaught exception as a toast, so we never fail silently with a blank page */
addEventListener('error', (e) => {
  toast(e.message || t('Unknown error'), { title: t('Page error'), kind: 'error' });
});
addEventListener('unhandledrejection', (e) => {
  toast(String(e.reason?.message || e.reason || ''), { title: t('Request error'), kind: 'error' });
});

/* Esc closes the drawer; no-op on large screens */
addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closeDrawer();
});

bootstrap();

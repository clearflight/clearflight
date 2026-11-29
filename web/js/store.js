/* Minimal reactive store: state + subscribe/emit + selector-scoped subscriptions. */

const PERSIST_KEY = 'clearflight.ui.prefs';

function loadPrefs() {
  try { return JSON.parse(localStorage.getItem(PERSIST_KEY) || '{}'); } catch { return {}; }
}

export const state = {
  route: { name: 'components', params: {} },
  theme: loadPrefs().theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'),
  online: true,
  system: null,          // /system/info
  // Multi-tenant: current application (default 'default', persisted)
  applicationId: loadPrefs().applicationId || 'default',
  applications: [],      // application list (for the switcher)
  workflows: [],
  components: [],        // component registry (with versions and latest release)
  componentTemplates: [], // field schemas of the current application (component cards render them)
  releaseStats: null,
  badges: {},            // nav badges: { active: number of in-progress releases }
  releases: { items: [] },
  releasesFilter: { status: '', component: '', env: '', q: '' },
  credentialsTab: 'credentials', // credentials | types
  credentials: { items: [] },
  credentialsFilter: { type: '', q: '' },
  credentialTypes: [],
  credentialStats: null,
  credentialCrypto: null,
  modules: { items: [], module_dirs: [] },   // custom modules (read-only projection of modules/)
  runsFilter: { status: '', workflow: '' },
  runs: { items: [], loading: false, error: null },
  runStats: null,
  current: { id: null, data: null, loading: false, error: null, logs: [], artifacts: [], context: null },
  live: false,
};

const listeners = new Map(); // key -> Set<fn>

export function on(key, fn) {
  if (!listeners.has(key)) listeners.set(key, new Set());
  listeners.get(key).add(fn);
  return () => listeners.get(key).delete(fn);
}

export function emit(key, payload) {
  for (const fn of listeners.get(key) || []) {
    try { fn(payload); } catch (err) { console.error('[clearflight] listener error', key, err); }
  }
  if (key !== '*') emit('*', { key, payload });
}

/** Mutate state and notify: set('runs', {loading:true}) or set('runs.loading', true) */
export function set(path, value) {
  const parts = String(path).split('.');
  let node = state;
  for (let i = 0; i < parts.length - 1; i++) {
    node = node[parts[i]];
    if (!node) return;
  }
  node[parts[parts.length - 1]] = value;
  emit(parts[0], value);
}

export function patch(path, partial) {
  const parts = String(path).split('.');
  let node = state;
  for (const p of parts) node = node[p];
  Object.assign(node, partial);
  emit(parts[0], node);
}

/** Update a sidebar badge (pages do not need to depend back on app.js). */
export function setBadge(key, value) {
  state.badges[key] = value;
  emit('badge', { key, value });
}

export function setTheme(theme) {
  state.theme = theme;
  document.documentElement.dataset.theme = theme;
  const prefs = loadPrefs();
  prefs.theme = theme;
  try { localStorage.setItem(PERSIST_KEY, JSON.stringify(prefs)); } catch { /* ignore */ }
  emit('theme', theme);
}

export function toggleTheme() {
  setTheme(state.theme === 'dark' ? 'light' : 'dark');
}

export function setApplicationId(id) {
  state.applicationId = id || 'default';
  const prefs = loadPrefs();
  prefs.applicationId = state.applicationId;
  try { localStorage.setItem(PERSIST_KEY, JSON.stringify(prefs)); } catch { /* ignore */ }
  emit('applicationId', state.applicationId);
}

/* Stage-column layout used to live here (`stageCols.hiddenStd / shownExtra`). It moved to the
 * server in 2.10.0 (`/releases/columns`): a per-browser table header means two people looking at
 * the same release discuss different columns, and the set no longer depends on the current page.
 * Any leftover `stageCols` in localStorage is simply ignored. */

/* Application access key: stored per applicationId, **in sessionStorage, not localStorage**.

   It is the tenant's long-lived access credential: in localStorage it would persist
   forever (even with the browser closed) and any same-origin script (including XSS) can
   read it. sessionStorage dies with the tab, and in-tab switches still read it (Phase-6 review issue 2).

   An older build kept them in prefs under a different key; cleaned up here so nothing stale stays on disk. */
const SECRETS_KEY = 'clearflight.appSecrets';

function loadSecrets() {
  try {
    const raw = JSON.parse(sessionStorage.getItem(SECRETS_KEY) || '{}');
    return raw && typeof raw === 'object' ? raw : {};
  } catch { return {}; }
}

function saveSecrets(map) {
  try { sessionStorage.setItem(SECRETS_KEY, JSON.stringify(map)); } catch { /* ignore */ }
}

/* One-off migration: drop the keys old versions left in localStorage (do not migrate them — force re-entry).

   Both `localStorage` and `sessionStorage` are swept. The product has been renamed twice
   (`docs/UPGRADE.md` records the generations), so a browser may still hold keys written under an
   earlier name — including the generation that a hand-maintained list of old names missed, which
   left four releases of plaintext access keys on disk.

   The sweep therefore matches the *shape* of our keys, not a list of names: anything ending in a
   suffix this app owns, but outside the current namespace, is a leftover. A future rename needs
   no change here, and no obsolete product name is spelled out in shipping code.

   Only the *secret* is removed. theme / applicationId under a stale preferences key must survive,
   and the current key is edited in place rather than rewritten wholesale — rewriting a whole
   preferences object on load is how a release quietly resets what somebody configured
   (2.9.3 review 🟡11). */
const SECRETS_SUFFIX = '.appSecrets';    // the whole value is a { applicationId: secret } map
const PREFS_SUFFIX = '.ui.prefs';        // a preferences object; secrets live in one field
const CURRENT_NAMESPACE = `${PERSIST_KEY.split('.')[0]}.`;

/** Keys in `storage` that look like ours but were written under another product name. */
function staleKeys(storage) {
  const found = [];
  try {
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i) || '';
      if (!key || key.startsWith(CURRENT_NAMESPACE)) continue;
      if (key.endsWith(SECRETS_SUFFIX) || key.endsWith(PREFS_SUFFIX)) found.push(key);
    }
  } catch { /* ignore */ }
  return found;
}

function forgetStoredSecrets() {
  // Leftovers inside the current namespace: the secrets key used to live in localStorage (it is
  // sessionStorage-only now), and one release kept the same map under its own dotted key.
  try { localStorage.removeItem(SECRETS_KEY); } catch { /* ignore */ }
  try { localStorage.removeItem(`${PERSIST_KEY}.applicationSecrets`); } catch { /* ignore */ }

  try {
    const prefs = JSON.parse(localStorage.getItem(PERSIST_KEY) || '{}');
    if (prefs && prefs.applicationSecrets) {
      delete prefs.applicationSecrets;
      localStorage.setItem(PERSIST_KEY, JSON.stringify(prefs));
    }
  } catch { /* ignore */ }
  for (const storage of [localStorage, sessionStorage]) {
    for (const key of staleKeys(storage)) {
      try {
        if (key.endsWith(SECRETS_SUFFIX)) {
          storage.removeItem(key);
        } else {
          const prefs = JSON.parse(storage.getItem(key) || '{}');
          if (prefs && prefs.applicationSecrets) {
            delete prefs.applicationSecrets;
            storage.setItem(key, JSON.stringify(prefs));
          }
        }
      } catch { /* ignore */ }
    }
  }
}

forgetStoredSecrets();

export function getApplicationSecret(id) {
  const map = loadSecrets();
  return map[id || state.applicationId] || '';
}

export function setApplicationSecret(id, secret) {
  const map = loadSecrets();
  if (secret) map[id] = secret; else delete map[id];
  saveSecrets(map);
  emit('applicationSecret', { id, hasSecret: !!secret });
}

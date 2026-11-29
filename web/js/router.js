/* Hash routing: #/ (components), #/releases, #/workflows, #/modules, #/credentials,
   #/ops, #/runs/:id — no reload, shareable, back-button friendly.
   The default landing is #/releases (release flow): in-flight flows are what people watch
   every day; the component grid is the entry point and takes second place (UI-P0-1).

   UI-P1-2: list filters go into the query (#/runs?status=failed&workflow=deploy),
   so "look at those failed ones" can just be a pasted link. parse() does not change route
   matching — the path stays /runs, the query is parsed separately. */

import { emit, state } from './store.js';

const routes = [
  { name: 'components', pattern: /^\/$/ },
  { name: 'component-templates', pattern: /^\/component-templates$/ },
  { name: 'ledger-templates', pattern: /^\/ledger-templates$/ },
  { name: 'applications', pattern: /^\/applications$/ },
  { name: 'releases', pattern: /^\/releases$/ },
  { name: 'runs', pattern: /^\/runs$/ },
  { name: 'run', pattern: /^\/runs\/([^/]+)$/, params: ['id'] },
  { name: 'workflows', pattern: /^\/workflows$/ },
  { name: 'modules', pattern: /^\/modules$/ },
  { name: 'credentials', pattern: /^\/credentials$/ },
  // Personal tokens: the person's own, not the application's. Available to any signed-in account.
  { name: 'my-credentials', pattern: /^\/my-credentials$/ },
  { name: 'schedules', pattern: /^\/schedules$/ },
  { name: 'ops', pattern: /^\/ops$/ },
  { name: 'users', pattern: /^\/users$/ },
  // Account lifecycle (create / reset password / disable / delete): platform-level, so only
  // system administrators see the entry; the backend enforces the same rule
  { name: 'accounts', pattern: /^\/accounts$/ },
  // Release policy (system-level): only system administrators may enter; the route itself
  // is not guarded — the backend 403 is the final word, the frontend just hides the entry
  { name: 'control', pattern: /^\/control$/ },
];

function parse(hash) {
  const raw = (hash || '').replace(/^#/, '') || '/';
  const qi = raw.indexOf('?');
  const path = qi >= 0 ? raw.slice(0, qi) : raw;
  const query = qi >= 0 ? parseQuery(raw.slice(qi + 1)) : {};
  for (const r of routes) {
    const m = path.match(r.pattern);
    if (m) {
      const params = {};
      (r.params || []).forEach((p, i) => { params[p] = decodeURIComponent(m[i + 1]); });
      return { name: r.name, params, path, query };
    }
  }
  return { name: 'components', params: {}, path: '/', query: {} };
}

/** Parse a query of the form `a=1&b=2` (hand-rolled for hashes; the rest after `?` is irrelevant). */
export function parseQuery(qs) {
  const out = {};
  new URLSearchParams(qs || '').forEach((v, k) => { out[k] = v; });
  return out;
}

/** Serialize an object into a query string; empty values ('' / null / undefined) are omitted. */
export function toQuery(obj) {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(obj || {})) {
    if (v === '' || v === null || v === undefined) continue;
    qs.append(k, String(v));
  }
  return qs.toString();
}

/**
 * Replace the current path's query with the keys in patch (empty value deletes the key),
 * without re-rendering the route. Uses replaceState instead of changing location.hash —
 * the latter fires hashchange and remounts the whole page on every filter change (it also
 */
export function setQuery(patch) {
  const raw = location.hash.replace(/^#/, '') || '/';
  const qi = raw.indexOf('?');
  const path = qi >= 0 ? raw.slice(0, qi) : raw;
  const merged = { ...(qi >= 0 ? parseQuery(raw.slice(qi + 1)) : {}), ...patch };
  const qs = toQuery(merged);
  const target = `#${path}${qs ? `?${qs}` : ''}`;
  if (location.hash !== target) {
    history.replaceState(history.state, '', `${location.pathname}${location.search}${target}`);
  }
  return merged;
}

let currentKey = '';

function sync() {
  const next = parse(location.hash);
  const key = `${next.name}:${JSON.stringify(next.params)}:${JSON.stringify(next.query)}`;
  if (key === currentKey) return;
  currentKey = key;
  state.route = next;
  emit('route', next);
}

export function start() {
  if (!location.hash || location.hash === '#') location.replace('#/releases');
  addEventListener('hashchange', sync);
  sync();
}

export function navigate(path) {
  const target = `#${path}`;
  if (location.hash === target) sync();
  else location.hash = target;
}

export function link(path, text, props = {}) {
  return { tag: 'a', path, text, props };
}

/* API client: unified error envelope, timeouts, SSE. */

import { set, state, getApplicationSecret } from './store.js';
import { t } from './i18n/index.js';

const BASE = '/api/v1';
const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

/* The session lives in an HttpOnly cookie (`clearflight_session`), set by /auth/login. Page scripts
   cannot read it, cannot copy it, and cannot leak it through a log line — which is why there is
   no token handling in this file at all. Machine clients use `Authorization: Bearer` instead.

   CSRF is a double submit: the server also sets `clearflight_csrf`, which *is* readable here on
   purpose, and every write echoes it back in `X-ClearFlight-CSRF`. Another site can cause the cookie
   to be sent but cannot read it, so it cannot produce the header. `1` is the pre-2.4 value,
   kept as a fallback for the first request after an upgrade (cookie not set yet). */
function csrfToken() {
  const m = document.cookie.match(/(?:^|;\s*)clearflight_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : '1';
}

export class ApiError extends Error {
  constructor(message, { code = 'unknown', status = 0, details = {}, requestId = '' } = {}) {
    super(message || code);
    this.name = 'ApiError';
    this.code = code;
    this.status = status;
    this.details = details;
    this.requestId = requestId;
  }
}

/* Lifecycle signal for the current page: aborted on route change, cancelling in-flight requests.

   Pages do not pass a signal around — an SPA shows one page at a time, so one global is enough.
   app.js aborts the old one and creates a new one before each route switch (Phase-6 review issue 5). */
let _scopeSignal = null;

export function setScopeSignal(sig) { _scopeSignal = sig; }

async function request(method, path, { query, body, timeout = 20000, signal, appId } = {}) {
  // `appId` overrides the tenant header for the few dialogs that act on a *card* the
  // user has not switched to (e.g. another application's workflow source).
  let url = BASE + path;
  if (query) {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) {
      if (v !== '' && v !== null && v !== undefined) qs.append(k, String(v));
    }
    const s = qs.toString();
    if (s) url += `?${s}`;
  }
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(new Error(t('Request timed out'))), timeout);
  const sig = signal || _scopeSignal;
  if (sig) {
    if (sig.aborted) return new Promise(() => {});   // page already switched away, do not send
    sig.addEventListener('abort', () => ctrl.abort(), { once: true });
  }

  try {
    const res = await fetch(url, {
      method,
      headers: {
        ...(body ? { 'Content-Type': 'application/json' } : {}),
        'X-Application-ID': appId || state.applicationId || 'default',
        // tenant access key (P0-1): attached only when the matching key is stored locally
        ...(getApplicationSecret() ? { 'X-Application-Secret': getApplicationSecret() } : {}),
        // Cookie-authenticated writes need this: the server refuses a state-changing request
        // that carries the session cookie but cannot prove it came from this page.
        ...(SAFE_METHODS.has(method) ? {} : { 'X-ClearFlight-CSRF': csrfToken() }),
        // Every API answer is per-identity. Ask caches (browser and any proxy in front) to stay
        // out of the way: a 401 remembered from before sign-in otherwise comes back after a
        // successful login, which the shell can only render as "session expired".
        'Cache-Control': 'no-cache',
        Pragma: 'no-cache',
      },
      // The cookie travels with same-origin requests by default; say it explicitly so a future
      // `credentials: 'omit'` somewhere else does not quietly log everyone out.
      credentials: 'same-origin',
      cache: 'no-store',
      body: body ? JSON.stringify(body) : undefined,
      signal: ctrl.signal,
    });
    const text = await res.text();
    let data = null;
    if (text) {
      try { data = JSON.parse(text); } catch { data = { raw: text }; }
    }
    if (!res.ok) {
      const err = (data && data.error) || {};
      // 401: session gone (expired / disabled / password changed) → have the shell show login
      if (res.status === 401) {
        window.dispatchEvent(new CustomEvent('clearflight:unauthorized'));
      }
      throw new ApiError(err.message || res.statusText || t('Request failed'), {
        code: err.code || `http_${res.status}`,
        status: res.status,
        details: err.details || {},
        requestId: data && data.request_id,
      });
    }
    return data;
  } catch (err) {
    if (err && err.name === 'AbortError') {
      // Cancelled because the page switched away: neither resolve nor reject — the caller's await
      // never continues, so data is not written into an unmounted page. Timeouts take another branch
      return new Promise(() => {});
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

export const api = {
  get: (p, o) => request('GET', p, o),
  post: (p, o) => request('POST', p, o),
  put: (p, o) => request('PUT', p, o),
  del: (p, o) => request('DELETE', p, o),

  /* Auth: register / login / who am I (/auth/me returns apps, i.e. "applications I joined + my role") */
  register: (username, password, displayName) =>
    request('POST', '/auth/register', {
      body: { username, password, ...(displayName ? { display_name: displayName } : {}) },
    }),
  login: (username, password) => request('POST', '/auth/login', { body: { username, password } }),
  logout: () => request('POST', '/auth/logout'),
  me: () => request('GET', '/auth/me'),
  changePassword: (oldPassword, newPassword) =>
    request('POST', '/auth/password', { body: { old_password: oldPassword, new_password: newPassword } }),
  /* Global user directory: used to pick people when "inviting an existing user", and by the
     accounts page (system administrators) to manage accounts */
  users: (opts = {}) => request('GET', '/users', { query: opts.withApps ? { with_apps: true } : null }),
  // System administrator: only a system administrator may call it; cannot demote yourself or the last one
  setSystemAdmin: (userId, enabled) =>
    request('PATCH', `/users/${encodeURIComponent(userId)}/system-admin`,
      { body: { enabled } }),
  /* Account lifecycle -- system administrators only. Creating an account also makes it a
     member of one application; `updateUser` covers reset password / rename / disable. */
  createUser: (payload) => request('POST', '/users', { body: payload }),
  updateUser: (userId, payload) =>
    request('PATCH', `/users/${encodeURIComponent(userId)}`, { body: payload }),
  deleteUser: (userId, force = false) =>
    request('DELETE', `/users/${encodeURIComponent(userId)}`,
      { query: force ? { force: true } : null }),

  /* Application members: roles hang off "person × application" */
  members: (appId) => request('GET', `/applications/${encodeURIComponent(appId)}/members`),
  addMember: (appId, username, role) =>
    request('POST', `/applications/${encodeURIComponent(appId)}/members`,
      { body: { username, role } }),
  updateMember: (appId, userId, role) =>
    request('PATCH', `/applications/${encodeURIComponent(appId)}/members/${encodeURIComponent(userId)}`,
      { body: { role } }),
  removeMember: (appId, userId) =>
    request('DELETE', `/applications/${encodeURIComponent(appId)}/members/${encodeURIComponent(userId)}`),

  ping: () => request('GET', '/ping'),
  health: () => request('GET', '/system/health'),
  ready: () => request('GET', '/system/ready'),
  info: () => request('GET', '/system/info'),
  inventory: () => request('GET', '/system/inventory'),
  metrics: (format = 'json') => request('GET', '/system/metrics', { query: { format } }),
  audit: (q) => request('GET', '/system/audit', { query: q }),
  cleanupStatus: () => request('GET', '/system/cleanup/status'),
  cleanup: (dryRun = true) => request('POST', '/system/cleanup', { query: { dry_run: dryRun } }),
  maintain: () => request('POST', '/system/db/maintain'),
  eventStats: () => request('GET', '/system/events/stats'),

  /* Multi-tenant: application registration / listing / access key */
  applications: () => request('GET', '/applications'),
  registerApplication: (id, name, secret, workflow) =>
    request('POST', '/applications', {
      body: {
        id, name, ...(secret ? { secret } : {}),
        ...(workflow && workflow.repo ? {
          workflow_repo: workflow.repo,
          workflow_branch: workflow.branch || 'main',
          workflow_subdir: workflow.subdir || '',
          // The token, not a credential name: a new application has no credentials yet, so
          // the server turns this into an scm credential bound to the app before syncing.
          ...(workflow.token ? { scm_token: workflow.token } : {}),
          ...(workflow.username ? { scm_username: workflow.username } : {}),
        } : {}),
      },
    }),
  rotateApplicationSecret: (id, secret) =>
    request('POST', `/applications/${encodeURIComponent(id)}/secret`, { body: { secret } }),
  /* system administrators only: removes the tenant and everything scoped to it */
  deleteApplication: (id, force) =>
    request('DELETE', `/applications/${encodeURIComponent(id)}`,
      { query: force ? { force: true } : null }),
  /* API clients (client_id / client_secret): for CI automation */
  clients: (appId) =>
    request('GET', `/applications/${encodeURIComponent(appId)}/clients`),
  createClient: (appId, body) =>
    request('POST', `/applications/${encodeURIComponent(appId)}/clients`, { body: body || {} }),
  rotateClient: (appId, clientId) =>
    request('POST', `/applications/${encodeURIComponent(appId)}/clients/`
      + `${encodeURIComponent(clientId)}/rotate`, { body: {} }),
  revokeClient: (appId, clientId) =>
    request('DELETE', `/applications/${encodeURIComponent(appId)}/clients/`
      + encodeURIComponent(clientId)),
  /* workflow source: switch to a git repo (empty repo = back to the server-side local directory)
     Cloning is a network operation and the server runs it synchronously (its own git timeout is
     300s), so the default 20s request timeout fired long before git gave up -- the UI reported
     "Request timed out" for a sync that was still going. 90s covers a slow but working clone
     and still fails visibly for a dead host. */
  updateWorkflowRepo: (id, body) =>
    request('POST', `/applications/${encodeURIComponent(id)}/workflow-repo`,
      { body, timeout: 90000, appId: id }),
  /* Manual sync: re-pull the repo and pin the rev (no automatic pull before a run) */
  syncWorkflowRepo: (id) =>
    request('POST', `/applications/${encodeURIComponent(id)}/workflow-sync`,
      { timeout: 90000, appId: id }),

  /* Application roles: custom roles (qa / release-manager…) and member role assignment */
  roles: (appId) => request('GET', `/applications/${encodeURIComponent(appId)}/roles`),
  createRole: (appId, body) =>
    request('POST', `/applications/${encodeURIComponent(appId)}/roles`, { body }),
  deleteRole: (appId, name) =>
    request('DELETE', `/applications/${encodeURIComponent(appId)}/roles/${encodeURIComponent(name)}`),
  setMemberRoles: (appId, userId, roles) =>
    request('PUT', `/applications/${encodeURIComponent(appId)}/members/`
      + `${encodeURIComponent(userId)}/roles`, { body: { roles } }),

  /* Schedules: start releases / runs by cron (writes require an application admin) */
  schedules: () => request('GET', '/schedules'),
  schedule: (id) => request('GET', `/schedules/${encodeURIComponent(id)}`),
  createSchedule: (body) => request('POST', '/schedules', { body }),
  updateSchedule: (id, body) =>
    request('PUT', `/schedules/${encodeURIComponent(id)}`, { body }),
  deleteSchedule: (id) => request('DELETE', `/schedules/${encodeURIComponent(id)}`),
  runSchedule: (id) => request('POST', `/schedules/${encodeURIComponent(id)}/run`, { body: {} }),
  pauseSchedule: (id) => request('POST', `/schedules/${encodeURIComponent(id)}/pause`, { body: {} }),
  resumeSchedule: (id) => request('POST', `/schedules/${encodeURIComponent(id)}/resume`, { body: {} }),
  schedulerStatus: () => request('GET', '/schedules/worker'),

  /* Component registry: database rows (writes require an application admin) */
  components: (q) => request('GET', '/components', { query: q }),
  // New component = insert a row; no git access on create, version pinned to 0.1.0
  createComponent: (payload) => request('POST', '/components', { body: payload }),
  // Live repo info (branches + tags): only when a component is opened, cached 60s, refresh bypasses
  componentRefs: (name, refresh) =>
    request('GET', `/components/${encodeURIComponent(name)}/refs`,
      { query: { refresh: refresh ? '1' : '' } }),
  // Version read from the component's build file (pom.xml / package.json) on a chosen branch
  componentFileVersion: (name, branch) =>
    request('GET', `/components/${encodeURIComponent(name)}/file-version`,
      { query: { branch: branch || '' } }),
  component: (name, refresh) =>
    request('GET', `/components/${encodeURIComponent(name)}`, { query: { refresh: refresh || '' } }),
  nextVersion: (name, env) =>
    request('GET', `/components/${encodeURIComponent(name)}/next-version`, { query: { env: env || '' } }),
  // Edit metadata (display name / description / repo / owner / default version): only send changed fields
  updateComponent: (name, body) =>
    request('PUT', `/components/${encodeURIComponent(name)}`, { body }),
  // Replace all binding rows of a component
  updateComponentPipelines: (name, body) =>
    request('PUT', `/components/${encodeURIComponent(name)}/pipelines`, { body }),
  // Add / remove labels (the `tags:` list) on several components in one call — the list view's
  // bulk action. A bad label rejects the whole request (400), so nothing is half-labelled.
  componentTags: (body) => request('POST', '/components/tags', { body }),
  // Export the component as yml text (the export half of "yml is a format"); the body is plain
  // text, so the generic parser hands it back as `{ raw }`
  exportComponent: (name) =>
    request('GET', `/components/${encodeURIComponent(name)}/yaml`),
  // Export every component of the current application; `format` is 'json' (full records) or
  // 'csv' (one row per component). JSON comes back parsed; CSV stays `{ raw }`.
  exportComponents: (format) =>
    request('GET', '/components/export', { query: { format: format || 'json' } }),
  // Delete a component; `force` is required when releases still reference it (409 otherwise)
  deleteComponent: (name, force) =>
    request('DELETE', `/components/${encodeURIComponent(name)}`,
      { query: { force: force ? 'true' : '' } }),

  /* Component templates: an application's own field schema for its components (3.2.0).
     Reading is open to members (the component form needs the definitions); writing is admin. */
  componentTemplates: () => request('GET', '/component-templates'),
  componentTemplate: (id) =>
    request('GET', `/component-templates/${encodeURIComponent(id)}`),
  createComponentTemplate: (body) => request('POST', '/component-templates', { body }),
  updateComponentTemplate: (id, body) =>
    request('PUT', `/component-templates/${encodeURIComponent(id)}`, { body }),
  // A template with components is refused (409); `detach` clears their template_id first
  deleteComponentTemplate: (id, detach) =>
    request('DELETE', `/component-templates/${encodeURIComponent(id)}`,
      { query: { detach: detach ? 'true' : '' } }),
  /* YAML is a transport for the schema: the export body is plain text (so the generic parser
     hands it back as `{ raw }`), and the import parses and writes through the same validation
     the editor uses. */
  exportComponentTemplate: (id) =>
    request('GET', `/component-templates/${encodeURIComponent(id)}/yaml`),
  importComponentTemplate: (body) => request('POST', '/component-templates/import', { body }),
  // Dry run: what a proposed schema would do to the components already using it
  checkComponentTemplate: (id, fields) =>
    request('POST', `/component-templates/${encodeURIComponent(id)}/check`,
      { body: { fields } }),
  componentTemplateUsage: (id) =>
    request('GET', `/component-templates/${encodeURIComponent(id)}/components`),

  /* Release policy (Control): one system-wide template, only system administrators may edit */
  controlTemplate: () => request('GET', '/control/template'),
  saveControlTemplate: (body) => request('PUT', '/control/template', { body }),
  patchControlTemplate: (body) => request('PATCH', '/control/template', { body }),
  deleteControlTemplate: () => request('DELETE', '/control/template'),
  controlStatus: (refresh) =>
    request('GET', '/control/status', { query: { refresh: refresh ? '1' : '' } }),
  // Evaluate the impact of unsaved rules (live preview on the right while editing the template)
  previewControl: (rules) => request('POST', '/control/preview', { body: { rules } }),
  /* YAML is a transport for the policy, so it can live in git next to the workflows it constrains:
     the export body is plain text (the generic parser hands it back as `{ raw }`), and the import
     parses and writes through the same `save` the editor uses. */
  exportControlTemplate: () => request('GET', '/control/template/yaml'),
  importControlTemplate: (body) => request('POST', '/control/template/import', { body }),
  // Single-workflow check: scans this application's directories to avoid cross-application name clashes
  workflowCompliance: (name, path) =>
    request('GET', `/workflows/${encodeURIComponent(name)}/compliance`,
      { query: { path: path || '' } }),

  /* Release flow: one release = one ledger row + one run */
  releases: (q) => request('GET', '/releases', { query: q }),
  releaseStats: () => request('GET', '/releases/stats'),
  // Labels on the ledger: usage feeds the search suggestions, the POST is the bulk write
  releaseTags: () => request('GET', '/releases/tags'),
  addReleaseTags: (body) => request('POST', '/releases/tags', { body }),
  // Ledger stage columns (order / label / visibility), shared per application
  releaseColumns: () => request('GET', '/releases/columns'),
  saveReleaseColumns: (columns) => request('PUT', '/releases/columns', { body: { columns } }),
  createRelease: (payload) => request('POST', '/releases', { body: payload }),
  // Change only the "default pipeline" marker, without overwriting other bindings someone is editing
  setDefaultPipeline: (name, payload) =>
    request('PUT', `/components/${encodeURIComponent(name)}/default-pipeline`, { body: payload }),
  release: (id) => request('GET', `/releases/${id}`),
  cancelRelease: (id) => request('POST', `/releases/${id}/cancel`),
  releaseLogs: (id, q) => request('GET', `/releases/${id}/logs`, { query: q }),

  /* Credentials: type = input field schema + injector; instance = values per type (secret fields encrypted) */
  credentialTypes: (q) => request('GET', '/credential-types', { query: q }),
  credentialType: (name) => request('GET', `/credential-types/${encodeURIComponent(name)}`),
  createCredentialType: (payload) => request('POST', '/credential-types', { body: payload }),
  updateCredentialType: (name, payload) => request('POST', `/credential-types/${encodeURIComponent(name)}`, { body: payload }),
  deleteCredentialType: (name) => request('DELETE', `/credential-types/${encodeURIComponent(name)}`),

  credentialStatus: () => request('GET', '/credentials/status'),
  credentialStats: () => request('GET', '/credentials/stats'),
  credentials: (q, opts) => request('GET', '/credentials', { query: q, ...(opts || {}) }),
  credential: (name) => request('GET', `/credentials/${encodeURIComponent(name)}`),
  createCredential: (payload) => request('POST', '/credentials', { body: payload }),
  updateCredential: (name, payload) => request('POST', `/credentials/${encodeURIComponent(name)}`, { body: payload }),
  deleteCredential: (name) => request('DELETE', `/credentials/${encodeURIComponent(name)}`),
  /* Personal credentials: the owner is the session, so no application id is involved. */
  myCredentials: () => request('GET', '/me/credentials'),
  myCredentialStatus: (names) => request('GET', '/me/credentials/status', { query: { names: (names || []).join(',') } }),
  createMyCredential: (payload) => request('POST', '/me/credentials', { body: payload }),
  updateMyCredential: (name, payload) => request('POST', `/me/credentials/${encodeURIComponent(name)}`, { body: payload }),
  deleteMyCredential: (name) => request('DELETE', `/me/credentials/${encodeURIComponent(name)}`),
  deleteUserCredential: (username, name) => request('DELETE', `/credentials/users/${encodeURIComponent(username)}/${encodeURIComponent(name)}`),

  /* Custom modules: read-only projection of single-file scripts under modules/ */
  modules: (q) => request('GET', '/modules', { query: q }),
  module: (name, refresh) =>
    request('GET', `/modules/${encodeURIComponent(name)}`, { query: { refresh: refresh || '' } }),
  reloadModules: () => request('POST', '/modules/reload'),

  workflows: () => request('GET', '/workflows'),
  workflow: (name, path) => request('GET', `/workflows/${encodeURIComponent(name)}`, { query: { path: path || '' } }),
  validate: (content) => request('POST', '/workflows/validate', { body: { content } }),

  runs: (q) => request('GET', '/runs', { query: q }),
  runStats: () => request('GET', '/runs/stats'),
  createRun: (payload) => request('POST', '/runs', { body: payload }),
  run: (id) => request('GET', `/runs/${id}`),
  cancelRun: (id) => request('POST', `/runs/${id}/cancel`),
  rerunPlan: (id, stage, step) => request('GET', `/runs/${id}/rerun-plan`, { query: { stage, step } }),
  rerunStep: (id, stage, step, mode = 'all') => request('POST', `/runs/${id}/rerun`, { body: { stage, step, mode } }),
  triggerStep: (id, stage, step) => request('POST', `/runs/${encodeURIComponent(id)}/steps/${encodeURIComponent(stage)}/${encodeURIComponent(step)}/trigger`),
  /* Manual input gate: submit form values to let the step proceed; query field spec and submitted values */
  submitStepInputs: (id, stage, step, values) =>
    request('POST', `/runs/${encodeURIComponent(id)}/steps/${encodeURIComponent(stage)}/${encodeURIComponent(step)}/inputs`,
      { body: { values: values || {} } }),
  stepInputs: (id, stage, step) =>
    request('GET', `/runs/${encodeURIComponent(id)}/steps/${encodeURIComponent(stage)}/${encodeURIComponent(step)}/inputs`),
  inputForms: (id) => request('GET', `/runs/${encodeURIComponent(id)}/input-forms`),
  /* The workflow snapshot this run actually used (later edits to the source directory do not affect it) */
  runWorkflow: (id) => request('GET', `/runs/${encodeURIComponent(id)}/workflow`),
  deleteRun: (id) => request('DELETE', `/runs/${id}`),
  logs: (id, q) => request('GET', `/runs/${id}/logs`, { query: q }),
  artifacts: (id, q) => request('GET', `/runs/${id}/artifacts`, { query: q }),
  // Who did what to this run (people and the system), newest first
  runAudit: (id, q) => request('GET', `/runs/${id}/audit`, { query: q }),
  context: (id, q) => request('GET', `/runs/${id}/context`, { query: q }),
  contextKey: (id, key, q) =>
    request('GET', `/runs/${id}/context/${encodeURIComponent(key)}`, { query: q }),
  preview: (id, relPath) => request('GET', `/runs/${id}/artifacts/preview`, { query: { path: relPath } }),
  downloadUrl: (id, relPath) =>
    `${BASE}/runs/${encodeURIComponent(id)}/artifacts/download?path=${encodeURIComponent(relPath)}&${_tenantQuery()}`,
  /* UI-P2-2: full log export (not bound by /logs' limit, streamed by the server) */
  logsDownloadUrl: (id, { fmt = 'text', stage = '', step = '', level = '' } = {}) => {
    const q = new URLSearchParams({ fmt });
    if (stage) q.set('stage', stage);
    if (step) q.set('step', step);
    if (level) q.set('level', level);
    return `${BASE}/runs/${encodeURIComponent(id)}/logs/download?${q}&${_tenantQuery()}`;
  },

  /* Run ledger (3.3.0): a per-workflow field list the application administrator maintains, and
     the resolved values of one run. Reading is open to members; writing is admin-only. */
  ledgerTemplates: () => request('GET', '/ledger-templates'),
  ledgerTemplate: (id) =>
    request('GET', `/ledger-templates/${encodeURIComponent(id)}`),
  createLedgerTemplate: (body) => request('POST', '/ledger-templates', { body }),
  updateLedgerTemplate: (id, body) =>
    request('PUT', `/ledger-templates/${encodeURIComponent(id)}`, { body }),
  deleteLedgerTemplate: (id) =>
    request('DELETE', `/ledger-templates/${encodeURIComponent(id)}`),
  // Render an unsaved draft against the workflow's latest run, with the server's resolver
  previewLedger: (body) => request('POST', '/ledger-templates/preview', { body }),
  // Keys the editor can offer: workflow vars plus what its latest run actually wrote
  ledgerSuggest: (workflow) =>
    request('GET', '/ledger-templates/suggest', { query: { workflow: workflow || '' } }),
  // YAML is a transport for the schema, not a second source of truth: export renders the row,
  // import parses and writes through the same validation as the editor. The export body is plain
  // text, so the generic parser hands it back as `{ raw }`.
  exportLedgerTemplate: (id) =>
    request('GET', `/ledger-templates/${encodeURIComponent(id)}/yaml`),
  importLedgerTemplate: (body) => request('POST', '/ledger-templates/import', { body }),
  /* Resolved on the server from rows the run already has; `template: null` means this workflow
     has no ledger, and the tab is simply not drawn. */
  runLedger: (id) => request('GET', `/runs/${encodeURIComponent(id)}/ledger`),
  runLedgerMarkdownUrl: (id) =>
    `${BASE}/runs/${encodeURIComponent(id)}/ledger.md?${_tenantQuery()}`,

  /* New user "first mile" (UI-P0-1): write the built-in example workflow + components into the current application (idempotent, no overwrite) */
};

/* Tenant query fallback (P0-1): EventSource / <a> downloads cannot set headers, so use the query. */
function _tenantQuery() {
  let q = `application_id=${encodeURIComponent(state.applicationId || 'default')}`;
  const secret = getApplicationSecret();
  if (secret) q += `&application_secret=${encodeURIComponent(secret)}`;
  // The session is a cookie, so EventSource and <a download> authenticate by themselves --
  // no token in the URL, no token in the logs.
  return q;
}

/* ---------------------------------------------------------------- connection status (UI-P0-3)

   SSE disconnects previously had a callback but no UI consumer: pages looked fine while logs
   stopped refreshing, so users assumed a hang. Connection state is broadcast to store.state.live:
   - any subscription down / browser offline → live=false;
   - all subscriptions up and browser online → live=true.
   Pages sync automatically via .js-live elements (see LiveDot in components.js, syncLiveDots in app.js). */
/* key -> Set<sub>, sub = { retryNow, connected, fault }.

   One key may have several subscriptions (list and detail pages may subscribe at once, or a global
   one may be added later): a Set rather than a single object, so unsubscribing removes only your own
   entry instead of clearing someone else's state (Phase-6 review issue 4). */
const _liveSubs = new Map();

function _addSub(key, sub) {
  let set = _liveSubs.get(key);
  if (!set) { set = new Set(); _liveSubs.set(key, set); }
  set.add(sub);
}

function _delSub(key, sub) {
  const set = _liveSubs.get(key);
  if (!set) return;
  set.delete(sub);
  if (!set.size) _liveSubs.delete(key);
}

function _anyFault() {
  for (const set of _liveSubs.values()) {
    for (const sub of set) if (sub.fault) return true;
  }
  return false;
}

/* UI-P2-8: an explicit unsubscribe (route switch / application switch) is not a fault.
   app.js needs to know "that down was our own doing", but importing api back would create a
   cycle, so a registrable callback lives here and app.js wires it up at bootstrap.
   The callback gets wasConnected: only "was connected, then dropped" is a real fault;
   the never-connected case (first connect failure) is covered by onError's own retry, no banner. */
let _onUnsubscribe = null;
export function setUnsubscribedHook(fn) { _onUnsubscribe = fn; }

/** Whether the latest live→down was "connected then dropped" (true) or an explicit unsubscribe / first-connect failure (false). */
export function lastDownWasFault() { return _anyFault(); }

function recomputeLive() {
  let live = navigator.onLine !== false;
  if (live) {
    outer:
    for (const subset of _liveSubs.values()) {
      for (const sub of subset) {
        if (!sub.connected) { live = false; break outer; }
      }
    }
  }
  if (state.live !== live) set('live', live);
}

/* Browser going offline/online itself: faster than waiting for the SSE timeout, and reconnects at once (no backoff). */
if (typeof window !== 'undefined') {
  window.addEventListener('offline', recomputeLive);
  window.addEventListener('online', () => {
    for (const subset of _liveSubs.values()) {
      for (const sub of subset) sub.retryNow();
    }
    recomputeLive();
  });
}

/**
 * Subscribe to an SSE event stream. Returns close().
 * onEvent(event) / onError(err) / onOpen() — after a drop it reconnects with backoff,
 * and connection state is broadcast to store.state.live (pages show the offline hint from it).
 */
/**
 * Service version, fetched once and never aborted.
 *
 * The top bar chip used the normal `request()` helper, which rides on the current page's abort
 * scope. `buildShell()` runs, then `onRoute()` starts a new scope and aborts the old one — the
 * health call was cancelled mid-flight, the rejection was swallowed, and the chip kept the
 * placeholder "v2" forever (a 2.4.0 instance looked like it was running 2.0).
 * One fetch outside any page lifetime fixes that and costs a single request per page load.
 */
let _serviceHealth = null;
export function serviceHealth() {
  if (!_serviceHealth) {
    _serviceHealth = fetch(`${BASE}/system/health`, { credentials: 'same-origin' })
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null);
  }
  return _serviceHealth;
}

export function subscribeEvents(runId, { onEvent, onError, onOpen } = {}) {
  const qs = _tenantQuery();
  const url = runId
    ? `${BASE}/runs/${encodeURIComponent(runId)}/events?${qs}`
    : `${BASE}/system/events?${qs}`;
  const key = runId ? `run:${runId}` : 'system';
  let es = null;
  let closed = false;
  let retries = 0;
  let timer = null;
  let everOpened = false;   // UI-P2-8: only "connected then dropped" counts as a real fault
  const sub = { retryNow: null, connected: false, fault: false };

  const open = () => {
    if (closed) return;
    sub.connected = false;
    recomputeLive();
    es = new EventSource(url);
    es.onopen = () => {
      retries = 0;
      everOpened = true;
      sub.connected = true;
      sub.fault = false;
      recomputeLive();
      onOpen && onOpen();
    };
    const handler = (ev) => {
      try { onEvent(JSON.parse(ev.data)); } catch { /* ignore bad frames */ }
    };
    for (const type of ['hello', 'run', 'stage', 'step', 'log', 'artifact', 'done',
                        'step_inputs']) {
      es.addEventListener(type, handler);
    }
    es.onerror = () => {
      es && es.close();
      sub.connected = false;
      sub.fault = everOpened;
      recomputeLive();
      if (closed) return;
      retries += 1;
      const delay = Math.min(500 * 2 ** Math.min(retries, 5), 15000);
      onError && onError(new Error(t('Event stream lost, reconnecting')));
      timer = setTimeout(open, delay);
    };
  };

  const retryNow = () => {
    if (closed) return;
    clearTimeout(timer);
    retries = 0;
    if (es) es.close();
    open();
  };
  sub.retryNow = retryNow;
  _addSub(key, sub);
  open();

  return () => {
    closed = true;
    clearTimeout(timer);
    if (es) es.close();
    sub.connected = false;
    sub.fault = false;                 // explicit unsubscribe: not a fault
    _delSub(key, sub);
    if (_onUnsubscribe) _onUnsubscribe(key);
    recomputeLive();
  };
}

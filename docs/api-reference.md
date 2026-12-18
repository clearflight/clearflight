# REST API v1

> The HTTP API surface, its security model, and how to drive it from automation.
> Extracted from `README.md` in 3.3.0.

---

## REST API v1

Prefix `/api/v1`, OpenAPI at `/api/docs`, all errors in one envelope:

```json
{"error": {"code": "not_found", "message": "Run not found: xxx", "details": {}}, "request_id": "7f3c…"}
```

Status codes are separated by **category** so a client can decide whether to retry:

| Status | Meaning | Typical case |
|---|---|---|
| 400 `bad_request` | The request itself is invalid | Missing parameter, out-of-range value; `details.errors` carries a per-field reason |
| 401 `unauthorized` | No usable identity | Not signed in, token expired/revoked; `details.channels` lists which credential channels were present, `details.hint` says where the token belongs |
| 403 `forbidden` / `not_member` / `tenant_unknown` | Identity present, permission absent | Cross-application access, not an application admin, wrong access key |
| 404 `not_found` | The target does not exist | **Including ids that could not possibly exist** (`/runs/does-not-exist`) — not 400, because "there is no such thing" and "your request is malformed" must be distinguishable |
| 409 `conflict` | State conflict | Duplicate version, already running, history attached (only `?force=true` proceeds) |
| 422 `validation_error` | Request body shape is wrong | FastAPI validation failure |
| 429 `too_many_requests` | Rate limited | Login 60/min (10/min per IP+account), writes 120/min |

| Method | Path | Meaning |
|---|---|---|
| GET | `/api/v1/ping` | Connectivity check |
| GET | `/api/v1/components` | Component list (with `last_version` / `next_version` / latest release); `?template=<name>` filters by template; it reads rows only |
| GET | `/api/v1/components/export?format=json\|csv` | Export every component of the application with all fields: JSON (default, full records + `exported_at` / `count`) or CSV (`components-<app>.csv`, one row per component, UTF-8 with BOM); read-only, any member |
| GET | `/api/v1/components/{name}` | Component detail (`template` / `custom` / `custom_issues` included) |
| GET | `/api/v1/components/{name}/next-version?env=` | Version suggestion when creating a release |
| GET | `/api/v1/components/{name}/refs?refresh=1` | Live repository info: default branch + tag list (called only when a component is opened, 60s cache) |
| GET | `/api/v1/component-templates` | Component templates of the current application, with `usage` (how many components point at each) |
| POST | `/api/v1/component-templates` | Create a template `{name, display?, description?, fields[]}` → 201 (duplicate name → 409; **application admin**) |
| GET | `/api/v1/component-templates/{id}` | Template detail, with the ordered `fields` |
| PUT | `/api/v1/component-templates/{id}` | Replace `display` / `description` / `fields`; a removed or retyped field that would lose values → 409 with the affected components, `force=true` proceeds |
| DELETE | `/api/v1/component-templates/{id}?detach=true` | Delete (409 while components use it; `detach` clears their `template_id` first, keeping their values) |
| GET | `/api/v1/component-templates/{id}/yaml` | Export the template as `text/yaml` (`<name>.yml` download; **application admin**) |
| POST | `/api/v1/component-templates/import` | Create from `{yaml}` or replace a schema with `{yaml, template_id}`; a taken name → 409 naming the owner, a data-losing replace → 409 + `force=true` (**application admin**) |
| POST | `/api/v1/component-templates/{id}/check` | **Dry run**: submit a candidate `fields` list, get `{safe, blocking[], components_total}`; nothing is written |
| GET | `/api/v1/component-templates/{id}/components` | Components using this template, each with its `issues` (required fields left empty) |
| GET | `/api/v1/ledger-templates` | Release evidence templates of the current application, with `field_count` and the bound workflow |
| POST | `/api/v1/ledger-templates` | Create one `{name, workflow, sections[], fields[]}` → 201 (that workflow already has one → 409 with `details.workflow`; **application admin**) |
| GET | `/api/v1/ledger-templates/{id}` | One template, with the ordered `sections` and `fields` |
| PUT | `/api/v1/ledger-templates/{id}` | Replace the schema; optimistic lock via `rev`; rebinding onto a taken workflow → 409 |
| DELETE | `/api/v1/ledger-templates/{id}` | Delete (always allowed — no run holds a reference) |
| GET | `/api/v1/ledger-templates/suggest?workflow=` | Keys that workflow can offer: `vars`, `run_fields`, `context`, `artifacts`, `stages` — read from the yml and its latest run |
| POST | `/api/v1/ledger-templates/preview` | Render an **unsaved** draft against a sample run, with the same resolver the tab uses |
| GET | `/api/v1/runs/{id}/ledger` | The resolved evidence of one run; `{"template": null}` when that workflow has none (200, not 404) |
| GET | `/api/v1/runs/{id}/ledger.md` | The same content as a Markdown download (`text/markdown`) |
| GET | `/api/v1/releases` | Release list (cursor pagination: `limit` / `cursor` / `component` / `status` / `env`) |
| GET | `/api/v1/releases/stats` | Release statistics (counts, in progress, success rate, component count) |
| POST | `/api/v1/releases` | Create a release `{component, version?, env?, pipeline?, params, backend?}` → 201 (duplicate version → 409) |
| GET | `/api/v1/releases/{id}` | Release detail (evidence + run + stages) |
| POST | `/api/v1/releases/{id}/cancel` | Cancel a release |
| GET | `/api/v1/releases/{id}/logs` | Logs of the run behind a release |
| GET | `/api/v1/workflows` | Workflow list |
| GET | `/api/v1/workflows/{name}` | Workflow detail (or pass a file path with `?path=`) |
| POST | `/api/v1/workflows/validate` | Validate YAML text (nothing is written) |
| GET | `/api/v1/workflows/{name}/compliance` | Compliance check of one workflow (`enforced=false` when no template is active) |
| GET | `/api/v1/control/template` | The current release standard (`template: null` when unset) |
| GET | `/api/v1/control/template/yaml` | The policy as `text/yaml` (`<name>.yml` download; readable by any signed-in user, like the policy itself) |
| PUT | `/api/v1/control/template` | Create / replace the template (**system admin**; `expected_version` optimistic lock) |
| POST | `/api/v1/control/template/import` | Create / replace the policy from `{yaml, expected_version?}` (**system admin**); unknown top-level keys → 400, a stale version → 409 |
| PATCH | `/api/v1/control/template` | Enable / disable, switch level (**system admin**) |
| DELETE | `/api/v1/control/template` | Delete the template (**system admin**) |
| GET | `/api/v1/control/status` | Blast radius: workflow compliance across applications (**system admin**) |
| GET | `/api/v1/applications/{id}/roles` | Application roles (readable by members, with holder counts) |
| POST | `/api/v1/applications/{id}/roles` | Create a custom role (**application admin**) |
| DELETE | `/api/v1/applications/{id}/roles/{name}` | Delete a role (built-ins are protected; 409 when members hold it) |
| PUT | `/api/v1/applications/{id}/members/{uid}/roles` | Set a member's role set (**application admin**) |
| POST | `/api/v1/control/preview` | Evaluate unsaved rules to preview the blast radius (**system admin**) |
| POST | `/api/v1/users` | Create an account (**system admin**): `username` / `password` / `application_id` / `role` |
| PATCH | `/api/v1/users/{id}` | Change display name / reset password / disable (**system admin**; reset or disable revokes all sessions for that account immediately) |
| DELETE | `/api/v1/users/{id}` | Delete an account (**system admin**; 409 when it is the application's only admin, `?force=true` to proceed) |
| PATCH | `/api/v1/users/{id}/system-admin` | Promote / demote a system admin (**system admin**; cannot demote yourself or the last one) |
| GET | `/api/v1/schedules` | Schedule list (readable by application members) |
| POST | `/api/v1/schedules` | Create a schedule (**application admin**; cron validated on save) |
| PUT | `/api/v1/schedules/{id}` | Edit (**application admin**) |
| POST | `/api/v1/schedules/{id}/run` | Run once now (does not disturb the rhythm) |
| POST | `/api/v1/schedules/{id}/pause` / `/resume` | Pause / resume (**application admin**) |
| DELETE | `/api/v1/schedules/{id}` | Delete (**application admin**) |
| GET | `/api/v1/schedules/worker` | Scheduler status (running or not, last check) |
| POST | `/api/v1/auth/client-token` | Exchange client_id + client_secret for an access token (1 hour) |
| GET | `/api/v1/applications/{id}/clients` | List API clients (**application admin**; secrets excluded) |
| POST | `/api/v1/applications/{id}/clients` | Create a client (**application admin**; the response carries the plaintext secret, once) |
| POST | `/api/v1/applications/{id}/clients/{cid}/rotate` | Rotate the secret (the old one stops working immediately) |
| DELETE | `/api/v1/applications/{id}/clients/{cid}` | Revoke a client (issued tokens stop working too) |
| GET | `/api/v1/runs` | Run list (cursor pagination: `limit` / `cursor` / `status` / `workflow`) |
| GET | `/api/v1/runs/stats` | Status counts and success rate |
| POST | `/api/v1/runs` | Create and start a run `{workflow, params, workflow_path, backend}` → 201 |
| GET | `/api/v1/runs/{run_id}` | Run detail (stages + steps + artifacts, nested) |
| POST | `/api/v1/runs/{run_id}/cancel` | Cancel a run (already finished → 409) |
| GET | `/api/v1/runs/{run_id}/rerun-plan?stage=&step=` | Rerun impact preview: the downstream steps that would be reset |
| POST | `/api/v1/runs/{run_id}/rerun` | Submit a step rerun `{stage, step, mode?}` → 202; `mode: "all"` (default) reruns the step and its downstream, `"only"` reruns the step alone |
| GET | `/api/v1/runs/{run_id}/input-forms` | Every step in the run with `inputs`, its field spec, and submitted values |
| GET | `/api/v1/runs/{run_id}/steps/{stage}/{step}/inputs` | Field spec and submitted values of one step |
| POST | `/api/v1/runs/{run_id}/steps/{stage}/{step}/inputs` | Submit inputs and release the step `{values:{...}}` (400 on validation failure, `details.errors` per field) |
| DELETE | `/api/v1/runs/{run_id}` | Delete a run (including files on disk; 409 while running) |
| GET | `/api/v1/runs/{run_id}/workflow` | The workflow snapshot this run actually used (text + `rev` + `sha256`) |
| GET | `/api/v1/runs/{run_id}/logs` | Historical logs (filter by `stage` / `step` / `level`) |
| GET | `/api/v1/runs/{run_id}/artifacts` | Artifact list |
| GET | `/api/v1/runs/{run_id}/artifacts/preview?path=` | Preview a text artifact |
| GET | `/api/v1/runs/{run_id}/artifacts/download?path=` | Download an artifact |
| GET | `/api/v1/runs/{run_id}/context` | Run context (filter by `stage` / `key` / `scope`, `truncate` bounds value length) → `{tree, flat, items}` |
| GET | `/api/v1/runs/{run_id}/context/{key}` | The full value of one context key (addressed by `stage` / `step` / `scope`) |
| GET | `/api/v1/runs/{run_id}/events` | Per-run SSE stream |
| GET | `/api/v1/system/events` | Global SSE stream |
| GET | `/api/v1/system/health` | Liveness probe (includes schema_version) |
| GET | `/api/v1/system/ready` | Readiness probe (database / schema / writability / backend) |
| GET | `/api/v1/system/info` | Boot handshake: build, `backend.effective`, `auth_required`, `credential_secret_configured`, `schema_version`, credential writability. One shape for every caller |
| GET | `/api/v1/system/inventory` | Deployment inventory — runtime settings, row counts, pool (redacted DSN), PID, Python / platform, ansible version and local modules, `key_id` (**system admin**) |
| GET | `/api/v1/system/metrics` | Metrics (**system admin**; `?format=prometheus` returns Prometheus text) |
| GET | `/api/v1/system/audit` | Audit log (filter by action / actor / target_id; scoped to the current application) |
| POST | `/api/v1/system/cleanup` | Run retention cleanup (dry_run by default; **system admin**) |
| GET | `/api/v1/system/cleanup/status` | Cleanup thread status and plan (**system admin**) |
| POST | `/api/v1/system/db/checkpoint` | Checkpoint the WAL |
| GET | `/api/v1/system/events/stats` | SSE queue depth (**system admin**) |
| GET | `/api/v1/credentials/status` | Encryption status / `key_id` / dependency availability |
| GET | `/api/v1/credentials/stats` | Total credentials, distribution by type |
| GET | `/api/v1/credentials` | Credential list (`q` / `type` / cursor pagination) |
| POST | `/api/v1/credentials` | Create a credential → 201 (duplicate name 409; **application admin**) |
| GET | `/api/v1/credentials/{name}` | Detail (secrets always `$encrypted$`) |
| POST | `/api/v1/credentials/{name}` | Update (sending `$encrypted$` back leaves that field untouched; **application admin**) |
| DELETE | `/api/v1/credentials/{name}` | Delete (409 when still referenced; **application admin**) |
| DELETE | `/api/v1/credentials/users/{username}/{name}` | Delete one person's personal credential, for offboarding or a leak (**system admin**; there is no read counterpart) |
| GET | `/api/v1/me/credentials` | My personal credentials (secrets always `$encrypted$`; owner = session) |
| POST | `/api/v1/me/credentials` | Add **or replace** one of mine → 201 created / 200 replaced. The name is the type (`name` in the body is ignored) |
| POST | `/api/v1/me/credentials/{name}` | Update one of mine (partial; `$encrypted$` keeps the stored value) |
| DELETE | `/api/v1/me/credentials/{name}` | Delete one of mine |
| GET | `/api/v1/me/credentials/status` | `?names=a,b` → configured / expired per name, for the Run dialog's pre-check |
| GET | `/api/v1/credential-types` | Credential types (readable by application members) |
| GET | `/api/v1/credential-types/{name}` | Type detail |
| POST | `/api/v1/credential-types` | Create a custom type → 201 (**system admin**: the type table is global) |
| POST | `/api/v1/credential-types/{name}` | Update a custom type (built-ins → 403; **system admin**) |
| DELETE | `/api/v1/credential-types/{name}` | Delete a type (built-in / in use → 403; **system admin**) |
| GET | `/api/v1/modules` | Custom module list (`?refresh=1` forces a rescan, includes `module_dirs`) — **system admin**: the inventory is the deployment's own code |
| GET | `/api/v1/applications` | Application list (with `workflow_source` / `workflow_rev` / `workflow_sync_error`) |
| POST | `/api/v1/applications` | Register an application `{id, name, secret?, workflow_repo?…}` → 201; with a repository it syncs once immediately |
| DELETE | `/api/v1/applications/{id}` | Delete an application (**system admin**); the built-in `default` is protected; 409 when runs / releases / schedules / credentials remain, `?force=true` to proceed; members, clients, credentials, history, and the disk directory go with it |
| POST | `/api/v1/applications/{id}/workflow-repo` | Configure / change the workflow git source (`repo` empty = back to the local directory) |
| POST | `/api/v1/applications/{id}/workflow-sync` | Manual sync: refetch the repository and pin `rev` (never pulled automatically before a run) |
| GET | `/api/v1/modules/{name}` | Module detail: DOCUMENTATION / EXAMPLES / RETURN + source (`?with_source=false` omits the source) — **system admin** |
| POST | `/api/v1/modules/reload` | Clear the cache and rescan — **system admin** |

> **No plaintext endpoint is exposed**: `GET` returns only the `$encrypted$` placeholder; reveal /
> decryption happens only inside the service and the engine, and is audited.

Every response carries `x-request-id` (also accepted from the `x-request-id` request header, for
cross-system tracing).

### Security and governance

- **Authentication**: two channels. Browsers use the `clearflight_session` cookie (`HttpOnly` +
  `SameSite=Lax`); machines use `Authorization: Bearer` (an application client token, or the
  constant-time compared `CLEARFLIGHT_AUTH_TOKEN`). Every `/api/**` path except health/ready/ping goes
  through this layer. Logout **revokes exactly the session this request used** (the middleware records
  the parsed token), so a gateway rewriting `Authorization` does not break logout.
- **CSRF double submit**: login/registration set both `clearflight_csrf` (**not** `HttpOnly` — the page
  must read it) and `clearflight_session`; a write request authenticated by cookie must send
  `X-ClearFlight-CSRF` equal to the cookie value. The value is per-session, so a leak cannot be
  exchanged for someone else's session. The constant `X-ClearFlight-CSRF: 1` is a compatibility slot for
  clients from 2.3 and earlier, controlled by `security.csrf_legacy_constant` (still accepted by
  default; set it to `false` once every client has moved).
- **The login response does not return the plaintext token** by default: the session travels only in
  the `HttpOnly` cookie, and `token` in the body is empty — otherwise a second copy of the same
  plaintext cancels out "the cookie protects against XSS theft". Non-browser clients (curl / CI / the
  test suite) that need it in `Authorization` just add a header:

  ```bash
  curl -s -X POST $HOST/api/v1/auth/login -H 'content-type: application/json' \
       -H 'X-ClearFlight-Return-Token: 1' -d '{"username":"admin","password":"..."}'
  ```

- **Security response headers**: `x-content-type-options: nosniff`, `x-frame-options: SAMEORIGIN`,
  `referrer-policy: same-origin`, plus a CSP containing only `frame-ancestors` / `base-uri` /
  `object-src` / `form-action` — no `script-src` / `style-src`, so the SPA that relies on inline
  scripts is not broken. The `frame-ancestors` entry covers deployments where a gateway strips
  `X-Frame-Options`; when a platform needs to iframe the UI, widen it to that platform's host.
  **`*` is dropped** (it means "any site may embed", and it also neutralises the `'self'` in the same
  string — 2.3.0 shipped with `'self' *` exactly like that); if only wildcards remain it falls back to
  `'self'`:

  ```yaml
  security:
    frame_ancestors: "'self'"      # default; if the embedder is https://panel.example.com use "'self' https://panel.example.com"
  ```

- **CORS off by default**: with `security.cors_origins` empty no `Access-Control-Allow-Origin` is sent
  (console and API are same-origin, so CORS is unnecessary). For an external dashboard, list concrete
  hosts, comma-separated; `*` means any origin, and credentials are then not allowed. Versions 2.3.0
  and earlier replied `*` whenever no operations token was configured, and echoed the caller's `Origin`
  on cookie-bearing requests.

- **Path allow-lists**: workflow paths, artifact paths, and playbook paths must all resolve inside
  `data_dir` / the workflow directory / `CLEARFLIGHT_TRUSTED_ROOTS`, ruling out traversal.
- **Quotas**: the concurrent-run ceiling is `CLEARFLIGHT_MAX_ACTIVE_RUNS`, the wait queue
  `CLEARFLIGHT_QUEUE_MAX`; exceeding either returns 429.
- **Rate limiting**: creating a run 30/min, other writes 120/min (sliding window per client IP).
- **Audit**: every write is recorded automatically (action / actor / target / outcome / request-id),
  and business actions add semantic entries such as `run.create` / `run.cancel` / `run.delete` /
  `release.create` / `release.cancel` / `release.delete`. Audit is isolated per application: a signed-in
  member sees only their own application's trail, while the operations token / system admin sees
  everything; sensitive query keys such as `application_secret` / `session` are recorded by name only.
- **Environment isolation**: a step subprocess does **not** inherit the service process's environment.
  Both backends pass only the basics that make a command run — `PATH` / `HOME` / `LANG` /
  timezone / proxy / CA certificates; `CLEARFLIGHT_*` is a platform-reserved namespace, so
  `CLEARFLIGHT_DB_URL`, `CLEARFLIGHT_SECRET_KEY` and `CLEARFLIGHT_AUTH_TOKEN` on the host never reach a
  child (even if named in `CLEARFLIGHT_ENV_PASSTHROUGH`). Business variables are allow-listed explicitly:

  ```bash
  CLEARFLIGHT_ENV_PASSTHROUGH=AWS_PROFILE,JAVA_HOME   # comma separated
  ```

  This is not fussiness: `env | sort > env.txt` plus `artifacts: [env.txt]` would turn the master key
  — or the database password inside `CLEARFLIGHT_DB_URL` — into an artifact, and whoever writes that
  step is already "a member of the same application", so artifact permissions cannot stop it. The
  policy lives in one place, `clearflight/core/child_env.py`; the local backend builds the child
  environment from it, and the ansible backend *replaces* `config.env` after `init_runner()`, because
  ansible-runner seeds that environment from `os.environ.copy()` and would otherwise hand the service's
  own variables to the play. That replacement keeps exactly four runner-written keys
  (`ANSIBLE_CALLBACK_PLUGINS`, `ANSIBLE_LOAD_CALLBACK_PLUGINS`, `ANSIBLE_STDOUT_CALLBACK`,
  `AWX_ISOLATED_DATA_DIR`): they wire up the callback that produces the step result, and dropping
  them leaves the step with no `runner_on_*` event, so it gets re-executed on the local backend
  while the run still reports success. Every other `ANSIBLE_*` / `AWX_*` key from the runner's
  config — cache paths, host-key checking, `ANSIBLE_VAULT_PASSWORD_FILE` — is executor
  configuration a step never sees. The one deliberate addition is `ANSIBLE_NO_TARGET_SYSLOG=True`,
  injected by the ansible backend so `AnsibleModule` does not write `Invoked with ...` to the
  host's journald/syslog; a step can override it in `env:` if a module needs target syslog output.
  The module search path follows the same rule: it is passed to ansible as `-M` in
  `<pdd>/env/cmdline`, not as `ANSIBLE_LIBRARY`, so a custom-module step can call the module
  without being able to read where the deployment lives.
  `CLEARFLIGHT_*` is likewise a reserved namespace: the child may only receive an explicit
  whitelist of engine/credential injections; an unclassified one fails the step rather than
  being silently passed on.
- **SSE / downloads no longer put the token in the URL**: sessions are cookies, and `EventSource` plus
  `<a download>` carry them automatically on same-origin requests, so `?session=` is gone. Only the
  application access key (`?application_secret=`) still travels in the query, because `EventSource`
  cannot set headers; the application's own access log omits the query and audit is redacted, but **a
  reverse proxy records the full URL by default** — deployments must disable query logging for these
  two paths:

  ```nginx
  map $uri $loggable {
      ~^/api/v1/.*/events$    0;
      ~^/api/v1/.*/download$  0;
      default                 1;
  }

  access_log /var/log/nginx/access.log combined if=$loggable;
  ```

  Otherwise tenant keys and 7-day session tokens sit in proxy logs for a long time (usually a wider
  exposure surface than the application database itself).

- **The execution user is a shared trust domain**: every step runs as the same `clearflight-runner`, and
  there is no per-run file isolation in the code — concurrent runs on one instance can read each
  other's workspaces. That means **do not give "can submit a workflow" to people you do not trust**.
  Hard isolation needs containers or a per-run user (not provided in this version).

---

---

## Automation integration (API clients)

CI and scripts need to maintain components and start releases without a human signing in for a session
token. Each application can issue a `client_id` + `client_secret` pair:

- **One is generated when the application is created** (named `default`), and
  `client.client_secret` in the response appears exactly once
- Afterwards, create / rotate / revoke them under "Integration credentials" on the application card —
  one client per purpose

```bash
BASE=http://127.0.0.1:8899

# 1. Exchange for a token (valid for 1 hour)
TOKEN=$(curl -s -X POST $BASE/api/v1/auth/client-token \
  -H 'Content-Type: application/json' \
  -d "{\"client_id\":\"$CLIENT_ID\",\"client_secret\":\"$CLIENT_SECRET\"}" \
  | jq -r .access_token)

# 2. First confirm who this token resolves to (touches no business data)
curl -s $BASE/api/v1/auth/me -H "Authorization: Bearer $TOKEN"
# {"username":"client:ci","apps":[{"id":"5389…","role":"admin"}],"is_system_admin":false}

# 3. Call the Open API like an admin
curl -s -X POST $BASE/api/v1/components \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"payment-api","display":"Payment API","pipelines":[{"name":"ci.release-pipeline"}]}'

curl -s -X PUT $BASE/api/v1/components/payment-api \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"owner":"payment-team","default_version":"1.4.0"}'
```

**Both ways of sending the token are accepted** (registered in OpenAPI as `bearerAuth` /
`clearflightToken`):

| Header | When to use it |
|---|---|
| `Authorization: Bearer $TOKEN` | The default, standard way (curl / CI / SDKs all do this) |
| `X-ClearFlight-Token: $TOKEN` | **When a gateway in front rewrites `Authorization`** (see below) |

> **Deployments behind a gateway that rewrites `Authorization`**: some managed platforms / reverse
> proxies overwrite this header with their own JWT (observed: a 43-character session token leaving the
> browser arrives as a 379-character platform JWT). The server never sees `cfc1.` at all and answers 401
> `Please sign in first` — which looks like "token support was never built", when in fact the header was
> swapped in transit.
> Send the same token in `X-ClearFlight-Token` instead; `/auth/me` is the fastest way to check:
> ```bash
> curl -s $BASE/api/v1/auth/me -H "X-ClearFlight-Token: $TOKEN"
> ```
> A 401 body lists which channels were present (`details.channels`) and offers a hint (`details.hint`),
> so you no longer have to guess.

**Semantics**: holding the `client_secret` is equal to being **the application's admin**. It can create
and edit components, start releases, and read logs; sending a different `x-application-id` to reach
another application gets an immediate 403 — the token pins its application and does not consult the
membership table.

| Property | Meaning |
| --- | --- |
| Lifetime | 1 hour (`ttl` may be 60–86400) |
| Revocation | Deleting the client **invalidates already-issued tokens immediately** (status is re-checked on every validation) |
| Rotation | Changing the secret invalidates the old one at once; already-issued tokens still work until they expire |
| Storage | Only `sha256(secret)` and a 6-character hint are stored; the plaintext is returned once |
| Rate limiting | Same as login (60/min per IP + 10/min per IP+client_id) |

**How it differs from the "access key"**: `applications.secret` (the "Rotate secret" button on the card) is
an **access threshold** — reaching an application that has a key configured requires
`X-Application-Secret`, and it represents nobody's permissions; an API client is an **identity**. They
are deliberately not shared, so "holding the access key" does not mean "holding admin".

`CLEARFLIGHT_AUTH_TOKEN` remains the highest operations channel (across all applications) — suitable for
running the platform itself, not for handing to a team's CI.

---

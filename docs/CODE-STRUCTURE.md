# Code structure (2026-11-22)

> For onboarding and review. Besides the directory layout it says "to change X, look here", plus what I think is worth working on.

## 1. One page overview

**Single process**: FastAPI serves both the API and the static UI, PostgreSQL stores state; workflows and custom modules are files on disk, components and releases are rows.
(Multiple instances are supported since 2.15: state, workflow snapshots and run logs are in PostgreSQL and exclusion uses leases; declared artifacts use the configured local/GCS store; missing workspaces are rebuilt on demand; each instance reconciles its `cf-<app_id>` accounts from the database mapping.)
**Zero-build front end**: native ES modules, no bundler, no npm dependencies — refresh after editing.

```
browser web/ (native ESM)
   │  fetch /api/v1/*
   ▼
api/            routes + Pydantic schemas + middleware (identity, rate limiting, error envelope)
   ▼
services/       business use cases: releases, runs, components, credentials, policy, cleanup…
   │
   ├──> engine.py + backend_*.py     execution core (DAG, retries, privilege drop, ansible)
   ▼
repositories/   the only layer that writes SQL directly
   ▼
core/           config, logging, security, encryption, metrics, migrations
```

Size (counted at `1.0.0-beta`):

| Area | Files | Lines | Note |
| --- | ---: | ---: | --- |
| `clearflight/` backend | 126 | 34,706 | including 907 lines of migrations |
| `web/` front end | 41 | 21,952 | JS 18,883 + CSS 2,780 + 289 HTML |
| `tests/` | 113 | 33,237 | 1,581 cases |
| `modules/` | 9 | 5,063 | 8 custom modules + the template |
| `examples/` | 11 | 2,174 | 5 reference pipelines + quickstart + SDK script + README + 2 playbooks + 1 evidence template |

Tests / backend ≈ **0.96**, which is heavy for most projects and reasonable for one whose core is
orchestration semantics (the suite spends most of its time proving that the wrong thing is refused).

---

## 2. Directory tree

```
clearflight/
├── config.yaml                 system configuration (env > file > default)
│
├── clearflight/                          backend
│   ├── api/                    6.7k  HTTP layer
│   │   ├── app.py              application factory: middleware, exceptions, routes, static hosting
│   │   ├── deps.py             identity resolution, rate limiting, service injection
│   │   ├── errors.py           unified error envelope
│   │   ├── routers/            16 router modules (applications / clients / components /
│   │   │                       component-templates / control / credentials / ledger-templates /
│   │   │                       modules / my-credentials / releases / roles / runs / schedules /
│   │   │                       system / users / workflows)
│   │   └── schemas/            15 Pydantic modules
│   │
│   ├── services/               10.0k  business layer (26 files; includes uid_reconcile.py)
│   ├── repositories/           4.2k  data access (19 files)
│   ├── migrations/             1.3k  one complete DDL (PostgreSQL dialect) + m0002+ incremental migrations
│   ├── core/                   2.8k  config / DB / logging / security / encryption / metrics / privilege drop
│   │
│   ├── engine.py               3,766 execution core (DAG, re-run, state machine, variables, events)
│   ├── backend_local.py          966 built-in executor (17 modules + the custom module protocol)
│   ├── backend_ansible.py        692 ansible-runner ad-hoc backend
│   ├── schema.py                 868 Workflow model and validation
│   ├── components.py             410 component registry model
│   ├── modules.py                custom module discovery and metadata
│   ├── templating.py             Jinja2 rendering
│   ├── artifacts.py              artifact collection
│   ├── events.py                 SSE event bus
│   ├── logstore.py               run logs (PostgreSQL first, local JSONL fallback)
│   ├── redact.py                 sensitive value redaction
│   └── credential_catalog.py     built-in credential types
│
├── web/                        front end
│   ├── index.html
│   ├── css/                    tokens / base / components (2,150 lines in one file)
│   └── js/
│       ├── app.js               shell: navigation, application switching, route dispatch
│       ├── api.js               HTTP wrapper + 401 broadcast
│       ├── auth.js              identity state (user / apps / role)
│       ├── dom.js               h() / mount
│       ├── components.js        shared UI component library (Modal, Toast, Table…)
│       ├── router.js            hash route table
│       ├── store.js             global state
│       ├── params-form.js       generate the parameter form from a schema
│       ├── schema-form.js       render a component template's fields (11 field types)
│       ├── i18n/                English source strings + 1,490 translations each (zh-CN / zh-TW)
│       └── pages/               17 pages
│
├── modules/                    custom modules (docker_build / sonar_scan / sonar_gate / …)
├── examples/                   5 reference pipelines + README/SDK script (nothing reads them at runtime)
├── tests/                      113 files
└── docs/                       the reference documents, including this file
```

---

## 3. Backend layering

### 3.1 Responsibilities per layer

| Layer | What it should do | What it should not do | Typical file |
| --- | --- | --- | --- |
| `api/` | Parse requests, authenticate, call services, serialise | Write SQL, branch on business rules | `routers/releases.py` |
| `services/` | Use-case orchestration, transaction boundaries, audit | Know about HTTP status codes | `services/releases.py` |
| `repositories/` | SQL, row ↔ dict | Business decisions | `repositories/runs.py` |
| `core/` | Cross-cutting capabilities | Depend on upper layers | `core/security.py` |
| Execution core | DAG scheduling, module invocation, state machine | Handle HTTP | `engine.py` |

Measured: no dependency direction is inverted — `services/` does not import `api/`, and `repositories/` does not import `services/`. The only intra-layer reference is `services/components.py → services/versions.py`, which is reasonable.

### 3.2 To change something, open this file

| What you want to do | Start here |
| --- | --- |
| Add an API | `api/routers/xxx.py` + `api/schemas/xxx.py` + registration in `api/app.py` |
| Add a business action | `services/xxx.py` |
| Add a table | a new `migrations/m000N_*.py` (incremental + idempotent; `m0001` is frozen) + `repositories/xxx.py` + `repositories/__init__.py` |
| Add a component field type | `services/component_templates.py` (`FIELD_TYPES` / `_normalise_field` / `_check_value`) + the control in `web/js/schema-form.js` + three i18n dictionaries (`typeLabel()` looks the name up) |
| Change what a template may do to existing components | `services/component_templates.py: diff_fields / _blocking / check` |
| Add an evidence source, or change how one resolves | `services/ledger_templates.py` (`SOURCES` / `_resolve_field` / `_SourceData`) + the option list in `web/js/pages/ledger-templates.js` + three i18n dictionaries. The browser must not re-derive a value — the preview calls `POST /ledger-templates/preview` |
| Change step execution semantics (retry, timeout, dependencies) | `engine.py` (`_run_steps` / `_rerun` / `dependent_steps`) |
| Add a built-in module | the `MODULES` table in `backend_local.py` |
| Write a custom module | put a single file in `modules/`, following `_template.py` |
| Change workflow fields | `schema.py` |
| Change authentication / rate limiting | `api/deps.py`, `core/security.py` |
| Change release validation | `services/policy.py` (pure functions) + `services/control.py` (levels and caching) |
| Add a page | `web/js/pages/xxx.js` + `router.js` + navigation in `app.js` + three i18n dictionaries |

### 3.3 Call chain of one release

```
POST /api/v1/releases
  └─ api/routers/releases.py           parameter validation (does the component exist? is the version valid?)
      └─ services/releases.py          assemble parameters → call RunService
          └─ services/runs.py          policy validation (control.enforce), quotas,
              │                        write the release row + the runs row
              └─ engine.submit()       asynchronous execution in the thread pool
                  ├─ schema loads the workflow (or the run snapshot)
                  ├─ DAG layering → parallel stage execution
                  ├─ per step: _pick_backend → backend_local / backend_ansible
                  ├─ artifacts: artifacts.py → var/runs/<id>/artifacts/
                  ├─ logs: logstore.py → var/runs/<id>/run.jsonl
                  └─ events: events.py → SSE
```

---

## 4. Front end

| File | Lines | Responsibility |
| --- | ---: | --- |
| `js/app.js` | 922 | Shell: navigation, application switching, route dispatch, identity refresh |
| `js/api.js` | 601 | Request wrapper, error normalisation, 401 broadcast |
| `js/auth.js` | 119 | `authState`, `isAdmin()`, `isSystemAdmin()`, `personName()` |
| `js/dom.js` | 208 | `h()` creates nodes, `mount()` replaces children |
| `js/components.js` | 1,661 | Shared UI components (Modal / Toast / Card / EmptyState / Table…) |
| `js/pages/*.js` | 10,381 | 17 pages |
| `css/components.css` | 2,150 | All component styles |
| `js/i18n/*.js` | 3,448 | `en.js` is the source (keys are the English strings); `zh-CN` / `zh-TW` carry 1,490 translations each |

The mapping between pages and backend resources is direct: `components.js ↔ /components`, `releases.js ↔ /releases`, `run-detail.js ↔ /runs/{id}`.
The only "page ≠ resource" case is `control.js`, which maps to `/control` (the system-level policy) while its navigation entry is visible to system administrators only.

---

## 5. Disk and database

```
var/
├── secret.key           credential encryption key (generated when CLEARFLIGHT_SECRET_KEY is unset)
├── client_token.key     token signing key (generated when CLEARFLIGHT_CLIENT_TOKEN_KEY is unset)
├── logs/                service logs (rotated)
├── runs/<run_id>/
│   ├── run.jsonl        local/fallback run log (authoritative stream is `run_logs`)
│   ├── workflow.yml     snapshot cache (authoritative copy is `runs.workflow_yaml`)
│   ├── artifacts/       artifacts
│   └── credentials/     0600 temporary credentials, deleted when the run ends
├── workspaces/<run_id>/ the step working directory
├── apps/<app_id>/       workflows / components of non-default applications
└── trash/               staging area for deleted runs
```

The 26 database tables by responsibility:

| Group | Tables |
| --- | --- |
| Tenancy and identity | `applications`, `application_members`, `users`, `user_sessions` |
| Execution | `runs`, `stage_runs`, `step_runs`, `run_contexts`, `run_logs`, `artifacts`, `step_reports` |
| Releases | `releases`, `release_ledger_columns` |
| Components | `components`, `component_pipelines`, `component_templates`, `ledger_templates` |
| Credentials | `credential_types`, `credentials` |
| Roles | `application_roles`, `application_member_roles` |
| Integration | `application_clients`, `schedules` |
| Governance | `workflow_templates`, `audit_logs` |
| Bookkeeping | `schema_migrations` |

**Two kinds of file that are the truth**: the workflows in an application's workflow directory and `modules/*.py` (custom modules). Editing either takes effect on the next read. **Components are rows**, not files: they are created through the UI or the API and stored in `components` / `component_pipelines`. `examples/` is reference material — no application reads it at runtime, and nothing installs it.

---

## 6. Tests

| File | Lines | Coverage |
| --- | ---: | --- |
| `test_api.py` | 858 | Full HTTP path, error codes, authentication |
| `test_credentials.py` | 800 | Encryption, injection, rotation |
| `test_modules.py` | 558 | Module discovery and protocol |
| `test_contexts.py` | 506 | register variables and scoping |
| `test_releases.py` | 528 | Release evidence and status sync |
| `test_rerun*.py` | 1,272 | Re-runs and downstream reset (four files, boundary cases) |
| `test_control.py` | 351 | Policy evaluation, gates, permission matrix |
| `test_migrations.py` | 236 | Migration idempotency and backfill |
| `test_config_file.py` | 241 | Config precedence, errors, redaction |
| `test_frontend_static.py` | 291 | `t` shadowing and string misuse |

How to run: `python -m pytest tests -q` (about 15 minutes on 8 cores -- the suite starts a real
database per case, and 1,581 cases is a lot of databases). The browser layers are the slow half,
which is why CI gives them a job of their own.

The per-file table above is indicative, not exhaustive: `tests/` is 109 test modules, and the
fastest way to see the current shape is `python -m pytest tests --collect-only -q | tail -1`.

---

## 7. Review: what I think is worth addressing

### 7.1 Structural problems

**① `engine.py` is 2,262 lines and the biggest hotspot**
It carries DAG layering, parallel scheduling, step execution, retry/timeout, `when` evaluation, register variables, re-run reset, state-machine convergence, events and metrics, and privilege dropping.
Being one file means every change requires a long read, and it makes logic like "re-run" hard to test in isolation (the existing tests can only go end to end).
Suggestion: split into `engine/scheduler.py` (layering and parallelism), `engine/executor.py` (a single step), `engine/rerun.py` (dependency closure and reset), `engine/context.py` (variables and ctx), leaving `engine.py` as a facade. The biggest payoff, but also the biggest risk; best done once CI exists.

**② The domain model is scattered at the top level**
`schema.py` (workflow), `components.py`, `modules.py` sit alongside `services/` and `repositories/`. They are really the domain layer, and their current position makes them look like "shared utilities". Suggestion: move them to `clearflight/domain/` and use `from clearflight.domain.schema import Workflow` instead of `from clearflight.schema import Workflow`. A pure move, low risk, but it touches many imports (about 30).

**③ Two different "components" share a name**
`web/js/components.js` (the UI component library, 1,117 lines) and `web/js/pages/components.js` (the components page, 980 lines) differ only by a directory. A newcomer looking for "the components page" will almost certainly go wrong. Suggestion: rename the UI library to `ui.js` or `widgets.js`.

**④ `backend_local.py` is 966 lines and now holds more than the executors**
It carries the built-in module table, the module invocation plumbing (`_run_module_file`, `_pump`,
`_stream`) and the run-context wiring. The next module that needs a new helper will push it past
1,000 lines, at which point "where does a step actually start" stops being answerable from the file
name. Suggestion: split the plumbing (`backends/runner.py`) from the module table
(`backends/modules.py`), and keep `backend_local.py` as the thin adapter the engine calls.

**⑤ `css/components.css` is 1,199 lines in one file**
Tokens are already separated, but all component styles remain in one file with a large conflict surface. It could be split into `layout / form / card / table / page-*`.

### 7.2 Consistency problems

- **The four `workflow_*` files have very close names**: `workflows.py` (discovery/loading), `workflow_source.py` (local or git), `workflow_sync.py` (clone), `workflow_snapshot.py` (runtime snapshot). The responsibilities are clear, but you have to read the comments to tell them apart. Suggestion: `workflow_source.py` → `workflow_origin.py`, or merge the last three into one `workflow_git.py`.
- **17 module implementations flattened into 807 lines in `backend_local.py`**: each module is one function, and the file is close to "one file holding a small library". Further modules should be split by category (`backends/local/files.py`, `commands.py`, `net.py`).
- **`services/credentials.py` is 799 lines**: types, instances, encryption and injectors are crammed together; it can be split into `credentials/types.py` + `credentials/runtime.py`.

### 7.3 Gaps

| Missing | Impact | Suggestion |
| --- | --- | --- |
| Static analysis | flake8 covers `clearflight/`, `modules/` and `tests/`, but nothing checks the JS | eslint (or `node --check` per file) in CI |
| Front-end unit tests | Page logic is only tested end to end in Chromium, which is slow and coarse | vitest at least for `api.js` / `store.js` / `params-form.js` |
| Front-end unit tests | Page logic is only tested by hand with Playwright | Add vitest at least for `api.js` / `store.js` / `params-form.js` |
| Type checking | No mypy beyond Pydantic | Start with mypy on `services/` and `repositories/` |
| Backup/restore | Only the WAL checkpoint | `af db backup/restore` (already in the backlog) |

### 7.4 What is done well (do not lose it while refactoring)

- Error handling goes through `services/errors.py` uniformly; the API layer only maps, and `engine.py` has exactly one raw exception
- There is a single DDL plus checksum; `test_migrations.py` asserts the complete set of tables and indexes (a missing table would otherwise only surface at runtime)
- Sensitive values go through one `redact.py`; credentials only ever appear in 0600 temporary files and the child process environment
- Front-end i18n keys are the Simplified Chinese source, a missing entry falls back to the key rather than blank, and there is a coverage test
- `services/policy.py` is pure functions, so rules can be unit-tested without starting the service

---

## 8. If you start working, the suggested order

1. **The `clearflight/domain/` move** (half a day): pure moves, fix imports, run tests
2. **Rename the front-end `components.js`** (ten minutes): removes the biggest naming ambiguity
3. **Split `engine.py`** (2–3 days): CI is in place now, so cut along `scheduler / executor / rerun / context`
4. **Split `backend_local.py`** (one day): runner plumbing out of the module table, before it passes 1,000 lines
5. **Split the CSS** (half a day): can run in parallel with 4

The first two together take one day and significantly reduce the cognitive cost of every later change.

---

## Layers

```
clearflight/
  core/          infrastructure: config / pool and migrations / structured logging / security / metrics
    config.py      env vars + config.yaml → Settings (reloadable, derives every path)
    config_file.py config.yaml loading, caching, type validation and provenance tracking
    db.py          bounded connection pool + schema_migrations log + idempotent migrations
    logging.py     JSON file logging + console logging, request-id / run-id context
    security.py    Bearer auth, path allow-lists, quotas, sliding-window rate limiting
    metrics.py     counter / histogram / gauge + Prometheus text output
  migrations/   m0001_initial (frozen baseline: 22 tables + 39 indexes) + m0002+ incremental migrations (latest m0014)
  components.py   component model and load-time validation (also used to read the bundled examples)
  modules.py      custom module model and discovery (modules/*.py|*.sh, AST-extracted docs + fingerprint cache)
  repositories/   data access layer (Repository / DAO), field allow-lists against injection
    runs.py        RunRepository / StageRepository / StepRepository (cursor pagination, batch queries)
    artifacts.py   artifact persistence, type sniffing, path traversal protection
    audit.py       audit log (a write failure never affects the main flow)
  services/       business layer: permission and quota checks, detail assembly, audit trail
    runs.py workflows.py cleanup.py errors.py
    components.py  component scanning (directory fingerprint cache) + version suggestions
    releases.py    releasing: component + version + environment → one run + one evidence row
    versions.py    version inference (never raises)
  api/           HTTP layer: uniform error envelope, request-context middleware, pydantic schemas
    app.py routers/ schemas/ deps.py errors.py
  engine.py       scheduling engine: stage DAG / step dependency layers / when / retries / timeout / register / context / state machine
  events.py       event bus (per-run delivery + a global stream)
  logstore.py     run logs: PostgreSQL `run_logs` first, local JSONL fallback/rotation
  backend_ansible.py / backend_local.py   execution backends
  artifacts.py templating.py schema.py

web/               zero-build single-page UI (design tokens + components + routing + incremental rendering)
modules/           custom modules (extension point): clearflight_hello / clearflight_http_check /
                   clearflight_version_bump / clearflight_sonar_scan / clearflight_sonar_gate /
                   clearflight_docker_build / clearflight_jenkins_executor /
                   clearflight_jenkins_log_extract / clearflight_python_script / _template
examples/          reference workflows and playbooks (copy one out to use it)
tests/             unittest cases (schema / engine / migrations / API / credentials / modules / context)
```

Request path: `middleware (auth · request-id · audit · metrics) → router (schema validation) → service (quota · audit) → repository (SQL)`.

---

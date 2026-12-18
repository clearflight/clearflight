# Operations: database, retention and configuration

> Database design, retention, and every configuration knob (`config.yaml` and the
> `CLEARFLIGHT_*` environment variables). Extracted from `README.md` in 3.3.0.

---

## Database design

PostgreSQL 15+ (`CLEARFLIGHT_DB_URL`, default `postgresql://127.0.0.1:5432/clearflight`), 25 tables,
`schema_version = 10`. The baseline `clearflight/migrations/m0001_initial.py` has been
**frozen** since 2.15.2 (it is the creation script for every 2.15.x database, and any change to its
checksum makes it mismatch), so all later schema changes go through incremental migrations
(`m0002_attempt_clock.py` through `m0010_scm_credential_rename.py`; the list and what each one adds is in
`docs/UPGRADE.md`). The dialect is native PostgreSQL: identity
columns, `BIGINT`, `CHECK (x::jsonb IS NOT NULL)`.

Three deliberately old-looking shapes are API contracts, not leftovers:

- timestamps stored as `TEXT` (ISO-8601, `+00:00`) — leases, gate deadlines, and pagination cursors all
  rely on "string comparison equals time comparison", and the front end shows the stored text verbatim;
- booleans stored as `INTEGER CHECK (x IN (0,1))` — the API returns `1`/`0` and the front end compares
  against that;
- JSON stored as `TEXT` — no query filters on internal JSON fields, so storing the text keeps a
  serialisation boundary off both read and write paths.

### Tables

| Table | Meaning | Key constraints |
|---|---|---|
| `runs` | One run | `status CHECK IN (pending,running,success,failed,canceled)`; `params_json CHECK(json_valid)`; `duration_ms >= 0`; scheduling state `phase CHECK IN (created,prepared,executing,finalizing,finished)` / `owner` + `lease_until` (lease) / `cancel_requested` / `timed_out` |
| `stage_runs` | Stage instance | `UNIQUE(run_id,id) / (run_id,name) / (run_id,position)`; `FK(run_id) → runs ON DELETE CASCADE` |
| `step_runs` | Step (one module execution) | `UNIQUE(stage_id,name) / (stage_id,position)`; `FK(run_id,stage_id) → stage_runs(run_id,id) ON DELETE CASCADE`; `attempt >= 1`; gate `gate_deadline` (empty = wait forever) / `approved_at` + `approved_by`; `owner` + `lease_until` record the executor, which is how a crash is later identified as "this step was cut off" |
| `artifacts` | Artifacts | `UNIQUE(run_id, rel_path)`; `kind CHECK IN (text,image,archive,binary)`; three composite foreign keys with cascade delete |
| `releases` | Release evidence | `status CHECK IN (pending,running,success,failed,canceled)`; `run_id UNIQUE` (one run maps to one release); `FK(run_id) → runs ON DELETE SET NULL`; `params_json CHECK(json_valid)`; `tags_json` (2.18.0, JSON text of the tag array, `CHECK(jsonb_typeof(...)='array')`); `stage_total/stage_done` progress snapshot |
| `release_ledger_columns` | Stage column layout of the release evidence table (order / label / visibility), one set per application | `PRIMARY KEY(application_id, name)`; `UNIQUE(application_id, position)`; `visible CHECK IN (0,1)` |
| `step_reports` | Step report (`clearflight.report.json`): a one-line verdict plus fields, each field optionally green/amber/red | `PRIMARY KEY(run_id, stage_id, step_id)`; `step_id=''` means a stage-level verdict declared on `stage.artifacts`; `fields_json CHECK(json_valid)`; two foreign keys with cascade delete; **no status column** (the verdict belongs to fields only) |
| `run_contexts` | Run context (register results + initial vars + manual input values) | `UNIQUE(run_id, scope, stage, step, key)`; `scope CHECK IN (var,step,input)`; `status CHECK IN ('',success,failed,skipped,canceled,ignored)`; `value_json CHECK(json_valid)`; `FK(run_id) → runs ON DELETE CASCADE` |
| `application_roles` | Application role definitions | The built-in admin/developer live here too (`builtin=1`) |
| `application_member_roles` | Member × custom role | Composite foreign keys, cascade cleanup when a member is removed |
| `schedules` | Schedules | Index on `next_run_at`; CAS claim prevents double firing |
| `application_clients` | API clients | `secret_hash` stores sha256 only; a non-null `revoked_at` means revoked |
| `audit_logs` | Audit | `outcome CHECK IN (success,denied,failure)`; `details_json` validated as json |
| `workflow_templates` | Platform release standard (Control), **a global singleton** | `UNIQUE(scope_key)` — currently fixed at `global`, so "exactly one" is enforced by the database; `enforcement CHECK IN (off,warn,block)` |
| `system_bootstrap` | First-registration gate, **a single row** | `PRIMARY KEY(id)` + `CHECK (id = 1)` — the first `INSERT ... ON CONFLICT DO NOTHING` wins, so concurrent first registrations produce exactly one system administrator |
| `component_templates` | An application's own field schema for its components (3.2.0) | `UNIQUE(application_id, name)`; `fields_json` holds the ordered field list; `fields_version` / `rev` / `mtime_ns` for optimistic locking; `CHECK (rev >= 1)` |
| `ledger_templates` | How one pipeline's runs are read (3.3.0): ordered sections + fields, no values | `UNIQUE(application_id, name)` and `UNIQUE(application_id, workflow)` — **one ledger per pipeline, and no application-wide fallback**; `CHECK (workflow <> '')`; `sections_json` / `fields_json` are jsonb arrays; `fields_version` / `rev` / `mtime_ns` as above |

`components` also carries `template_id` (FK → `component_templates` `ON DELETE RESTRICT`, so a
template in use cannot be deleted by accident) and `custom_json TEXT NOT NULL DEFAULT '{}'` with a
`CHECK (jsonb_typeof(...) = 'object')` declared `NOT VALID` — the constraint applies to new writes
without a full table scan at upgrade. `template_id IS NULL` plus an empty object is exactly what a
3.1.0 row looks like, so the feature is additive: existing components behave unchanged.
`build_file` (m0009) is the repository-relative path of the build file; the release dialog reads it
on the chosen branch to suggest the version. The base name decides how the text is parsed (a path in
a subdirectory behaves like the same name at the root):

| Build file | Version comes from |
| --- | --- |
| `package.json`, `composer.json`, `manifest.json`, `bower.json` | top-level JSON `version` |
| `pom.xml` | `<project><version>`; `${revision}` resolves from `<properties>` |
| `build.gradle`, `build.gradle.kts` | `version = "1.2.3"` (Groovy or Kotlin DSL) |
| `gradle.properties` | `version=1.2.3` |
| `Cargo.toml` | `version` in `[package]` / `[workspace.package]` |
| `pyproject.toml` | `version` in `[project]` / `[tool.poetry]` / `[tool.pdm]` |
| `setup.py`, `setup.cfg` | `version = "1.2.3"` (`[metadata]` only, for the cfg) |
| `Chart.yaml`, `pubspec.yaml` | top-level `version:` (`appVersion:` is ignored) |
| `*.csproj`, `*.fsproj`, `*.vbproj` | `<Version>`, else `<VersionPrefix>` |
| `Dockerfile`, `Containerfile`, `Dockerfile.*` | `LABEL version=` |
| `version`, `version.txt`, `version.yml`, `version.yaml`, `VERSION` | first non-empty line |

Anything else is not guessed: the dialog reports that no version was found and the user types it.
`go.mod` carries no version at all — Go projects are versioned by tag, which the tag list already
suggests.
`applications.scm_credential` (m0010) is the application's one SCM credential name (renamed from
`workflow_credential`): workflow sync and the component refs / build-file reader both use it to
authenticate their git calls, so there is no system-level git credential.
| `schema_migrations` | Migration log | `version` primary key + `checksum`; a changed DDL refuses to start |

The unique key is the four-tuple rather than `(run_id, key)`: two stages using the same step / register
name each keep their own row, and the flat view takes the row with the greatest `seq` as "latest" —
one row per key also means concurrent writes from parallel steps have no lock contention by design.

40 indexes, grouped by purpose:

| Purpose | Indexes |
| --- | --- |
| Run list and scheduling | `ix_runs_created`, `ix_runs_app_created`, `ix_runs_app_seq` (cursor pagination), `ix_runs_status`, `ix_runs_workflow_created`, `idx_runs_sched ON runs(status, lease_until)` (finding claimable runs) |
| Run detail | `ix_stages_run_position`, `ix_steps_run_status`, `ix_steps_stage_position`, `idx_steps_gate ON step_runs(status, gate_deadline)` (scanning expired gates) |
| Artifacts and reports | `ix_artifacts_run_created`, `idx_step_reports_run` |
| Release evidence | `ix_releases_created`, `ix_releases_app_component_seq` (latest release of a component), `ix_releases_component_created`, `ix_releases_status_created`, `ix_releases_env_created`, `idx_ledger_cols_app_pos` |
| Run context | `ux_run_contexts_slot` (unique per slot, also prevents duplicates), `ix_run_contexts_flat` (max seq per key), `ix_run_contexts_stage` (filter by stage) |
| Credentials | `ix_credentials_created`, `ix_credentials_app_created`, `ix_credentials_type`, `ix_credentials_type_name`, `ix_credential_types_created`, `ix_credential_types_kind_created` |
| Audit | `ix_audit_created`, `ix_audit_action_created`, `ix_audit_app_id` |
| Applications and members | `idx_app_clients_app`, `idx_app_members_user`, `idx_member_roles_role`, `idx_components_app`, `idx_component_pipelines_pos`, `idx_component_templates_app`, `idx_components_template` (which components follow a template, for the usage count and the impact check) |
| Schedules / sessions / standards | `idx_schedules_app`, `idx_schedules_due`, `idx_user_sessions_user`, `idx_user_sessions_expires`, `idx_wf_templates_scope` |
| Release evidence | `idx_ledger_templates_app` (listing one application's evidence templates; the "which template does this workflow have" lookup rides the `UNIQUE(application_id, workflow)` constraint) |

### Connections and migrations

- **Pool**: 8 connections per process by default, running on `autocommit`, with `transaction()` issuing
  explicit `BEGIN`/`COMMIT`; `VACUUM (ANALYZE)` runs periodically from the cleanup task and can be
  triggered with `POST /api/v1/system/db/maintain`.
- **Placeholders**: always `%s` (psycopg style). A literal `%` in SQL text is `%%`; a `%` passed as a
  **parameter value** (a `LIKE` pattern such as `'%foo%'`) needs no escaping.
- **Migrations**: the `m0001_initial` baseline is frozen; new columns / indexes go into `m0002+`
  (incremental only, must be idempotent). `schema_migrations` records each version's checksum, so a
  database created by a different version fails at startup rather than at the first INSERT with
  "column does not exist". 2.15.2's `m0002` is the precedent — `ALTER TABLE runs ADD COLUMN IF NOT
  EXISTS attempt_started_at …`, upgrading old databases in place without losing rows. Changes that
  **cannot** be expressed incrementally (rename, retype, drop) are still "edit the baseline + rebuild",
  and must be written up in `docs/UPGRADE.md`.
- **Concurrency**: the migration transaction takes `pg_advisory_xact_lock` at the start, so two instances
  cold-starting together still have only one creating tables.
- **Case sensitivity**: `LIKE` becomes `ILIKE`. SQLite's `LIKE` is case-insensitive for ASCII;
  PostgreSQL's is not.
- **Ordering**: there is no `rowid`. `runs.seq` / `releases.seq` are identity columns carrying cursor
  pagination and "who updated within the same microsecond"; `created_at` is not used because strings
  with a timezone offset are only ordered within one timezone.

### Retention

A background cleanup thread runs every `CLEARFLIGHT_CLEANUP_INTERVAL_HOURS`: it deletes runs older than
`retention_days` and trims the total to `retention_max_runs` (also removing run directories,
workspaces, and log files on disk). Before a run is deleted its terminal state is frozen into the
`releases` snapshot, so **the release evidence stays complete and readable after the run is cleaned up**.
`GET /api/v1/system/cleanup/status` previews the plan, and
`POST /api/v1/system/cleanup?dry_run=true` looks without deleting.

---

---

## System configuration (config.yaml)

System-level configuration lives in `config.yaml` at the project root: no pile of environment variables
to memorise, and no code changes.

**Precedence: environment variables > config.yaml > built-in defaults**

| Situation | Approach |
|---|---|
| Everyday tuning | Edit `config.yaml` → restart the service |
| A temporary container / PaaS override | `docker run -e CLEARFLIGHT_BACKEND=local ...` (no need to edit files inside the image) |
| Start with a different file | `python3 -m clearflight --config /etc/clearflight/config.yaml` or `CLEARFLIGHT_CONFIG=/etc/clearflight/config.yaml` |
| See the effective values | The `settings` block of `GET /api/v1/system/inventory` (**system admin**; the Operations page shows the same data) |

Every setting's name, default, and corresponding environment variable are documented in the comments of
`config.yaml`; `/system/inventory` reports the **final effective values**. A mistake in the file (unknown key,
wrong type) fails startup immediately and names the key, rather than running with half a configuration.

A few hard rules:

- **No file means all defaults**, behaving exactly as before the file existed
- **A mistake fails startup**: syntax errors, wrong types (`max_active_runs: many`), an unsupported
  version — all exit with an error rather than silently falling back to defaults
- **A misspelled key warns**: `max_active_run` missing an `s` makes the startup log list
  `execution.max_active_run` as unrecognised
- **Keys cannot be bare `on` / `off` / `yes` / `no`**: YAML 1.1 parses those as booleans. The loader
  catches and reports it, which is why the notification switch is called `notify.when`
- Relative paths resolve against **the directory containing config.yaml**, so moving the project needs no
  path edits

**Do not put configuration containing passwords in this file.** Step subprocesses run under
per-application UIDs that share the `clearflight-runner` runtime group, and that group can read a
default 0644 `config.yaml` — one line of `url: postgresql://user:pass@host/db` hands the database
password to every workflow. Put those in a 0600 environment file instead (the installer generates
`/etc/clearflight/env`): `CLEARFLIGHT_DB_URL` / `CLEARFLIGHT_NOTIFY_SMTP_PASSWORD` /
`CLEARFLIGHT_AUTH_TOKEN`.

If one has already been written in, since 2.16.7 startup inspects keys such as `database.url` (a
connection string with a password), `notify.smtp.password`, and `security.auth_token`: when the file is
group/other-readable and owned by the service process, it is `chmod 600`ed automatically; when that is
impossible (read-only mount, owned by someone else) a startup warning is logged and
`settings.config_warnings` in `/system/info` explains why — startup is not refused over it.

**Two kinds of configuration deliberately not kept here**: the release standard template and the
system-admin roster. They have version numbers, audit, and optimistic locking, and are maintained in the
UI (`#/control`, `#/users`); putting them in a file would create two sources of truth.

---

## Environment variables (overriding config.yaml)

| Variable | Default | Meaning |
|---|---|---|
| `CLEARFLIGHT_BACKEND` | `auto` | `auto` / `ansible` / `local` |
| `CLEARFLIGHT_DEMOTE` | `true` | Drop step privileges to non-root accounts (needs service started as root) |
| `CLEARFLIGHT_APP_UID_ISOLATION` | `true` | One database-assigned UID per application (`cf-<app_id>`); `false` runs every step as `CLEARFLIGHT_RUN_USER` |
| `CLEARFLIGHT_APP_UID_MIN` / `_MAX` | `2000000` / `2999999` | Range for application UIDs (fresh database only; existing allocations are kept) |
| `CLEARFLIGHT_DATA_DIR` | `<root>/var` | Run data, logs, artifacts (the database is PostgreSQL) |
| `CLEARFLIGHT_WORKFLOW_DIRS` | `<root>/examples` | Workflow scan directories (comma separated). Once an application sets `workflow_repo`, its directory becomes the git checkout |
| `CLEARFLIGHT_WORKFLOW_SYNC_TIMEOUT` | `300` | Timeout for a single clone/fetch of a workflow repository (seconds) |
| `CLEARFLIGHT_MODULE_DIRS` | `<root>/modules` | Custom module scan directories (comma separated; handed to ansible as `-M` on the command line for custom-module steps and playbooks — never exported as `ANSIBLE_LIBRARY`) |
| `CLEARFLIGHT_HOST` / `CLEARFLIGHT_PORT` | `127.0.0.1` / `8899` | Listen address |
| `CLEARFLIGHT_AUTH_TOKEN` | empty | When set, enables Bearer authentication |
| `CLEARFLIGHT_SECRET_KEY` | `deploy/gen_keys.py`; `<data>/secret.key` when unset | Credential encryption key (a Fernet key or any passphrase); must match across replicas |
| `CLEARFLIGHT_CLIENT_TOKEN_KEY` | `deploy/gen_keys.py`; `<data>/client_token.key` when unset | Signing key for application API client tokens (`cfc1.…`); independent of the credential key, must match across replicas |
| `CLEARFLIGHT_TRUSTED_ROOTS` | empty | Extra file roots allowed for reads and writes (comma separated) |
| `CLEARFLIGHT_MAX_ACTIVE_RUNS` | `8` | Concurrent run ceiling |
| `CLEARFLIGHT_MAX_PARALLEL_STEPS` | `4` | Concurrent steps within a stage (min against the layer width after layering) |
| `CLEARFLIGHT_STAGE_PARALLEL_DEFAULT` | `true` | Default behaviour when `stage.parallel` is omitted; `false` = serial inside every stage |
| `CLEARFLIGHT_QUEUE_MAX` | `64` | Wait queue ceiling |
| `CLEARFLIGHT_STEP_TIMEOUT` | `600` | Default timeout per step (seconds) |
| `CLEARFLIGHT_MAX_OUTPUT_BYTES` | `1048576` | Truncation threshold for one step's output |
| `CLEARFLIGHT_RETENTION_DAYS` / `CLEARFLIGHT_RETENTION_MAX_RUNS` | `14` / `200` | Retention policy |
| `CLEARFLIGHT_CLEANUP_ENABLED` / `CLEARFLIGHT_CLEANUP_INTERVAL_HOURS` | `true` / `24` | Cleanup thread |
| `CLEARFLIGHT_DB_POOL_SIZE` / `CLEARFLIGHT_DB_BUSY_TIMEOUT_MS` | `8` / `30000` | Connection pool |
| `CLEARFLIGHT_LOG_DIR` / `CLEARFLIGHT_LOG_ROTATE_BYTES` / `CLEARFLIGHT_LOG_ROTATE_COUNT` | `<data>/logs` / 10MB / 5 | Service log rotation |
| `CLEARFLIGHT_RUN_LOG_ROTATE_BYTES` / `CLEARFLIGHT_RUN_LOG_ROTATE_COUNT` | 10MB / 5 | Run log rotation |
| `CLEARFLIGHT_NOTIFY_ON` | `failure` | Global notification triggers (comma separated: failure/success/recovered) |
| `CLEARFLIGHT_NOTIFY_WEBHOOK` | empty | Global failure-notification webhook URL (applies to every workflow) |
| `CLEARFLIGHT_NOTIFY_SMTP_HOST` / `_PORT` / `_USER` / `_PASSWORD` / `_FROM` | empty / 587 / empty | Global email notification (SMTP) |
| `CLEARFLIGHT_NOTIFY_SMTP_TLS` / `CLEARFLIGHT_NOTIFY_SMTP_TIMEOUT` | `true` / `10` | Whether SMTP uses STARTTLS / timeout in seconds |
| `CLEARFLIGHT_NOTIFY_EMAIL_TO` | empty | Email recipients (comma separated) |
| `CLEARFLIGHT_NOTIFY_SUBJECT_PREFIX` | `[clearflight]` | Email subject prefix |

---

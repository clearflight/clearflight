# Upgrade notes

> Read this before swapping a running installation onto a new version.
>
> This file covers the **public line — `1.0.0-beta` and later**. Everything numbered `2.2.0`–`3.4.4`
> is the pre-release series the codebase went through before it was published; none of it was ever an
> upgrade path anyone could be on, so its per-release notes are not reproduced here. The full text of
> every one of those sections is in the file's git history (`git log -p docs/UPGRADE.md`). What still
> matters from that era — the naming generations, the move to PostgreSQL, the rebuild procedure two
> error messages point at — is in the appendix at the end.

## 1.0.0-beta: the first public release

`1.0.0-beta` **is** `3.4.4`: same schema (`schema_version = 7`), same configuration keys, same wire
names, no data migration. Upgrading an existing pre-release installation means replacing the code and
restarting; a fresh installation needs nothing from this section.

The number is renumbered rather than continued because `3.x` claimed two major versions of churn that
never had a public user — a first public release opening at `3.4.5` would make every reader ask what
they had missed.

### Multi-instance state, snapshots and logs

The database is now the shared source for the workflow snapshot (`runs.workflow_yaml`, m0013) and
run logs (`run_logs`, m0014), in addition to run state, releases, audit and credentials. Any
instance can therefore read a run's snapshot, continue a rerun, serve gate input forms, replay its
logs, download logs and clean it up. `<data_dir>/runs/<run_id>/workflow.yml` and `run.jsonl` remain
as local caches / fallbacks for rows written before the migrations.

An instance that starts without a run's workspace rebuilds it and restores the run's declared
artifacts from the configured artifact store (`local` or `gcs`); undeclared temporary files are
not shared between machines by design. With several machines, set
`CLEARFLIGHT_ARTIFACT_STORE=gcs`, point every instance at the same database and keys, and keep
`execution.scheduler_enabled` on only one instance.

Application UIDs (`applications.runner_uid`, m0012) are reconciled automatically by every instance
at startup and every `execution.app_uid_reconcile_interval` seconds: missing `cf-<app_id>` accounts
are created, accounts whose UID no longer matches a deleted-then-recreated application are replaced,
and accounts left by deleted applications are removed. Existing application UIDs and their data
directories are preserved; the service still has to run as root where privilege drop is enabled.

### The second key

Application API tokens (`cfc1.…`) are signed with `CLEARFLIGHT_CLIENT_TOKEN_KEY`, which is separate
from the credential key on purpose (see `docs/credentials.md`). Nothing breaks on upgrade:

- a fresh install has both keys written into `/etc/clearflight/env` by `deploy/gen_keys.py`, which
  `install.sh` calls;
- an existing installation keeps its env file untouched, so the variable stays unset and a key is
  generated into `<data_dir>/client_token.key` on first use. Fill it in explicitly whenever more
  than one instance runs:

  ```bash
  sudo python3 deploy/gen_keys.py --write   # keeps the existing credential key, adds the missing one
  sudo systemctl restart clearflight
  ```
- **only replicas (or multi-worker) deployments must set it by hand**, to the same value on every
  instance. Otherwise each process signs with its own key and tokens fail across instances; the
  handshake reports `settings.client_token_key_source = generated` when that is the case.

### Approval is a workflow declaration now

`auto_approve_manual` is gone. It was a per-submission switch that let an API call, a one-click
release or a schedule skip every `trigger: manual` step, which made a policy rule like
`require_step(trigger: manual)` true on paper while the run went straight through.

- **Nothing written means auto.** A step without `trigger` runs; it is no longer an implicit gate.
  If a workflow relied on the old "undeclared = manual" default with the UI checkbox ticked, write
  `trigger: manual` where the gate should be.
- **A written `trigger: manual` waits on every entry point**, and no request field can skip it.
  `inputs` and `roles` already behaved that way.
- **Requests that still send `auto_approve_manual` get 422** with an explanation, instead of being
  silently ignored. Remove the field from scripts.
- **Runs already parked are not released by the upgrade.** A step in `manual` stays parked until
  someone releases it; only newly reached steps use the new resolution.
- **A rerun earns its approval again** and recomputes gates from the same snapshot, so a rerun of a
  legacy run whose steps never declared a trigger will now run through.

## How an upgrade runs

`deploy/install.sh` is the upgrade, not only the first install: it refreshes the code and the
dependencies, and never replaces existing data or secrets — the data directory and the environment
file (with `CLEARFLIGHT_SECRET_KEY`) stay as they are.

```bash
# 1. Back up the two things that cannot be recreated
sudo tar czf /tmp/clearflight-$(date +%F).tar.gz /var/lib/clearflight /etc/clearflight/env

# 2. Replace the code — the script restarts the service and health-checks it
sudo ./deploy/install.sh
```

| Installed by | Data directory | Configuration |
| --- | --- | --- |
| `deploy/install.sh` | `/var/lib/clearflight` | `/etc/clearflight/env`, mode 0600 |
| `./start.sh` in a checkout | `./var` | environment / `config.yaml` |

The schema moves forward during startup, not by a separate command. `m0002` onward run in one
transaction under an advisory lock, so two replicas starting together do not race, and there is no
state in which half a migration was applied.

| Change in the new version | On startup | You |
| --- | --- | --- |
| Code only, same schema | — | restart (`install.sh` does it) |
| A new incremental migration | applied and recorded in `schema_migrations` | nothing; step 1 is the safety net |
| Something that cannot be written additively (rename, retype, drop) | refused, with the message below | rebuild the data directory |
| A new `config.yaml` key | its default applies | edit only for a non-default value |

**Rolling back** means swapping the package back and starting. An additive migration leaves columns
the old code does not know about, which it ignores, so the previous version starts against the same
database. A rebuild-class change is not reversible that way — restore the backup from step 1.

Environment variables are the one thing an upgrade can half-break in silence: only `CLEARFLIGHT_*` is
read. A leftover `AF_*` or `LOCKFLIGHT_*` in `$ENV_FILE` is ignored and logged as a warning, so rename
it rather than waiting for a fallback (see "Naming generations").

## When the service refuses to start

Both messages are deliberate: they replace a later, harder-to-read failure with one sentence.

**`This database was built by different code (migration m0001_initial: db=…, code=…)`** — the baseline
checksum does not match. `m0001_initial.py` has been frozen since 2.15.2, so this means the database
was built by an earlier baseline (2.15.1 or older) or that `schema_migrations` was lost. The message
suggests pointing `CLEARFLIGHT_DB_URL` at an empty database; that is the rebuild below, starting
empty.

**`Cannot decrypt …` / `Start with the original passphrase, or rebuild the data directory`** —
`CLEARFLIGHT_SECRET_KEY` is not the key that encrypted these rows: the environment file was lost and
regenerated, or the service was started without loading it (the manual start commands the installer
prints include `set -a; . $ENV_FILE; set +a` for exactly this reason). Without the original key the
ciphertext cannot be recovered.

### Rebuilding the data directory

This is a data-loss operation. Everything in PostgreSQL goes — runs and their artifacts, release
evidence, releases, components, applications, accounts, credentials, schedules. Files under the old
data directory survive the move but are orphans without their rows.

```bash
sudo systemctl stop clearflight
ts=$(date +%Y%m%d-%H%M%S)
sudo tar czf /tmp/clearflight-$ts.tar.gz /var/lib/clearflight /etc/clearflight/env
sudo mv /var/lib/clearflight /var/lib/clearflight.old-$ts
sudo systemctl start clearflight     # creates the schema, runs every migration
```

(`/var/lib/clearflight` is where `deploy/install.sh` puts it; a checkout install started with
`./start.sh` keeps the same data under `./var`.)

Then, in the UI:

| Redo | Why |
| --- | --- |
| The first account | the first registration becomes the system administrator |
| Credentials | the ciphertext went with the old database, and `secret.key` was replaced |
| Applications and their workflow source | register again, then sync from the SCM repository — YAML that lives in git comes back by itself |
| Components | rows only, and there is no file import (3.1.0): recreate them in the UI or via `POST /api/v1/components` |
| Releases and schedules | rows only; recreate them |

A fresh database comes up with the `default` application and its built-in roles, and startup syncs the
built-in credential types. Nothing else is seeded: workflows, components, releases and schedules are
rows you own, and `examples/` is documentation the service does not read.

To undo a rebuild, stop the service and move the old directory back before starting: old code plus the
old database is self-consistent.

## Schema reference

PostgreSQL 15+ only (`CLEARFLIGHT_DB_URL`), 26 tables, `schema_version = 14`. There is no SQLite path
and no second store: 2.15.0 dropped the alternative before anything was published.

| Migration | Adds |
| --- | --- |
| `m0001_initial` | the frozen baseline: 22 tables — applications, users, roles, credentials, components, runs, artifacts, reports, audit, releases, schedules, workflow templates |
| `m0002_attempt_clock` | `runs.attempt_started_at`: a rerun gets its own timeout budget, while `started_at` stays the original |
| `m0003_artifact_label` | `artifacts.label`, for named artifacts and `{{ artifacts.<stage>.<name> }}` |
| `m0004_release_tags` | `releases.tags_json`, the same chip vocabulary as components |
| `m0005_component_templates` | `component_templates`, plus `components.template_id` / `custom_json` |
| `m0006_ledger_templates` | `release_ledger_templates`: one release-evidence field list per workflow |
| `m0007_user_credentials` | `credentials.owner_type` / `owner_id` / expiry, `schedules.owner_user_id` |
| `m0008_bootstrap_gate` | `system_bootstrap`: a single-row gate so concurrent first registrations yield one system administrator |
| `m0009_component_build_file` | `components.build_file`: the path of the build file (pom.xml / package.json) read to suggest a release version |
| `m0010_scm_credential_rename` | `applications.workflow_credential` → `scm_credential` (idempotent `DO` block): the SCM credential now serves workflow sync and the component refs / build-file reader |
| `m0011_waiting_status` | `waiting` status for parked approval/input gates on `step_runs`, `stage_runs`, `runs` and `releases`; legacy `manual` step rows move to `waiting` |
| `m0012_app_runner_uid` | `applications.runner_uid` + sequence `applications_runner_uid_seq` + unique index `ux_applications_runner_uid`: one execution UID per application for per-application OS accounts |
| `m0013_run_workflow_yaml` | `runs.workflow_yaml`: the authoritative run snapshot text (local `workflow.yml` remains a cache/fallback) |
| `m0014_run_logs` | `run_logs` table + `ix_run_logs_run_ts`: persisted run logs shared across instances, cascading with `runs` |

A schema change is a new file in `clearflight/migrations/`, additive and idempotent
(`ADD COLUMN IF NOT EXISTS`); `m0001_initial.py` is never edited, because its checksum is what makes
"built by different code" detectable. A change that cannot be expressed additively is a rebuild, and
its steps belong in this file — `docs/CONVENTIONS.md` states the rule.

## Appendix: the pre-release series

None of these versions was published, so none of them is an upgrade path. This is the vocabulary the
code and its comments still use, plus an index into the history.

### Naming generations

| Generation | Used by | Package | Env prefix | Session cookie | Client token | Module ids |
| --- | --- | --- | --- | --- | --- | --- |
| Ansible Flow | ≤ 2.8.1 (product renamed to Lockflight in 2.8.1) | `af` | `AF_` | `af_session` | `afc1.` | `af_*` |
| Lockflight | 2.9.0 – 2.21.0 | `lockflight` | `LOCKFLIGHT_` | `lockflight_session` | `lfc1.` | `lockflight_*` |
| ClearFlight | 3.0.0 – | `clearflight` | `CLEARFLIGHT_` | `clearflight_session` | `cfc1.` | `clearflight_*` |

Each rename was a clean break: no alias is read or resolved. That is why an old name may still appear
in a comment, in `tests/test_naming.py`'s forbidden list, or in an error message that has to name what
it is looking for — never in an interface. Browser storage is swept by key shape (`web/js/store.js`),
not by a list of old names, so a future rename needs no migration there.

### Release index

| Version | Landed |
| --- | --- |
| 3.0.0 | renamed to ClearFlight: package, env prefix, cookies, headers, module ids, token prefix |
| 3.1.0 | the component registry became database-only (no `components/*.yml` entry point) |
| 3.2.0 | component templates: a per-application field schema for components |
| 3.2.1 | four review fixes |
| 3.2.2 | the storage sweep stopped naming old products |
| 3.2.4 | list pages use the window in both directions |
| 3.3.0 | release evidence: a per-workflow sheet of recorded fields |
| 3.3.x | personal credentials and schedule owners (`m0007`) |
| 3.4.0 | script network/subprocess default to on; the top bar reports reachability, not the engine |
| 3.4.1 | a cut log, a non-UTF-8 byte and an unquoted `off` stop hiding what happened |
| 3.4.2 | a role-gated step waits on every entry point; `clearflight.input()` sees submitted values |
| 3.4.3 | `examples/` is reference material, not a second workflow directory |
| 3.4.4 | role gates are per-step again; `roles:` validated; a NUL byte no longer kills a step |

`2.2.0`–`2.21.0` built the platform underneath: components (2.6.0), the script module (2.7.0) and its
programmable form (2.8.0), the two renames (2.8.1, 2.9.0), stage columns and field lights (2.10–2.13),
PostgreSQL (2.15.0) and incremental migrations (2.15.2), credential plaintext refused inside artifacts
(2.16.1), tags and bulk actions (2.17–2.19), the SCM credential selector (2.20.0) and token paste when
registering an application (2.21.0).

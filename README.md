# ClearFlight

![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![PostgreSQL 15+](https://img.shields.io/badge/postgresql-15%2B-blue)
[![tests](https://github.com/clearflight/clearflight/actions/workflows/test.yml/badge.svg)](https://github.com/clearflight/clearflight/actions/workflows/test.yml)

ClearFlight is a release orchestrator: a declarative, persisted pipeline engine that carries the artifact from "built and verified" to "released, and provably so".

![The Components page](docs/images/components.png)

*Components: what is deployed now, what the next version is, when each was last released — and one button to start the next release.*

## The name

*Clear* does three jobs at once, and each one is a requirement the product enforces:

- **clear** as in *transparent* — every run's state, every gate decision and every artifact is persisted and queryable, never reconstructed from a chat thread;
- **clear** as in *cleared* — a release moves only after it has been cleared: through its approval gates, past the release policy, in the order the pipeline defines;
- **clear** as in *unobstructed* — nothing runs twice and nothing is blocked by what already passed; a recovered run resumes at the interrupted step, and a stage that cleared is not re-argued.

*Flight* is the delivery itself — the passage from "built" to "released" — planned ahead of time, gated, executed and logged. A *clear flight* is therefore a passage that is visible, authorised and unobstructed from the first stage to the last, and the tool exists to keep every release it carries exactly that.

## The problem it solves

Continuous integration solved the build. The delivery side still collapses at the boundary between "tested" and "released", because that boundary is usually a hand-assembled process: a Jenkins job that ran somewhere, a script on a bastion, a ticket carrying the approval, a chat message with the smoke-test output pasted in. Each fragment records a different slice of the release, none of them is the system of record, and none survives contact with the next person who has to answer "what actually shipped, and who approved it?".

The root cause is structural, not a discipline problem: the release has no durable model. The pipeline definition lives in one product's config, the execution state in a process, the approval in a ticket, and the evidence nowhere. ClearFlight gives each of those a persisted, first-class form:

- the **pipeline** is a versioned YAML file;
- the **run** is rows in PostgreSQL — stages, steps, logs, variables, artifacts;
- the **approval** is a gate step inside the pipeline, not a side channel;
- the **evidence** is rendered from the run's own records, by the release itself.

## Why not Jenkins, why not Ansible

Both are excellent tools that sit on a different layer. ClearFlight does not replace them; it is the layer above them.

| Dimension | Jenkins (CI) | Ansible | ClearFlight |
| --- | --- | --- | --- |
| Scope | job orchestration | imperative execution | release orchestration, governance and evidence |
| Pipeline definition | Jenkinsfile | playbooks | declarative workflow YAML (a DAG) |
| Run state | logs and artifacts inside the product | transient, in-process | a persisted state machine |
| Approval | external — tickets, plugins, habit | a playbook pause | a first-class gate step |
| Release evidence | assembled by hand, after the fact | none | a per-pipeline template, rendered per run |

Jenkins is a job scheduler: it runs builds and pipelines, but a release is not an entity with a lifecycle — its state, approvals and history are spread across build pages, logs and a ticketing system. Ansible is an imperative execution engine: a playbook says what to do, and when it finishes the run is gone. Neither claims to be the system of record for a release. ClearFlight does — and it uses them where they are strong: `ansible-runner` is one of its execution backends (with a built-in fallback when ansible is absent), and the build/test stage remains the job of the CI you already run.

## A pipeline in one file

A workflow is declarative YAML. Stages form a DAG through `stage.needs`; inside a stage, steps form their own DAG through `step.needs` and execute in parallel by default. A step is a single module invocation.

```yaml
name: acme-release
vars: { repo: "https://example.com/acme/app.git" }

stages:
  - name: build
    steps:
      - { name: checkout, module: git,     args: { repo: "{{ repo }}", dest: "{{ workspace }}/src" } }
      - { name: compile,  module: command, args: { cmd: "make build" }, needs: [checkout] }
      - { name: scan,     module: shell,   args: { cmd: "semgrep --json > report.json" },
          artifacts: ["report.json"] }

  - name: deploy
    needs: [build]
    steps:
      - name: sign-off
        module: debug
        trigger: manual                                   # a gate, expressed in the pipeline
      - name: rollout
        module: command
        needs: [sign-off]
        inputs: [{ key: version, type: string, required: true, pattern: '^\d+\.\d+\.\d+$' }]
        args: { cmd: "./deploy.sh {{ inputs['deploy/rollout'].version }}" }
```

Retries, timeouts, `when` conditions, typed input forms and artifact collection are properties of the schema, not framework features. The workflow a run started with is snapshotted with the run, so an edit later changes the definition for the future, never the record of the past.

## What it gives you

**End-to-end observability.** The run detail view is the release: every stage and step with status, duration and attempt count; the console streamed over SSE while the step executes; the variables each step resolved; the artifacts it produced; the gates it is waiting on. Diagnosis is one screen, not a join across a CI page, a log file and a ticket. The release evidence table aggregates the same state one level up — one row per release, filterable by component, status and label.

![The run detail view](docs/images/run-detail.png)

*One run: 14 stages defined, 12 of them on this path — the rollback and alert branches exist for the run that fails — and 50 steps, each with its own attempt count and duration. The approval stage sat for 5m21s because it was waiting for a person, not because a step was slow.*

**A persisted state machine, so recovery is routine.** Because every transition is a database row, an interruption has no special case. `kill -9` mid-step, deploy a new build, lose the host — the next process calls `recover()` on startup, returns the interrupted step to `pending`, and the run resumes at exactly that step. Steps that reported a terminal state are **not** re-run; only the one that never produced a verdict is. A finished run can be re-run from any stage or step, with the blast radius shown first — which steps reset, which are skipped, which keep their results. Downstream steps are always reset: a green result recorded on top of an output that has since changed is a false positive, not evidence.

**Pluggable execution, owned by the organisation.** Every estate has steps that are nobody's standard — the internal signing service, the compliance scan, the deploy wrapper only the platform team understands. In ClearFlight that is a module: a single `.py` or `.sh` file in `modules/`. The filename is the module name; `DOCUMENTATION` / `EXAMPLES` / `RETURN` blocks in the file render into the UI; there is no registration, packaging or restart. When logic outgrows a module call, `clearflight_python_script` runs a git-pinned Python file with the run's context — under a read-only mount namespace, with `prlimit` ceilings, an audit hook that denies writes outside the workspace, network and subprocesses available (that is what makes it a place to call an API or run a vendor CLI from), and only the credentials the step declared. The namespace is what still holds when the script shells out.

**Secrets that belong to the right identity.** A deploy key or a robot account is the application's, and stays application-scoped. A Jenkins or Jira token is a person's: it is stored against that account, resolved only for a run that person started (or a schedule they own), and invisible to every other member and to administrators. A run that declares one and finds it missing stops before its first step and names the owner — it never falls back to the shared service account, because a person's action recorded under a robot's name is exactly the audit trail a release tool must not produce.

**One global control policy, so no workflow skips a required step.** Pipeline definitions, component metadata, evidence layout and credentials belong to the teams that own them; the one thing a system administrator sets is the floor every pipeline has to clear. The policy is a single system-level document — required stages, required or forbidden modules, mandatory approval steps, and the order they run in — evaluated against each workflow's own definition the moment a release or a run starts. Under a `block` policy, a pipeline written by a team that never read the standard still cannot ship without its test stage and its manual approval:

```yaml
name: platform-standard
enforcement: block        # off | warn | block
rules:
  - { id: has-test, type: require_stage,  name: test }
  - { id: approval, type: require_step,   stage: deploy, trigger: manual }
  - { id: no-shell, type: forbid_module,  module: shell }
  - { id: order,    type: require_order,  stages: [build, test, deploy] }
```

Seven rule types, linted at save time. `warn` flags the violation in the release dialog and lets the release through; `block` refuses to start it and returns the rule id with a hint. Promoting a policy from `warn` to `block` shows a blast-radius preview of every workflow it would affect. If the policy service itself is unavailable, releases pass — governance must not become a new single point of failure.

**Release evidence as a product feature.** "What do we record about a release?" has a different answer per team: a payment service records the version, package digest and test verdict; a data pipeline records row count, window and partition. So the record is a template per pipeline, composed by that team, rendered as a Release evidence tab on every run. Each field names one of seven sources — `run`, `var`, `context`, `input`, `report`, `artifact` (metadata only) and `literal` — and resolves from the run's own records at read time. Nothing is copied, so a re-run shows the new value and a template edit changes how every run of that pipeline reads, finished runs included. Export to Markdown when a permanent copy is required: the template is the definition, the export is the record.

![The Release evidence tab](docs/images/release-evidence.png)

*Release evidence, resolved from this run's own records: what shipped, which change ticket authorised it, the strategy and the canary share. Nothing was copied into a document; re-opening it re-reads the run.*

## What that buys you

- **Lower change-failure rate.** Gates are enforced by the engine rather than remembered by the team; a pipeline missing a required stage or approval is stopped before it reaches production, and every re-run previews its impact first.
- **Faster recovery.** State is data, so an interrupted release resumes at the interrupted step instead of being restarted from the top or finished by hand under time pressure — the difference between a five-minute fix and an hour of archaeology.
- **Audit-ready by default.** The evidence chain — what shipped, who approved it, what passed — is produced by the release, not assembled afterwards for a SOC 2 or ISO 27001 review.
- **Team autonomy at platform scale.** A single policy is the only centrally imposed constraint; teams own their pipelines, modules, metadata and evidence templates, which is what lets delivery throughput scale past one platform team.
- **Accumulating platform assets.** Modules and evidence templates are reusable; the second team consumes them instead of re-deriving them in a chat thread.

## Status

**Beta.** The release path it describes — pipelines, gates, policy, evidence, recovery — is complete
and has run real releases. Five boundaries are worth knowing before you install it.

- **One database, one or more instances.** Run state, workflow snapshots and step logs live in
  PostgreSQL, and leases let another process resume a killed run. Every instance reconciles the
  local `cf-<app_id>` accounts from `applications.runner_uid`; a missing workspace is recreated and
  its declared artifacts restored from the configured artifact store (use GCS for machines that do
  not share a disk). Undeclared temporary files remain node-local by design. Concurrency is still
  configured per instance (`execution.max_active_runs`).
- **One OS account per application.** Every step runs as its application's database-assigned UID
  (`cf-<app_id>`), and the shared runtime group can read `/opt/clearflight`; concurrent runs of the
  same application share that UID. `clearflight_python_script` narrows the surface further
  (read-only mount namespace, `prlimit` ceilings, an audit hook that denies writes outside the
  workspace); a `shell:` step does not. `SECURITY.md` states the boundary rather than pretending
  otherwise.
- **Back up the database and the artifact store.** `pg_dump` carries runs, releases, audit,
  workflow snapshots and step logs; with the default local artifact store back up `<data_dir>` too,
  with GCS the bucket holds the artifact bytes. Restore only the database and the evidence rows
  will name files that are no longer there.
- **Schema and wire format still move.** Migrations apply at boot, so an upgrade is `install.sh`
  plus a restart; breaking changes are written down in `docs/UPGRADE.md`. Pin a commit if you build
  against the API.
- **Built for one organisation.** Applications, roles and per-person credentials separate teams
  inside one company. It is not multi-tenant, and does not claim to be.

## Quick start

Python 3.10+ and PostgreSQL 15+ — all state lives in the database.

```bash
# 1. A role and a database, once (skip if you already have both).
#    Debian/Ubuntu authenticate the postgres role by peer, hence `sudo -u postgres`;
#    macOS/Homebrew has no peer auth, so `psql -U postgres` is the same command there.
sudo -u postgres psql -c "CREATE ROLE clearflight LOGIN PASSWORD 'change-me'"
sudo -u postgres psql -c "CREATE DATABASE clearflight OWNER clearflight"

# 2. The code
git clone https://github.com/clearflight/clearflight.git clearflight
cd clearflight
export CLEARFLIGHT_DB_URL='postgresql://clearflight:change-me@127.0.0.1:5432/clearflight'

# 3. Start. Missing Python packages are installed on the first run.
bash start.sh                              # listens on http://127.0.0.1:8899
# For the exact versions this release was tested against:
#   pip3 install -r requirements.lock && bash start.sh
```

On Windows, `start.bat` is the same entry point (`deploy\install.bat` installs to a fixed
directory, writes the environment file and generates the keys). Windows has no `setuid`, so
privilege drop is off and steps run as the account that started the service — see
[`deploy/README.md`](deploy/README.md#3-windows-trial--workstation).

`start.sh` is the only entry point, and re-running it is how you restart after a code change. It checks the dependencies (installing them when `pip3` may write to the active interpreter, otherwise printing the virtualenv commands), prints which execution backend it found, and serves on `127.0.0.1:8899`. If PostgreSQL is not reachable it stops with the connection string and the commands above instead of a traceback.

The service creates its own schema on first start — pointing it at an empty database is the whole migration. There is no CLI and no npm build; everything is the UI and the [REST API](docs/api-reference.md).

**Register the first administrator before the port is reachable from anywhere else.** Until an account exists, anonymous callers are treated as a system administrator of every application — that is what makes a fresh install configurable at all, but it also means whoever arrives first owns it. `start.sh` binds `127.0.0.1` for exactly this reason: start it, register, and only then put a reverse proxy in front. Setting `CLEARFLIGHT_AUTH_TOKEN` removes anonymous access entirely, at the cost of being API-only (a browser cannot send the header).

For a long-running server, `sudo ./deploy/install.sh` does it in one shot: the role and database, code to `/opt/clearflight`, data under `/var/lib/clearflight` (0750), a shared `clearflight-runner` runtime group (per-application step accounts `cf-<app_id>` are created on first use), `/etc/clearflight/env` (0600, with both keys written by [`deploy/gen_keys.py`](deploy/gen_keys.py)) and a systemd unit. Re-running it updates only the code; data and keys are untouched. The service binds `127.0.0.1` only — expose it through nginx; an example config with the required SSE settings is in [`deploy/nginx.conf.example`](deploy/nginx.conf.example).


## Agent skills

[`skills/`](skills/README.md) holds four self-contained skills that teach a coding agent to author a
workflow, a component template, the release policy and an evidence template through the same API
the UI uses. They follow the `SKILL.md` convention (YAML frontmatter plus Markdown); install one by
copying its directory into your agent's skills folder.

## Documentation

| Document | Contents |
| --- | --- |
| [`docs/workflow-authoring.md`](docs/workflow-authoring.md) | Workflow YAML: variables, tools, context, state machine, dependencies, rerun, approval and input gates, git workflow sources |
| [`docs/examples.md`](docs/examples.md) | The bundled reference workflows, one line each, and where to copy them |
| [`docs/releases-and-components.md`](docs/releases-and-components.md) | Component registry and templates, release flow and versions, release policy, schedules |
| [`docs/component-templates.md`](docs/component-templates.md) | Per-application custom fields: the eleven control types, validation, and why a template never changes what a release runs |
| [`docs/release-evidence.md`](docs/release-evidence.md) | Release evidence templates, the seven sources, why the evidence is a projection |
| [`docs/credentials.md`](docs/credentials.md) | Credential types, three-level binding, personal (per-user) tokens, encryption, run-scoped log redaction |
| [`docs/api-reference.md`](docs/api-reference.md) | REST v1 endpoints, security and governance, automation with client tokens |
| [`docs/extending.md`](docs/extending.md) | Execution backends, custom modules, `clearflight_python_script` |
| [`docs/users-and-permissions.md`](docs/users-and-permissions.md) | Accounts, roles, registration, system administrators |
| [`docs/web-ui.md`](docs/web-ui.md) | Pages, languages, responsive behaviour, caching policy |
| [`docs/operations.md`](docs/operations.md) | Database design, retention, `config.yaml` and environment variables |
| [`docs/FEATURES.md`](docs/FEATURES.md) | The full feature inventory, with the code entry point for each |
| [`docs/TESTING.md`](docs/TESTING.md) | The seven test layers, and what they provably cannot see |
| [`docs/CODE-STRUCTURE.md`](docs/CODE-STRUCTURE.md) | Directory layout and "to change X, look here" |
| [`docs/UPGRADE.md`](docs/UPGRADE.md) | How an upgrade runs, the schema's migration list, and the naming generations |
| [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md) | Conventions every contributor must follow |

## Security posture

- Browser sessions are HttpOnly cookies; machine callers use `cfc1.` application client tokens over `X-ClearFlight-Token`. CSRF is double-submit, CORS is off by default, `frame-ancestors` refuses wildcards, and every API response is `no-store`.
- Platform state is administrator-only: the deployment inventory (`/system/inventory`: runtime settings, row counts, pool DSN, PID, platform, ansible version, module list), metrics, retention plans and event-queue depth all sit behind `require_system_admin`. `/system/info` is the boot handshake and has one shape for every caller — build, backend, schema version, credential writability — which is what a failing run report needs. The audit log stays readable, scoped to the reader's application.
- Credentials are Fernet-encrypted at rest with a per-value salt; plaintext exists only in a short-lived 0600 file the module deletes after reading, and every injected value joins a run-scoped log-redaction table.
- **Trust boundary, stated plainly:** every application's steps run as its own database-assigned UID (`cf-<app_id>`), so one application cannot read another's workspace, artifact or temporary credential files. Concurrent runs of the **same** application still share that UID and a host's shared runtime group can read `/opt/clearflight`; there is no network or resource isolation, and no container boundary. Do not grant workflow submission to people you do not trust with the machine.

See [`SECURITY.md`](SECURITY.md) for reporting.

![The Operations page](docs/images/operations.png)

*Operations: schema version, run history, database size, and which execution backend is actually in use. This is the page to open first when a run behaves differently from the machine next to it.*

## Testing

Seven layers, each with one job: domain/service units, HTTP API, migrations, YAML schema, front-end static checks, a **real-browser smoke** suite, and a **geometry/behaviour acceptance** suite that measures what a green backend cannot see (top-bar overflow in both languages, contrast, pager behaviour). The tree carried **1,581 cases across 113 files** when `1.0.0-beta` was cut; the browser layers need `playwright` and skip cleanly when it is absent.

```bash
pytest tests -q --ignore=tests/test_ui_smoke.py
pytest tests/test_ui_smoke.py
```

## Contributing and licence

[`CONTRIBUTING.md`](CONTRIBUTING.md) has the practical workflow; [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md) is the rulebook. Apache License 2.0 — the full text is in [`LICENSE`](LICENSE), and the third-party component list and trademark statement are in [`NOTICE`](NOTICE).

Three easily-mistaken points: `ansible-runner` (Apache-2.0) is called **as a library** and does not affect this project's licence; `ansible-core` (GPL-3.0-or-later) is only **launched as a separate program** and never imported into this project's process; and `from ansible.module_utils.basic import AnsibleModule` inside `modules/` uses the **BSD-2-Clause** `module_utils`, which Ansible licenses that way precisely so third-party modules keep their own licence choice. "Ansible" is a registered trademark of Red Hat, Inc.; this project is not affiliated with, nor endorsed by, Red Hat.

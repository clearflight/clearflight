# Workflow authoring

> Everything about writing a workflow file: the YAML schema, built-in variables,
> the run context, the state machine, dependencies and parallelism, reruns, gates,
> and where workflow definitions come from. Extracted from `README.md` in 3.3.0.

---

## Workflow YAML

```yaml
name: sample-app-ci            # workflow name (unique)
description: Example pipeline
version: "1"
vars:                          # variables, overridable by params
  app_name: sample-app
  version: "1.0.0"
env:                           # environment variables (workflow level)
  CI: "true"
tools:                         # absolute paths of the tools steps call (see "Tools")
  java: /opt/clearflight-tools/java/bin/java
  npm: /usr/local/node20/bin/npm
on_failure: [notify]           # stages to run after any stage fails (alerting / rollback)
credentials: [ops-api]         # workflow-level credential binding (optional, see "Credential management")
user_credentials: [jira]       # the initiator's own tokens (optional; never shared, never falls back)

stages:
  - name: build                # stage name (unique); a plain identifier: no /, .., or spaces
    display: Build             # label shown in the UI
    credentials: [ops-api]     # stage-level binding, overrides the workflow level
    needs: []                  # stages this one depends on, forming the DAG
    when: "always()"           # jinja2 condition; false means skip
    parallel: true             # omitted means "parallel by default"; false forces declaration order
    env: {}                    # stage-level environment variables
    artifacts: ["dist/**"]     # stage-level artifact glob (relative to the workspace)
    steps:
      - name: checkout         # a step (= one module execution); same naming rule as a stage
        module: git            # ansible module name
        args: { repo: "...", dest: "{{ workspace }}/src" }
        needs: []              # steps in the same stage it depends on, forming the in-stage DAG
        register: git_info     # store the result in a variable, later readable as {{ git_info.after }}
        when: "always()"
        retries: 2             # retry count on failure
        retry_delay: 1
        timeout: 120           # timeout in seconds
        ignore_errors: false   # keep going on failure?
        env: {}
        artifacts: ["reports/*.json"]
        credentials: [ops-api]   # step-level binding, highest priority
        user_credentials: [jira] # step-level personal token, same precedence rules
      - name: publish
        playbook: playbooks/deploy.yml   # or reference an ansible playbook yaml directly
```

### Personal credentials (`user_credentials`)

`user_credentials` uses exactly the same syntax and the same three levels as `credentials`, but
names tokens that belong to **the person who starts the run** — a Jenkins or Jira token, not the
application's service account. The names are **credential type names** (`api`, `jira`, the type
you defined for that system), never names a person chose: everyone's row is called after its
type, so one YAML works for the whole team. The run resolves them against the initiator (or, for
a schedule, against its creator); a run with no user identity (operator token, CLI) is refused if
the workflow declares any, and a missing token fails preflight with the owner's name. There is no
fallback to the application credential, and declaring the same name under both keys is a
validation error. See `docs/credentials.md → Personal credentials`.

### Tools (`tools`)

A step's shell is not a login shell: `update-alternatives`, sdkman in `.bashrc`, nvm under
`$HOME/.nvm` and the `$JAVA_HOME` in an operator's terminal are all invisible to it. What is
left is the service process's PATH, and "which node happens to be on it today" is not something
a pipeline should guess. `tools` states the answer:

```yaml
tools:
  java: /opt/clearflight-tools/java/bin/java
  npm: /usr/local/node20/bin/npm

stages:
  - name: build
    steps:
      - name: package
        module: shell
        args:
          cmd: "{{ tools.npm }} ci && {{ tools.mvn }} -B package"
```

Declaring a tool does two things:

1. `{{ tools.<name> }}` renders to that absolute path, so the command line names exactly one
   binary.
2. The tool's **directory is prepended to every step's PATH**. This is not a convenience:
   `npm ci` starts `node` from a `#!/usr/bin/env node` shebang, and `mvn` looks for `java` on
   PATH. Substituting the command alone would still fail with `sh: 1: node: not found`.

Rules:

| Item | Rule |
|---|---|
| Name | `^[a-z][a-z0-9_]{0,31}$`. Lowercase and underscore only: Jinja reads `tools.my-tool` as a subtraction |
| Value | An absolute path, or a template (`{{ node_home }}/bin/npm`) that renders to one. `~` and relative paths are rejected — a step's `HOME` is the run workspace |
| Reserved names | `path`, `home`, `pythonpath`, `ctx`, `inputs`, `artifacts`, `vars`, `cred`, `tools`, … (they name environment variables or template namespaces) |
| Level | Workflow level only. A step that needs a different binary should write its path directly |
| Existence | Checked at preflight, as the **demoted step user**. A declared tool that is missing, not executable, or hidden behind a `0700` directory fails the run before any stage runs |

There are no built-in defaults: a workflow that does not declare `tools` behaves exactly as
before, and `{{ tools.java }}` is undefined. This keeps "which JDK did this run use?" answerable
from the YAML alone.

To find what to write, ask the runner:

```bash
# Authenticated. Returns {directories: [...], tools: [{name, path, version, runnable, reason}]}
curl -s "$CLEARFLIGHT_API/api/v1/system/tools" -H "Authorization: Bearer $TOKEN"
```

Each entry is resolved as the **step user**, not as the service account. A tool installed under
a `0700` home — `nvm` and `sdkman` both do this — is executable by root and invisible to the run,
so it comes back with `runnable: false` and a `reason`. A path from that list with
`runnable: true` is one the preflight will accept; anything else has to be installed somewhere
the step user can reach (usually `/opt/clearflight-tools`).

It probes `/opt/clearflight-tools/bin`, `/usr/local/bin`, `/usr/bin` and `/bin` (in that order),
then `PATH`, and reports the absolute path each name would resolve to.

### Built-in variables

| Variable | Meaning |
|---|---|
| `run_id` | This run's ID |
| `workflow` | Workflow name |
| `workspace` | Per-run working directory |
| `artifacts_dir` | Artifact directory |
| `clearflight_home` / `clearflight_examples` | Project root / examples directory |
| `now` | Start time (a rerun keeps the original `started_at`) |
| `component` | Component name, injected from the release record when releasing; an empty string for a direct run or a schedule (the key always exists) |
| `application_id` | Owning application ID |
| `user` / `user_id` / `user_source` | Initiator: display name / user ID / source (`session` `token` `anonymous` `client` `cli` `schedule`). Empty string when unavailable; the key always exists, handled the same way as `component` |

### Component metadata on a release

A release also receives `component_meta`, and a workflow can opt in by reading it:

```yaml
args:
  jdk: "{{ component_meta.custom.jdk | default('17') }}"
  on_branch: "{{ component_meta.branch }}"
```

| Key | Meaning |
|---|---|
| `component_meta.name` | Component name (same as `component`) |
| `component_meta.branch` | Branch chosen in the release dialog, else the component's saved branch |
| `component_meta.custom` | The component's component-template values, by field key |

Direct runs and schedules have no component, so the key is absent there — use `| default(...)`.
The keys cannot be overridden by release params.

Built-in values live under `ctx.env` and can also be written as `{{ run_id }}`. They are written
**last**, so `vars` and run parameters cannot override them. When `component` is empty,
`{{ component | default('dev', true) }}` is safer — templates are lenient about undefined variables,
so `{{ component }}` renders as an empty string rather than failing on a non-release run.

`when` supports `always()` / `success()` / `failed()` as well as `{{ name }}_status` (e.g.
`build_status`) and `stages.build.status`.

### Run context

Every run has **one** context: the initial variables plus whatever each step `register`s, all
persisted by key into the `run_contexts` table. Any stage or step can read it across stages, and it
stays queryable after the run ends (the Context tab on the run detail page).

Two access styles coexist:

```yaml
vars: { base_version: "1.4.0" }
stages:
  - name: build
    steps:
      - {name: bump, module: clearflight_version_bump, args: {version: "{{ base_version }}"},
         register: ver}                       # the result goes into the context
  - name: release
    needs: [build]
    steps:
      - name: show
        module: debug
        args:
          msg: "{{ ver.next_version }}"                     # (1) flat: use it as a variable
               + "|{{ ctx.steps.bump.next_version }}"       # (2) structured: by step name
               + "|{{ ctx.stages.build.bump.status }}"      #     addressed by stage/step
               + "|{{ ctx.vars.base_version }}"             #    initial vars
```

| Namespace | Contents |
|---|---|
| `{{ <register name> }}` | Flat access, **last write wins for the same key** (matching ansible semantics) |
| `ctx.steps.<step>` | Indexed by step name. `<step>` is the full state object (with `status` / `failed` / `rc` / the module's own fields) |
| `ctx.stages.<stage>.<step>` | Layered index, so **two stages can use the same step name without clobbering each other** |
| `ctx.vars.*` / `ctx.env.*` | Initial vars+params / built-ins (`run_id`, `component`, `application_id`, …) |

> **Steps whose names contain `-` need subscript syntax**: keys in `ctx.steps` /
> `ctx.stages.<stage>` are the step name **verbatim**, so `unit-test` can only be written as
> `{{ ctx.steps['unit-test'].status }}`. Writing `ctx.steps.unit_test` renders silently as empty
> (jinja2's `.` does not treat `-` as part of a name). Likewise the shorthand
> `{{ inputs.<step>.<key> }}` only works for step names **without `-`**; everything else uses the
> fully qualified `{{ inputs['<stage>/<step>'].<key> }}`.

Points to know:

- **Failed steps are written too**, carrying `failed: true` and `msg`, so an `on_failure` stage can
  read the failure reason and take a compensating branch (an `ignore_errors` step is recorded as
  `status: ignored`, a step whose `when` was false as `skipped`)
- `ansible_facts` (what `set_fact` and friends produce) gets its own keys, flat and readable just like
  a register
- Everything is redacted before it is stored, so credential plaintext never enters the context — and
  the context outlives the logs
- Stored one row per key: concurrent steps in parallel stages can write at the same time without
  losing anything; an increasing `seq` decides the override order of the flat view
- `RunRepository.detail()` carries only `context_summary` (the list of key names); the full contents
  come from `GET /runs/{id}/context`

### State machine

`pending → running → waiting → running → success | failed | skipped | canceled | timed_out`

- `waiting`: a step/stage/run is parked on a manual approval or input gate; `CLEARFLIGHT_MANUAL_GATE_TIMEOUT`
  records the timeout message and clears the deadline but keeps it `waiting`, so a late approval still works
- `timed_out`: the workflow-level `timeout` expired and the run was terminated (distinct from a user
  `canceled`)

- A dependency stage failing or being skipped → downstream cascades to `skipped`
- `when` false → `skipped`
- A step fails without `ignore_errors` → steps **that depend on it** inside the stage are marked
  `skipped` (steps without a dependency still run)
- Cancel: the running step is recorded as `canceled`, stages that never started as `skipped`;
  **cancel does not trigger `on_failure`**

---

## Step dependencies and parallelism

Steps in a stage run **concurrently** by default; add `needs` to make one wait for another.

```yaml
- name: build
  steps:
    - {name: checkout,   module: git}
    - {name: prepare,    module: file,    needs: [checkout]}
    - {name: compile,    module: command, needs: [prepare]}
    - {name: lint,       module: command}          # no dependency → runs in the same batch as checkout
    - {name: unit-test,  module: command, needs: [compile, lint]}
```

Scheduling is **layered**: first a topological layering by `needs`, then the steps in one layer run
concurrently, and only when the whole layer finishes (success or failure) does the next layer start.

```text
layer 0: checkout, lint        ← concurrent
layer 1: prepare               ← waits for checkout
layer 2: compile               ← waits for prepare
layer 3: unit-test             ← waits for compile + lint
```

Three modes:

| Form | Behaviour |
|---|---|
| `parallel` omitted (or `true`) | Parallel by default: `needs` forms the DAG, concurrent within a layer, serial between layers |
| `parallel: false` | Forced serial: strictly declaration order, `needs` still applies (a step whose dependency is unmet is skipped) |
| Global `CLEARFLIGHT_STAGE_PARALLEL_DEFAULT=false` | Turns "parallel by default" into "serial by default" without touching any YAML |

Points to know:

- `needs` only references step names **inside the same stage**; cross-stage dependencies still go on
  `stage.needs`
- `needs` accepts a scalar (`needs: checkout` equals `needs: [checkout]`)
- Cycles and self-dependencies fail at **load time**, not at run time
- A dependency step failing or being skipped → the downstream step is marked `skipped` and **does not**
  affect sibling branches in the same layer
- Steps in the same layer **cannot see each other**: when A and B run concurrently, B cannot read the
  variables A registered in that round. Passing data requires an explicit `needs`, which is exactly
  why `needs` is also the variable-visibility boundary
- The concurrency ceiling is still `CLEARFLIGHT_MAX_PARALLEL_STEPS` (taking the min against the layer
  width, so layering never inflates it)

> To get the old behaviour (everything serial inside a stage) without touching YAML: set
> `CLEARFLIGHT_STAGE_PARALLEL_DEFAULT=false`.

## Where a run executes, and restarts

"Where is this run" is not thread-private state but rows in the database: `runs.phase`
(`created → prepared → executing → finalizing → finished`), `stage_runs.status`, `step_runs.status`,
plus the variable table in `run_contexts`. One scheduler thread (`RunScheduler`) reads those rows each
round, advances a run by one step, dispatches one layer, and returns.

That buys three things that used to be impossible:

- **Waiting for approval occupies no thread**: the gate writes the step as `manual` +
  `gate_deadline` and hands the worker back, so 8 pending approvals do not exhaust
  `CLEARFLIGHT_MAX_ACTIVE_RUNS`; timeouts are found by scanning `gate_deadline`, with no polling thread.
- **A restart resumes automatically**: after `kill -9` the new process calls `recover()` at startup,
  flips interrupted steps back to `pending`, the run back to `pending`, and continues from the next
  layer; **steps that already succeeded are not re-run**.
- **Stopping is not cancelling**: on SIGTERM or a deploy, `shutdown()` only returns the lease
  (`runs.owner`) and the run goes back to `pending` for the next process; only a user pressing
  "Cancel" writes `cancel_requested`.

Mutual exclusion is lease-based: `runs.owner` + `lease_until`, with preemption as "conditional UPDATE
plus a rowcount check", and `owner_alive()` uses `os.kill(pid, 0)` to see whether the holder is still
alive — a local restart reclaims its own runs immediately instead of waiting out the TTL.

Since 2.15 the database is **PostgreSQL**, so "another process" can genuinely be on another machine:
all state is in the database, exclusion is lease-based, and nothing in scheduling depends on
process-local memory. Since `m0013`/`m0014` the run's workflow snapshot and step logs are also
database rows, so any instance can serve them. A missing workspace is recreated on the executing
instance and declared artifacts are restored from the artifact store — configure GCS
(`storage.backend: gcs` / `CLEARFLIGHT_ARTIFACT_STORE=gcs`) for machines that do not share a disk.
Undeclared temporary files stay node-local by design, and every instance reconciles its local
`cf-<app_id>` accounts from `applications.runner_uid` (startup + periodic sweep).

## Re-running one step (and resetting downstream)

Every step on the run detail page has a "Rerun" button. It opens a dialog listing the impact; on
confirm it re-executes that step **inside the same run**, resets its downstream steps, and re-runs
them in dependency order.

```text
Click "Rerun" on build/run-build
  → reset: build/run-build, build/write-build-meta, build/flaky-probe,
           verify/*, gate/*, package/*, audit/*, deploy/*, release/*   (21 steps)
  → untouched: prepare/*  (neither depends on build nor is depended on by it)
  → the run returns to running, then success; SSE keeps pushing as usual
```

**Why re-run downstream instead of just greying it out?**

Because resetting without re-running leaves a half-new, half-old intermediate state: downstream
consumes the upstream's **old output**, so the result is simply wrong — and invisibly so, since every
status is green.

**The downstream set** is two hops wide, defined in `clearflight/engine.py::dependent_steps()`:

| Scope | Rule |
|---|---|
| Within a stage | Steps reachable backwards along `needs`, at step granularity |
| Across stages | A stage that depends on this one (transitive closure) contributes **all** its steps — across stages there is no way to know which outputs are used, so take everything |
| `on_failure` stages | Excluded: they only run on failure and are handled separately by the rerun's finishing phase according to this attempt's result |

**Boundaries:**

- **Only terminal runs can rerun** (`success` / `failed` / `canceled`): inserting an execution into a
  running workflow would race the live engine, and the risk far outweighs the benefit. The button is
  hidden while running and the API returns 409
- **`attempt` resets to 1**: it counts retries within one execution, and a manual rerun is a fresh
  execution
- **A missing workspace is rebuilt**: if retention or another instance removed
  `var/workspaces/<run_id>`, the rerun recreates it and restores the run's declared artifacts from
  the artifact store (declared copies only; undeclared temporary files do not come back)
- **Refused when the workflow and history disagree**: if the stage was deleted or renamed, an error
  is better — the semantics do not line up and running it would be wrong anyway. Added steps are
  fine (rows get created)
- **Downstream still skips on failure**: if the rerun fails, steps depending on it do not keep going
  because "they succeeded last time"
- **A previously failed `on_failure` is reset to skipped**: after a successful rerun the previous
  round's notify / rollback result is stale and would mislead
- **Downstream stage `when` is re-evaluated**: a stage skipped on the first run because its condition
  was false will really execute if the condition now holds — no stale verdict is reused
- **Rerunning an approval step requires filling the form again**: the previous `inputs` do not
  auto-approve — otherwise "rerun" becomes a back door around the gate. The old values remain in the
  database, but the gate must be passed once more
- **A stage that never executed still has terminal step states**: for a stage that did not run because
  a dependency failed, `when` was false, or `when` raised, its steps are recorded as `skipped` or
  `failed` rather than leaving no rows at all (otherwise the detail page cannot show what did not run)

The variable table is rebuilt from `run_contexts` on rerun — the in-memory table is gone once the
first execution finishes, and `now` comes from the original `runs.started_at` for reproducibility.
New context rows start at `MAX(seq)+1`, so `flat()` naturally sees the post-rerun values and **old
rows need no deletion**.

API:

```bash
# Impact preview (a pure query)
curl "$BASE/runs/$RUN/rerun-plan?stage=build&step=run-build"

# Submit the rerun (202)
curl -X POST "$BASE/runs/$RUN/rerun" -H 'Content-Type: application/json' \
     -d '{"stage":"build","step":"run-build"}'
```

> Steps are addressed by name rather than step_id: the latter looks like
> `<run_id>-<idx>-<stage>-<pos>-<name>`, contains `-`, and the stage name may contain special
> characters — unreliable in a URL.

---

## Step role gates (`step.roles`)

By default any member can approve a manual step. To restrict "only QA may sign off UAT", declare
`roles` on the step:

```yaml
stages:
  - name: uat
    steps:
      - name: sign-off
        module: debug
        trigger: manual
        roles: [qa]              # must hold the qa role; omitted = any member
      - name: deploy-prod
        needs: [sign-off]
        module: shell
        args: { cmd: "./deploy.sh prod" }
```

| Case | Who may approve |
|---|---|
| `roles` not declared | Any application member (the default, exactly as before) |
| `roles` declared | Anyone holding **any** of them |
| Application admin | Always (otherwise the last admin changing teams freezes the process) |
| System admin / operations token | Always |

**Roles belong to an application**, not globally: the same person can be `qa` in application A and
only `developer` in application B. The built-in roles are `admin` / `developer`; everything else is
created by an application admin under "Members → Roles" (`qa`, `release-manager`, …). One person can
hold several roles at once (`developer` + `qa`).

Role names are lowercase (`a-z0-9_-`), so write `qa`, not `QA` — an uppercase role is rejected at
load time. `validate` also warns when a role is not defined in this application (only an
administrator can then pass the gate). Writing `roles` on a step that does not declare `manual`
still makes it a gate: the step waits, and the roles decide who may release it.

**A declared gate waits on every entry point.** `trigger: manual` on a step — or at workflow level —
means a person releases it, whether the run was started from the Web UI, the API, a client token, a
release, a schedule or the CLI. There is no per-run switch to skip it: otherwise the token that
submitted the run would be the one approving the gate, and the approval would be a formality. A step
that writes `trigger: auto` inside a `trigger: manual` workflow overrides the workflow default; a
step that writes nothing runs automatically.

`roles:` narrows **who** may release the gate; `inputs:` additionally collects values before
release. Both gate on their own, whatever the trigger says. A rejection returns 403 with
`details.required` (the roles needed) and `details.yours` (yours); the run detail page shows
"requires qa" on that step directly, instead of making you click to find out.

```bash
# Create a role (application admin)
curl -s -X POST $BASE/api/v1/applications/default/roles \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"qa","display":"Quality sign-off"}'

# Grant it to someone (full replacement; including admin makes them an admin)
curl -s -X PUT $BASE/api/v1/applications/default/members/<user_id>/roles \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"roles":["developer","qa"]}'
```

---

## Manual input gates (`step.inputs`)

As soon as a step declares `inputs`, reaching it **stops the run and waits for the user to fill in a
form** (similar to a Jenkins input step). The values are stored, injected into the template context,
and readable by this step and every later one.

```yaml
stages:
  - name: deploy
    steps:
      - name: confirm
        module: command
        inputs:
          - key: version
            label: Release version
            type: string
            required: true
            pattern: '^\d+\.\d+\.\d+$'   # validated server-side with re.fullmatch
            help: Semantic version
          - key: env
            label: Target environment
            type: choice
            choices: [staging, prod]
            default: staging
          - key: skip_tests
            label: Skip regression tests
            type: bool
            default: false
        args:
          cmd: "echo release={{ inputs.confirm.version }} -> {{ inputs.confirm.env }}"

      - name: record
        needs: [confirm]
        module: command
        args:
          cmd: "echo recorded={{ inputs['deploy/confirm'].version }}"   # fully qualified reference
```

### Field specification

| Field | Type | Meaning |
|---|---|---|
| `key` | string | Variable name, `^[A-Za-z_][A-Za-z0-9_]*$`; unique within a step |
| `label` | string | Form label, defaults to `key` |
| `type` | string / number / bool / choice | Control type, defaults to `string` |
| `required` | bool | Required |
| `default` | any | Default value; a `choice` default must be inside `choices`. A `string` default may be a template rendered against the run context (e.g. `default: "{{ ctx.steps.bump.next_version }}"`), so the form pre-fills with a value computed earlier in the run; an undefined variable degrades to an empty default |
| `choices` | list | Only for `choice` |
| `pattern` | string | Only for `string`; server-side `re.fullmatch` |
| `placeholder` / `help` | string | Form hints |

### Referencing: isolated per step, two forms

Input values are **stored in isolation** by `(stage, step)` (reusing the unique slot
`(run_id, scope, stage, step, key)` in `run_contexts`), so same-named fields in different steps land
in different rows and never overwrite each other:

```yaml
- name: confirm
  inputs: [{key: version, type: string, required: true}]
  args: {cmd: "echo release={{ inputs['deploy/confirm'].version }}"}
- name: hotfix
  inputs: [{key: version, type: string, required: true}]
  args: {cmd: "echo hotfix={{ inputs['deploy/hotfix'].version }}  stable={{ inputs['deploy/confirm'].version }}"}
```

| Form | When it works |
|---|---|
| `{{ inputs['<stage>/<step>'].<key> }}` | **Always** (recommended, unambiguous) |
| `{{ inputs.<step>.<key> }}` | Only when the step name is **unique in the whole workflow** — with duplicates the shorthand is not registered, to avoid pointing somewhere ambiguous |

> The separator is `/`, not `.`: `inputs['a/b']` is a subscript and has no attribute-chain
> ambiguity, whereas `inputs.a.b` first evaluates the attribute `inputs.a` and breaks the chain if it
> does not exist.

**Gate semantics:** a step with `inputs` always waits for the form — there is no switch that skips
it, because otherwise there would be no user input. Such a step is marked `manual` until submitted.

**Persist first, then release:** `submit_inputs` writes the values into `run_contexts` and refreshes
the in-memory view *before* waking the blocked worker, avoiding a race where the worker wakes up and
cannot see them.

### Submitting

**Web UI:** on the run detail page a step that needs a form expands one automatically (replacing the
usual "Trigger" button); submitting releases it and refreshes the page.

**REST API:**

```bash
# List every step in this run that needs a form (field spec + submitted values)
curl "$BASE/runs/$RUN/input-forms"

# The spec of a single step
curl "$BASE/runs/$RUN/steps/deploy/confirm/inputs"

# Submit (400 on validation failure; details.errors is {field: reason})
curl -X POST "$BASE/runs/$RUN/steps/deploy/confirm/inputs" \
     -H 'Content-Type: application/json' \
     -d '{"values": {"version": "2.1.0", "env": "prod"}}'
```

The "Waiting for input" card on the run detail page renders the fields as a form; submitting
releases the step, no need to know the endpoint.

> **Process boundary**: the gate's wait/release state is **in-process**, so a submission must reach
> the process hosting this run — the same address the UI itself uses. There is no "start another
> process to approve" path.

Runnable examples: `examples/workflow-features.yml` (the `approval` stage, all four input types + a `roles` gate) and `examples/ci.credential-demo.yml` (with `user_credentials` notes).

---

---

## Workflow source: a git repository and run-time snapshots

By default workflows are bare files in a server-side directory (`CLEARFLIGHT_WORKFLOW_DIRS`; under
multi-tenancy, `apps/<id>/workflows/`) — fine for a local trial, wrong for a team: not in version
control, no history, anyone can edit.

Give an application a **workflow git repository** and its workflow directory becomes the repository
checkout:

```bash
# Pass the repository and, for private repos, a token at registration (syncs once immediately)
POST /api/v1/applications
{"id":"123456789012345","name":"team-pay",
 "workflow_repo":"git@git.example.com:team/workflows.git",
 "workflow_branch":"main","workflow_subdir":"pipelines",
 "scm_token":"glpat-xxxxxxxx"}

# Later, change the source on its own (this is where a credential name is used) / sync manually
POST /api/v1/applications/123456789012345/workflow-repo
{"workflow_repo":"https://git.example.com/team/workflows.git",
 "scm_credential":"git-deploy-key"}
POST /api/v1/applications/123456789012345/workflow-sync
```

| Field | Meaning |
| --- | --- |
| `workflow_repo` | `http(s)://` / `git://` / `ssh://` / `user@host:path` / a local absolute path. **`ext::` is rejected** (it can run arbitrary commands through clone), as are addresses starting with `-` |
| `workflow_branch` | Branch / tag / commit, default `main` |
| `workflow_subdir` | Subdirectory holding the workflows, default the repository root |
| `scm_token` | **Registration only**: the access token for a private repository. The server creates an `scm` credential **under the new application** and binds it, then syncs immediately — the plaintext goes only into encrypted storage and the response returns just the credential name |
| `scm_username` | Username to pair with `scm_token`, inferred per host by default: `x-access-token` for GitHub, `oauth2` for GitLab, `git` otherwise |
| `scm_credential` | The name of an `scm` credential (`username` / `password` / `ssh_key_data`). During a sync `workflow_sync` creates its own 0700 temp directory, writes an askpass script and `id_key`, points `GIT_SSH_COMMAND` at it, and deletes it on exit (**it does not rely on the credential type's `file` injector**) |

> `scm_credential` is **a credential name**, not a token, and **cannot be used at registration**:
> the application does not exist yet, so it cannot own a credential and referencing one by name must
> fail (before 2.20.0 this reported `Credential not found: ghp_...`; 2.21.0 turns it into a 400 that
> points at `scm_token`). To register with a private repository, pass `scm_token` — the
> server creates a credential named after the repository host (`https://github.com/...` →
> `scm-github-com`). Only when changing the source later is a credential name used: since 2.20.0 it is
> a dropdown in the UI listing **the current application's** `scm` credentials, and the "Workflow
> source" entry on an application card fetches credentials for **that** application too.
>
> After configuring a repository URL, "Save and sync" waits at most 90 seconds on the front end (the
> backend's own git limit is 300 seconds). On a sync failure the dialog stays open and shows git's
> error verbatim; even on a timeout the configuration is saved, and "Sync repository" retries later.

**Syncing is explicit; nothing is pulled automatically before a run.** Change the repository without
syncing and the application stays on the previous `rev`, showing `rev @ branch (synced at …)`. A
failed sync **clears `rev` and records the error**, never passing the old `rev` off as new content.

### Run-time snapshots

When a run is submitted, the yml text is stored in `runs.workflow_yaml` (the authoritative copy)
and cached at `run_dir/workflow.yml` for compatibility, while the `runs` row also records
`workflow_rev` + `workflow_sha256`:

```bash
GET /api/v1/runs/<run_id>/workflow     # the exact text this run used
```

From then on anything that "looks back at this run's definition" — reruns, the input spec of a manual
gate, `/input-forms` — **reads the snapshot**. Whatever happens to the source directory later cannot
affect a run that has already started.

> **Boundary**: only the workflow yml text is snapshotted; playbooks / templates / src are not copied
> (large, often binary). For full reproducibility, pin the `rev` in the workflow repository itself —
> `workflow_rev` is already recorded on the run and, together with the yml text, answers "which
> version did this run use".

---

---
name: clearflight-workflow
description: Author, validate and install a ClearFlight workflow (pipeline) YAML — stages, steps, needs, manual approval gates, vars, artifacts, credentials, and running a Jenkins job from a step. Use when asked to create a pipeline, add or reorder a stage or step, put an approval before deploy, call Jenkins, or fix a workflow that ClearFlight refuses to run.
---

# Authoring a ClearFlight workflow

A workflow is one YAML file. ClearFlight reads it from the application's workflow directory (or
from the checkout of that application's workflow git repository). The file name does not matter;
`name:` is the identity. Nothing runs until a release or a manual run starts, and the platform
release policy is evaluated at that moment.

## Connect

```bash
BASE="${CLEARFLIGHT_URL:-http://127.0.0.1:8899}"
TOKEN="${CLEARFLIGHT_TOKEN:?set CLEARFLIGHT_TOKEN to a client token or the operator token}"
APP="${CLEARFLIGHT_APP:-default}"

api() {
  curl -sS -H "Authorization: Bearer $TOKEN" \
       -H "X-Application-Id: $APP" -H 'Content-Type: application/json' "$@"
}
```

An application client token already pins its application; sending a different `X-Application-Id`
then answers 403. The operator token (`CLEARFLIGHT_AUTH_TOKEN`) and a signed-in system admin are
not pinned.

## 1. Pick the application and learn where its workflows live

```bash
api "$BASE/api/v1/applications" | jq '.[] | {id, name, workflow_source, workflow_repo, workflow_branch, workflow_subdir}'
```

| `workflow_source` | Where the YAML must end up | How you install it |
| --- | --- | --- |
| `local` | the default application: the `workflow_dirs` in `config.yaml` (default `./examples`); any other application: `<data_dir>/apps/<id>/workflows/` | write the file on the server |
| `git` | the checkout of `workflow_repo` (`workflow_subdir` inside it, `workflow_branch` as the ref) | commit and push, then `POST /applications/{id}/workflow-sync` |

If the API is the only access you have and the source is `local`, say so instead of pretending:
there is no HTTP endpoint that writes workflow files. The options are the git source or someone
with shell access on the host.

## 2. Write the YAML

```yaml
name: payment-api-release        # identity, unique per application; file name is irrelevant
description: Build, test, approve, deploy
vars:
  app_dir: /srv/payment
  version: "1.4.0"               # quote versions: 1.4.0 is a string, 1.4 is not
env:
  MAVEN_OPTS: "-Xmx1g"
credentials: [registry]          # names, never literals; values live in the credential store
stages:
  - name: build
    steps:
      - name: compile
        module: shell
        args:
          cmd: "cd {{ app_dir }} && mvn -B compile"
      - name: test
        module: shell
        needs: [compile]         # same stage: explicit order
  - name: deploy
    needs: [build]               # across stages
    steps:
      - name: approve
        module: debug
        trigger: manual          # a human gate; policy rules can require this
      - name: rollout
        module: shell
        needs: [approve]
        args:
          cmd: "./deploy.sh {{ version }}"
```

Keys that exist, and nothing else:

| Level | Keys |
| --- | --- |
| workflow | `name`, `description`, `version`, `vars`, `env`, `on_failure`, `stages`, `credentials`, `user_credentials`, `trigger`, `timeout`, `notify` |
| stage | `name`, `display`, `needs`, `when`, `parallel`, `env`, `artifacts`, `steps`, `credentials`, `user_credentials` |
| step | `name`, `needs`, `module`, `args`, `playbook`, `tasks`, `description`, `register`, `when`, `ignore_errors`, `retries`, `retry_delay`, `retry_backoff`, `retry_max_delay`, `retry_jitter`, `timeout`, `env`, `artifacts`, `outputs`, `credentials`, `user_credentials`, `trigger`, `inputs`, `roles` |

- Names of stages and steps are plain identifiers: no `/`, `..` or spaces. A stage's steps form
  their own DAG via `needs`; a failing step skips everything downstream of it.
- `when` accepts `always()`, `success()`, `failed()`, `{{ name }}_status` and
  `stages.<stage>.status`; a false condition means **skipped**, not failed.
- A step named in `needs` must exist in the same stage; a stage named in `needs` must exist.
  Dependencies point at names declared earlier.
- `on_failure` names stages that must also be declared; it is not a free-form hook.
- Built-in variables: `run_id`, `workflow`, `workspace`, `artifacts_dir`, `clearflight_home`,
  `clearflight_examples`, `now`, `component`, `application_id`, `user`, `user_id`, `user_source`.
  They are written last and cannot be overridden by `vars`.
- On a release, `component_meta` carries `{name, branch, custom}`: `branch` is the branch chosen
  in the release dialog (or the component's saved branch) and `custom` is the component
  template's values by field key. Read it explicitly, e.g.
  `{{ component_meta.custom.jdk | default('17') }}`; it is absent for direct runs and schedules.
- `artifacts:` paths are relative to `{{ workspace }}`. Only files inside the workspace can be
  collected.
- Modules: the `clearflight_*` set (version bump, HTTP check, Docker build, Sonar scan/gate,
  Python script, Jenkins job, Jenkins log extract) plus the built-in executor's modules — `shell`, `command`, `raw`,
  `script`, `copy`, `template`, `file`, `stat`, `find`, `git`, `uri`, `set_fact`, `debug`,
  `fail`, `assert`, `lineinfile` — and any custom module under `modules/`. With Ansible
  installed, its whole module library and `playbook:` are available too. A system admin can
  list custom modules with `GET /api/v1/modules`.
- Never inline a secret in `args` or `env`. Declare a credential name and reference it; values are
  injected only into that step's process.

### Run context and credentials

Every run has one context: initial variables, built-in metadata, manual-input submissions and the
result of every step that already finished. Any later step can read it, across stages, and it is
still queryable from the run detail page after the run ends. All persisted values are redacted.

| What you want | Reference it as | Notes |
| --- | --- | --- |
| Workflow `vars` / launch params | `{{ version }}`, `{{ ctx.vars.version }}` | Quote versions in `vars`; a missing flat name renders empty |
| Built-in run metadata | `{{ run_id }}`, `{{ workspace }}`, `{{ ctx.env.run_id }}` | `run_id`, `workflow`, `workspace`, `artifacts_dir`, `now`, `component`, `application_id`, `user`… |
| Result of a step | `{{ ver.next_version }}` (its `register` name) or `{{ ctx.steps.bump.next_version }}` | `ctx.stages.<stage>.<step>` when two stages reuse a step name |
| A step's own `outputs:` map | `{{ register_name.outputs.key }}` | For `clearflight_python_script`, values published with `clearflight.set_output()` land here |
| Manual gate form values | `{{ inputs['deploy/confirm'].version }}` | Always subscript with `stage/step`; `{{ inputs.confirm.version }}` only when the step name is unique |
| Declared credential field | `{{ cred.<name>.<field> }}` | e.g. `{{ cred.jenkins.password }}`; bracket form `{{ cred['my-api'].token }}` or underscore alias `{{ cred.my_api.token }}` for hyphenated names |

- **Step names with `-` need subscript syntax**: `{{ ctx.steps['unit-test'].status }}`. The dotted
  form `ctx.steps.unit_test` silently renders empty.
- **Credentials are declared, never inlined.** Put `credentials: [name]` on the workflow, stage or
  step (inner wins, merged by name); `user_credentials: [type]` resolves the run initiator's own
  token and never falls back to an application credential. A missing credential fails preflight
  before any stage starts. Only credentials declared for that step are exposed to it.
- **What gets redacted.** Secret values registered for the run become `********` in logs, persisted
  step `args`/results/outputs and context rows. Writing a secret into a workspace file is not
  blocked at write time, but if the file matches `artifacts:` and contains an original secret value
  the whole artifact batch is rejected (`ArtifactSecretError`); transformed values (base64, slices)
  evade both. When a temporary secret file is unavoidable, `umask 077`, write it outside the
  artifact glob, and delete it before the step ends.
- **Seed values flow forward, not backward.** A step's `register` cannot overwrite `vars`/params or
  built-ins; downstream steps read it from the context or the flat variable name. A failed or
  skipped step still writes a state object (`status`, `failed`, `msg`), so `on_failure` stages can
  read why.

### Running a build in Jenkins

When the build already lives in Jenkins — its agents, its plugins, its credentials — do not
rewrite it as `shell:`. Call the job from a step and keep ClearFlight for the ordering, the
approval and the evidence. Module: `clearflight_jenkins_executor` (custom, shipped in
`modules/`; `GET /api/v1/modules` confirms it is visible to this application).

The credential is the usual pair: a **Username & Password** credential holds the Jenkins user as
`user` and the API token as `password` (a custom type with an `api_token` field works the same
way). Declare the name once, reference the fields in `args` — the token never appears in the YAML.

```yaml
credentials: [jenkins]              # workflow level: every step may use {{ cred.jenkins.* }}

stages:
  - name: build
    steps:
      - name: jenkins
        module: clearflight_jenkins_executor
        timeout: 6000                   # must exceed queue_timeout + build_timeout
        args:
          url: "{{ jenkins_url }}"
          user: "{{ cred.jenkins.user }}"
          api_token: "{{ cred.jenkins.password }}"
          job: platform/payments/service  # plain path: nested folders, not /job/... segments
          parameters:
            BRANCH: "{{ branch | default('main') }}"
            VERSION: "{{ ver.next_version }}"
            DRY_RUN: false              # sent as DRY_RUN=false
          queue_timeout: 600            # waiting for a free executor
          build_timeout: 5400           # the build itself
        register: jk
        artifacts:
          - {name: console, path: "jenkins/*.log"}
          - {name: status,  path: "jenkins/*.json"}
```

Three numbers, three different failures — keep them apart, because each one has a different fix:

| Number | Expires when | What happens |
| --- | --- | --- |
| `queue_timeout` (300s) | no executor picked the item up | fails, quoting Jenkins' own `why` ("waiting for next available executor") |
| `build_timeout` (3600s) | the build started but never finished | the build is stopped (`stop_on_timeout`), its console is still kept, the step fails |
| the step's `timeout:` (600s by default) | the engine kills the module | nothing stops the Jenkins build afterwards — it keeps running unattended |

So a long build needs an explicit `timeout:` above `queue_timeout + build_timeout`; the platform
default of 600s (`execution.step_timeout`) silently truncates a step that is patiently waiting.

What comes back:

| Output | Meaning |
| --- | --- |
| `jk.result` | `SUCCESS` / `FAILURE` / `UNSTABLE` / `ABORTED` / `NOT_BUILT`; empty while running |
| `jk.passed` | `true` only for `SUCCESS` — the fact, not the verdict |
| `jk.phase` | `queued` / `running` / `finished` / `timed_out` / `cancelled` (`planned` in check mode) |
| `jk.build_number`, `jk.queue_id`, `jk.build_url`, `jk.duration_ms` | to point a human at the build |
| `jk.console_log`, `jk.report` | workspace-relative paths of the two files |
| `jk.log_tail` | last 40 lines, already masked |
| `jk.artifacts` | workspace-relative paths of Jenkins **job artifacts** downloaded with `collect_artifacts: true` (empty otherwise) |
| `jk.artifact_errors` | one line per archived artifact that could not be downloaded (the build result still stands) |

Whether the *step* fails is a separate decision from what the build did: `fail_on` makes it.
The default is `[FAILURE, UNSTABLE, ABORTED, NOT_BUILT]`, so a flaky test that turns a build
UNSTABLE fails the pipeline; `fail_on: [FAILURE]` lets UNSTABLE through, `fail_on: []` only
reports. On failure `msg` names the phase that expired and the last meaningful console line.

**A build longer than a step may live.** Split it: trigger with `wait: false` (`jk.queue_id`
returns immediately), wait in the next step with `queue_id`. Pass `job` in both — the queue item
disappears from Jenkins a few minutes after the build starts, and the module then resolves the
build number through the job's own `builds[queueId]` index instead of guessing `lastBuild`:

```yaml
# one stage, two steps: trigger now, wait later
- name: trigger-e2e
  module: clearflight_jenkins_executor
  args: {url: "{{ jenkins_url }}", user: "{{ cred.jenkins.user }}",
         api_token: "{{ cred.jenkins.password }}", job: e2e/full-suite, wait: false}
  register: fired

- name: wait-e2e
  needs: [trigger-e2e]
  module: clearflight_jenkins_executor
  timeout: 7200
  args: {url: "{{ jenkins_url }}", user: "{{ cred.jenkins.user }}",
         api_token: "{{ cred.jenkins.password }}", job: e2e/full-suite,
         queue_id: "{{ fired.queue_id }}", queue_timeout: 600, build_timeout: 6600}
```

**Archived Jenkins artifacts.** By default only the console and status report are kept. Add
`collect_artifacts: true` to download the build's archived artifacts (the files on the Jenkins
build page) into `jenkins/artifacts/<build_number>/<relativePath>` and expose them to the step's
`artifacts:`, so ClearFlight stores them like any other artifact:

```yaml
- name: jenkins
  module: clearflight_jenkins_executor
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.password }}"
    job: platform/payments/service
    collect_artifacts: true
    artifact_include: ["target/*.jar", "reports/**"]   # optional globs on relativePath
    artifact_max_bytes: 100000000                      # per-file cap, 0 disables
  artifacts:
    - {name: console, path: "jenkins/*.log"}
    - {name: status,  path: "jenkins/*.json"}
    - {name: build,   path: "jenkins/artifacts/**/*"}
```

`artifact_dir` changes the destination directory. Download paths are validated (no `..`,
absolute paths or escapes), written atomically, and a failed/oversized download is recorded in
`jk.artifact_errors` / the report instead of hiding the build result. The downloaded files are
subject to the normal artifact secret scan when collected.

**Extract values from the console log.** `clearflight_jenkins_log_extract` reads the console
file the executor wrote (`{{ jk.console_log }}`) — or fetches `consoleText` with
`url` + `job` + `build_number` — and pulls out the value of each keyword you name. Each value
is returned under its own key, ready for `{{ extracted.purl }}`:

```yaml
- name: extract
  module: clearflight_jenkins_log_extract
  args:
    log_file: "{{ jk.console_log }}"
    keywords: [purl, version]          # purl=... / purl: ... / "purl": "..."
  register: extracted

- name: publish
  module: clearflight_jenkins_log_extract
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.password }}"
    job: platform/payments/service
    build_number: "{{ jk.build_number }}"
    keywords:
      purl: 'PURL\s*=\s*(\S+)'         # custom regex: group 1 (or named group `value`)
      image: {pattern: 'digest: (sha256:\S+)', required: false}
```

A bare keyword matches `key=value`, `key: value`, `key=>value`, `key:=value` and quoted JSON
pairs, case-insensitively, with ANSI colour codes stripped; a mapping value is a regex. When a
keyword repeats, `counts` has the total, `prefer: last|first` picks the returned value (default
`last`), `lines` gives its line number and `matches` keeps up to `max_matches` values. A keyword
with no match fails the step (`fail_on_missing: true`, the default) unless `fail_on_missing:
false`, per-keyword `required: false`, or a `default` is given; unmatched names are still listed
in `missing`. Extract results also live under `values` (use that for names colliding with
module result keys). The token is only used for the request and never appears in the result.

**Re-collect a build that already ran.** `build_number: 1042` reads an existing build's result
and console into the same artifacts and returns them; nothing is triggered, `changed` is false.
That is how a rerun or an audit gets the evidence of the original build.

Three details that bite later, not now:

- The console copy is **masked** before it is written: the token and any parameter whose name
  looks secret (`*TOKEN*`, `*PASSWORD*`, `*SECRET*`…) become `********`. The engine refuses an
  artifact batch containing credential plaintext, so without masking the log — the one you want
  most — is the file that would be dropped.
- `parameters` is a dict or a `k=v` string; booleans go out lowercased because Jenkins compares
  strings. `jk.parameters` echoes what was sent, masked the same way.
- A self-signed internal Jenkins needs `verify_ssl: false` on the step; there is no global switch.

## 3. Validate before installing

```bash
jq -n --rawfile y pipeline.yml '{content: $y}' |
  api -X POST "$BASE/api/v1/workflows/validate" -d @-
# {"valid": true, "errors": [], "workflow": {...}}   or   {"valid": false, "errors": ["..."]}
```

`validate` only parses; it writes nothing and needs no installed file. Fix every error before
continuing — an installed-but-invalid workflow makes the application's workflow list look broken.

## 4. Install

Local source (on the server):

```bash
install -m 0644 pipeline.yml "<workflow_dir>/payment-api-release.yml"
```

Git source:

```bash
# in a clone of workflow_repo, on workflow_branch, under workflow_subdir
git add payment-api-release.yml && git commit -m "ci: add payment-api-release" && git push
api -X POST "$BASE/api/v1/applications/$APP/workflow-sync" -d '{}'
# then check workflow_sync_error on GET /applications; an empty string means the sync landed
```

## 5. Confirm

```bash
api "$BASE/api/v1/workflows" | jq '.[] | select(.name=="payment-api-release") | {name, path, total_steps}'
api "$BASE/api/v1/workflows/payment-api-release" | jq '{stages: [.stages[].name]}'
api "$BASE/api/v1/workflows/payment-api-release/compliance" |
  jq '{enforced, blocked, compliant, violations}'
```

The compliance report is the same check the run will perform: `enforced: false` means no policy
applies (or it is off), `blocked: true` means a release would now be refused with
`422 policy_violation`.

## Rules that bite

- **A manual gate is `trigger: manual` on a step (or on the workflow).** A human-sounding name is
  not a gate; policy rules look at the trigger. A declared gate waits on every entry point — Web UI,
  API, client token, release, schedule, CLI — and nothing in the request can skip it. A step that
  declares nothing runs automatically, so write the gate explicitly where you want one.
- **`vars` are strings when interpolated.** `version: 1.4` loses the trailing zero; quote it.
- **YAML 1.1 booleans.** A bare `on:` key is parsed as `true` — ClearFlight uses `on_failure`, and
  the release/run trigger lives on the component, not in the workflow.
- **Skipped is not failed.** `needs` on a skipped step skips its dependents too; use
  `when: always()` when a cleanup step must run regardless.
- **A name is an identity.** Renaming a workflow silently creates a second one; the old one stays
  until its file is removed.
- **The file is the truth.** Editing a workflow changes what the next run does, but never rewrites
  a finished run's record.

## Checklist

- [ ] YAML closes with `valid: true` from `/workflows/validate`
- [ ] `GET /workflows` lists the new name in the intended application
- [ ] every `needs` resolves; no duplicate stage or step names
- [ ] no secret literal in `args` / `env`
- [ ] approval steps carry `trigger: manual`
- [ ] a Jenkins step's `timeout:` is above `queue_timeout + build_timeout`
- [ ] `GET /workflows/{name}/compliance` is `blocked: false`

# ClearFlight workflow examples

Reference workflows for authoring ClearFlight pipelines. Nothing here is installed automatically:
copy a file into your application's workflow directory (or its workflow git repository) and adapt it.

| File | Read it when |
| --- | --- |
| `workflow-features.yml` | **The main reference.** Every workflow/stage/step key, gates, inputs, roles, context references, built-ins, artifacts, report lights, Python SDK step, rollback/notify and the loader's limits, in one annotated file |
| `quickstart.yml` | The smallest runnable pipeline: stages, `needs`, `register`, flat and structured context reads, a skipped/ignored step |
| `ci.release-pipeline.yml` | The standard release skeleton (`build → deployment → test → release → post-release`, `rollback` on failure). Components bind this pipeline by default |
| `ci.jenkins.yml` | External Jenkins integration: `clearflight_jenkins_executor` (queue/build timeouts, archived artifacts) + `clearflight_jenkins_log_extract` |
| `ci.credential-demo.yml` | Application credentials, personal (`user_credentials`) credentials, injection forms and log redaction |
| `ci.sonar.yml` | External SonarQube scan + quality gate (`clearflight_sonar_scan`) |
| `scripts/status_light.py` | A complete `clearflight_python_script` script showing every public SDK call and `clearflight.report.json` |
| `playbooks/*.yml` | Plain Ansible playbooks referenced from a step with `playbook:` |
| `ledger-templates/springboot-cicd.json` | Release-evidence template (a separate feature; see `docs/release-evidence.md`) |

## Run and install

```bash
# Validate without writing anything (writes nothing, needs no installed file)
jq -Rs '{content: .}' examples/workflow-features.yml |
  curl -sS -X POST "http://127.0.0.1:8899/api/v1/workflows/validate" \
       -H 'Content-Type: application/json' -d @-
# -> {"valid": true, "errors": [], "warnings": []}

# Local workflow directory (default application): <data_dir>/workflows (default var/workflows)
cp examples/workflow-features.yml var/workflows/

# Git-sourced application: commit/push into the app's workflow repo, then
# POST /api/v1/applications/<id>/workflow-sync
```

Examples are reference material; nothing reads this directory at runtime.

## Workflow schema

Only these keys exist; anything else is rejected at load time.

| Level | Keys |
| --- | --- |
| workflow | `name`, `description`, `version`, `vars`, `env`, `tools`, `on_failure`, `stages`, `credentials`, `user_credentials`, `trigger`, `timeout`, `notify` |
| stage | `name`, `display`, `needs`, `when`, `parallel`, `env`, `artifacts`, `steps`, `credentials`, `user_credentials` |
| step | `name`, `needs`, `module`, `args`, `playbook`, `tasks`, `description`, `register`, `when`, `ignore_errors`, `retries`, `retry_delay`, `retry_backoff`, `retry_max_delay`, `retry_jitter`, `timeout`, `env`, `artifacts`, `outputs`, `credentials`, `user_credentials`, `trigger`, `inputs`, `roles` |
| task (inside `tasks:`) | `name`, `module`, `args`, `playbook`, `when`, `ignore_errors` |
| input (inside `inputs:`) | `key`, `label`, `type`, `required`, `default`, `placeholder`, `pattern`, `help`, `choices` |
| notify entry | `channel` (`webhook`/`email`), `"on"` (`failure`/`success`/`recovered`), `url`, `headers`, `to`, `subject_prefix` |
| artifact entry | `"glob"` or `{name: <handle>, path: <glob>}` |

- **Dependencies**: `step.needs` is in-stage only; `stage.needs` links stages; `on_failure` must name
  declared stages. Cycles, self-deps, unknown names fail at load time.
- **Parallelism**: within a stage, steps without `needs` run concurrently, layer by layer; `needs`
  is also the variable-visibility boundary (steps in one layer cannot see each other's registers).
  `parallel: false` forces declaration-order serial. Global default is
  `CLEARFLIGHT_STAGE_PARALLEL_DEFAULT`; concurrency ceiling is `CLEARFLIGHT_MAX_PARALLEL_STEPS`.
- **`when`** is a plain expression, never `{{ }}` (`when: "go_prod|bool"`). False = `skipped` (not
  failed). Supported predicates on **stage-level** `when`: `always()`, `success()`, `failed()`,
  `skipped()`, `<stage>_status`, `stages.<stage>.status`, and `ctx.*`. Put `failed()` on a stage,
  not a step (step-level predicates are dummies); on a step use `ctx.steps['x'].status == 'failed'`.
- **`outputs:`** publishes named rendered values after the step finishes; **`register:`** stores the
  whole module result; **`set_fact`** writes context variables. None may shadow built-ins, `tools`
  or workflow `vars` (rejected at load time).
- **`tasks:`** runs several modules in declaration order inside one step. Mutually exclusive with
  `module` / `playbook`.
- **`trigger`**: `auto` (default) or `manual`. Only a written `manual` is a gate. A step's
  `trigger: auto` overrides workflow `trigger: manual`.
- **Gates**: a step waits (`status: waiting`, mirrored to stage/run/release) on every entry point
  when it declares `trigger: manual`, `inputs:` or `roles:`. Nothing in the launch request skips it.
  An approval/input gate timeout only records the message and keeps it waiting; a late approval
  still works.
- **`roles`**: `[qa]` — lowercase `^[a-z][a-z0-9_-]{1,31}$`; holder of any listed app role or an
  admin may release. Unknown roles warn at validate.
- **`inputs`**: four types `string` / `number` / `bool` / `choice`; key
  `^[A-Za-z_][A-Za-z0-9_]*$`, unique per step; `choices` only for `choice`; `pattern` only for
  `string`; `default` may be a template rendered against the run context.
- **`tools`**: workflow-level map `name: /absolute/path` (`^[a-z][a-z0-9_]{0,31}$`). `{{ tools.name }}`
  renders the path and its directory is prepended to every step's PATH; existence is checked at
  preflight as the step user. Ask the host: `GET /api/v1/system/tools`.
- **Timeout**: step `timeout` is per attempt (default `execution.step_timeout`, 600 s); workflow
  `timeout` terminates the run as `timed_out`. A step timeout is reported through
  `ignore_errors` as `ignored`.
- **Retries**: `retries` 0..10; `retry_delay` ≥ 0; `retry_backoff: fixed | exponential`;
  `retry_max_delay` ≥ 0 (exponential cap); `retry_jitter` 0..1 (±).
- **Names**: stage and step names are plain identifiers — no `/`, `..`, spaces, `\` or NUL.
- **Artifacts**: paths/globs relative to `{{ workspace }}`; only files inside the workspace are
  collected. Named artifacts are referenced as `{{ artifacts.<stage>.<name> }}` (a list). Only the
  latest row wins on rerun. Files containing an original secret are rejected as a batch.
- **States**: `pending → running → waiting → running → success | failed | skipped | canceled |
  timed_out`; a step with `ignore_errors` records `ignored` and counts as success downstream.

## Context, namespaces and built-ins

Every run has one context, built from initial vars, built-in metadata, submitted inputs and each
finished step's result/`outputs`/`set_fact`. Redacted before persistence; survives the run
(Context tab, `GET /api/v1/runs/<id>/context`).

| You want | Write | Notes |
| --- | --- | --- |
| Workflow var / run param | `{{ version }}`, `{{ ctx.vars.version }}` | Quote version strings in `vars` (`"1.4.0"`); missing flat name renders `""` |
| Built-in | `{{ run_id }}`, `{{ ctx.run.run_id }}` | `ctx.env` is the deprecated alias of `ctx.run` |
| Register result (flat) | `{{ ver.next_version }}` | Last write wins for the same key |
| Register result (structured) | `{{ ctx.steps.bump.next_version }}`, `{{ ctx.stages.build.bump.status }}` | Keys are step names verbatim; hyphen names need subscript: `{{ ctx.steps['unit-test'].status }}` |
| Step `outputs:` | `{{ register.outputs.key }}` | e.g. `{{ report_light.outputs.status }}` |
| Manual input | `{{ inputs['deploy/confirm'].version }}` | Always works. `{{ inputs.confirm.version }}` only when the step name is unique (and has no `-`) |
| Named artifact | `{{ artifacts.package.archive }}` | List of workspace-relative paths; `| first` for one |
| Credential field | `{{ cred.registry.password }}` | Only for steps declaring it. Hyphen names: `{{ cred['my-api'].token }}` or `{{ cred.my_api.token }}` |
| Failed/skipped/ignored step | `{{ ctx.steps['risky'].failed }}`, `.status`, `.msg` | Failed and skipped steps still write state |

Built-in variables (always present, never overridable; written last):

| Variable | Meaning |
| --- | --- |
| `run_id` | This run's ID |
| `workflow` | Workflow name |
| `workspace` | Per-run writable working directory |
| `artifacts_dir` | Collected artifact directory |
| `clearflight_home` / `clearflight_examples` | ClearFlight installation root / examples directory |
| `now` | Run start time (a rerun keeps the original `started_at`) |
| `component` | Component name on a release; `""` for direct runs/schedules |
| `application_id` | Owning application ID |
| `user` / `user_id` / `user_source` | Initiator display name / ID / source (`session`, `token`, `anonymous`, `client`, `cli`, `schedule`) |
| `component_meta` | Release only (absent on direct runs/schedules): `{name, branch, custom}`; read `{{ component_meta.custom.<field> | default('x') }}` |

Credentials: declare names at workflow/stage/step (`credentials: [name]`, inner wins, merged by
name); only declared credentials reach that step's process. Never inline secrets. Missing
credentials fail preflight. Values are masked as `********` in logs, results, outputs and context.
`user_credentials: [type]` resolves the initiator's own token and never falls back to an
application credential; the same name may not appear under both keys.

## Python script steps and the SDK

`clearflight_python_script` runs one `.py` file from the centrally configured reviewed git
repository (`modules.python_script.repo` in `config.yaml` / `CLEARFLIGHT_PY_SCRIPT_REPO`), pinned
to a full commit sha. The step declares `args: {ref, script, ...}` — `repo` is refused in a step,
so every script goes through the one reviewed repository. See `examples/workflow-features.yml`
(`report` stage) and the full script at `examples/scripts/status_light.py`. The repository host
must also be listed in `modules.python_script.allowed_hosts` (empty = nothing allowed; `file`
allows `file://`).

Inside the script, `import clearflight` is a read-only snapshot installed by the launcher:

```python
import clearflight

image = clearflight.var("image", "default")                # vars/run params; no default -> raises
sha = clearflight.steps["checkout"].get("stdout", "")      # earlier step result
res = clearflight.results("unit-test", {})                 # same, readable error/default
token = clearflight.credential("registry", "password")     # only declared credentials
strategy = clearflight.input("strategy", "rolling", stage="approval", step="release_approval")
path = clearflight.artifact_path("dist/app.tar.gz")        # restore a named artifact locally
clearflight.log(f"tagging {image}:{sha}")                  # run log line
clearflight.set_output("tag", f"{image}:{sha}")            # -> {{ reg.outputs.tag }}
clearflight.artifact("out/result.json")                    # annotate; collect via step artifacts
clearflight.fail("check failed: HTTP 503", code=2)         # readable failure, no traceback
```

Full surface: `vars`, `params`, `var()`, `env`, `run`, `workflow`, `stage`, `step`, `steps`,
`results()`, `stages`, `inputs`, `input()`, `credential()`, `credential_names()`, `artifacts`,
`artifact_path()`, `outputs`, `set_output()`, `set_outputs()`, `log()`, `fail()`, `artifact()`,
`workspace`, `run_id`, `step_name`, `stage_name`, `context`, `as_dict()`, `ClearFlightError`,
`ClearFlightFailed`. Values must be JSON-serialisable (others become `str()`). System is read-only
except the workspace; `allow_network` and `allow_subprocess` default to true; `allow_native`
defaults false; direct `os.system`/`os.popen`/`os.exec*`/`os.spawn*`/`os.fork*` always raise.

## Report lights (`clearflight.report.json`)

A step may write `clearflight.report.json` in the workspace and collect it via `artifacts:`:

```json
{"schema": "clearflight.report/v1", "summary": "3/3 green",
 "fields": [{"key": "tests", "label": "Unit tests", "value": "success",
             "status": "green", "format": "text"}]}
```

`key` matches `^[a-z][a-z0-9_.-]{0,31}$`, max 10 fields, `status` is per field
(`green`/`amber`/`red`, omit for no light), `format` is `text`/`code`/`link`, label ≤ 32, value
≤ 200. Release evidence templates read these via `source: report` (`pick: value` or `status`).

## Modules

Call any module with `module: <name>` and pass its inputs under `args:` (`args` may be a dict or an
Ansible-style free-form string). `GET /api/v1/modules` lists what the deployment exposes.

- **Built-in executor / Ansible modules**: `shell`, `command`, `raw`, `script`, `copy`, `template`,
  `file`, `stat`, `find`, `git`, `uri`, `set_fact`, `debug`, `fail`, `assert`, `lineinfile`
  (with Ansible installed, its whole module library and `playbook:` are available too).
- **ClearFlight custom modules (`modules/`)**: `clearflight_version_bump` (next semver),
  `clearflight_http_check` (HTTP status/body gate), `clearflight_hello` (template module),
  `clearflight_sonar_scan` / `clearflight_sonar_gate` (SonarQube scan + quality gate),
  `clearflight_docker_build` (images/tags/build args, registry password over stdin),
  `clearflight_jenkins_executor` (trigger a Jenkins job, wait with separate queue/build
  timeouts, keep console/status/archived artifacts), `clearflight_jenkins_log_extract` (pull
  keyword values such as `purl` from a Jenkins console log), `clearflight_python_script` (pinned
  git script with the `clearflight` SDK). Details: `docs/extending.md`.

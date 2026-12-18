---
name: clearflight-python-script
description: Author a ClearFlight Python script step (clearflight_python_script) — a workflow module that runs a pinned Python file from a git repository, reads run context and declared credentials via import clearflight, publishes outputs and artifacts, and logs with automatic credential redaction. Use when asked to write custom Python logic in a pipeline, read workflow variables or credentials from a script, or move shell logic into a Python step.
---

# Authoring a ClearFlight Python script step

`clearflight_python_script` fetches one Python file from a git repository, pins the checkout to a
commit, and runs it as a workflow step. The script is a participant in the run: it reads the run
context and the credentials the step declares, writes structured outputs for later steps, and logs
to the run log. Use it when a shell command would be twenty lines of quoting and cleanup, or when
the logic needs an API call, retries or JSON handling.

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

## Prerequisite: configure the reviewed repository and allow its host

Python script steps fetch from **one centrally configured repository** — the repository URL is not
a workflow option, so every script must go through that repository's review process. A system
administrator sets it in `config.yaml` or the environment:

```yaml
modules:
  python_script:
    repo: "https://git.example.com/ci/approved-scripts.git"   # required
    allowed_hosts: "git.example.com,*.corp.example"           # host of that repo, required too
# or CLEARFLIGHT_PY_SCRIPT_REPO=https://... and CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS=git.example.com
```

An empty `repo` means no script step can run; an empty allow-list means no host is allowed (secure
defaults). `file://` works only when `allowed_hosts` contains the token `file`. Workflows must not
pass `repo:` in `args:` — the module refuses it; pass only `ref` and `script`. Confirm the module
is visible with `GET /api/v1/modules`.

## 1. Workflow YAML

```yaml
name: python-step-demo
vars:
  image: payment-api
credentials: [registry]          # workflow-level binding; a step can also declare its own
stages:
  - name: build
    steps:
      - name: checkout
        module: shell
        args:
          cmd: "git rev-parse --short HEAD > commit.txt"
      - name: tag
        module: clearflight_python_script
        needs: [checkout]
        credentials: [registry]  # the script can read only what is listed here
        timeout: 600
        args:
          ref: 4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39   # full commit sha in the reviewed repo
          script: scripts/tag.py
          args: ["--image", "{{ image }}"]
        register: tag
        artifacts:
          - "out/*.json"         # workspace-relative globs collected by the platform
      - name: push
        module: shell
        needs: [tag]
        args:
          cmd: "echo pushing {{ tag.outputs.tag }}"
```

- `ref` should be a full commit sha. A tag or branch needs `allow_unpinned: true`; the resolved
  commit is returned so the run record still says what ran.
- The script lives at `script:` inside the repository; its directory is appended to `sys.path` so
  it can import sibling modules, but cannot shadow `clearflight` or the standard library.
- **Private repository authentication is per step — the application SCM credential is not
  inherited automatically.** When an application is registered with an SCM token, ClearFlight
  creates a credential on the Credentials page named from the repository **host** (not the repo
  name): `scm-<host slug>`, lowercased with non-alphanumerics replaced by `-` and truncated to
  52 characters. For `https://alm-github.systems.uk.hsbc/43616689/workflow` the name is
  `scm-alm-github-systems-uk-hsbc`; the auto username is `x-access-token` for GitHub hosts,
  `oauth2` for GitLab hosts and `git` otherwise. That credential is bound to
  `applications.scm_credential` and used by workflow sync and component builds, but a workflow
  step only receives credentials listed in its own `credentials:` — declare it explicitly, then
  feed the password to the module through an environment variable rather than `token:` in YAML:

```yaml
credentials:
  - scm-alm-github-systems-uk-hsbc        # workflow-level; a step can also declare its own

stages:
  - name: evidence
    steps:
      - name: extract-log
        module: clearflight_python_script
        credentials: [scm-alm-github-systems-uk-hsbc]
        env:
          # Hyphenated credential names need bracket subscript syntax in templates
          GIT_TOKEN: "{{ cred['scm-alm-github-systems-uk-hsbc'].password }}"
        args:
          ref: 570ed566257f9df9c2f1fb42410fcb033c588a5b
          script: scripts/extract_jenkins_log.py
          token_env: GIT_TOKEN
          token_user: x-access-token     # GitHub hosts; module default is oauth2
```

  If the credential was renamed or created by hand, use the exact name shown on the Credentials
  page. A missing declaration, an empty `token_env` variable, or a `cred` reference without the
  matching `credentials:` entry leaves git with no token; the module sets `GIT_ASKPASS=/bin/false`
  and `GIT_TERMINAL_PROMPT=0` on purpose, so the failure reads
  `git fetch failed: error: unable to read askpass response from '/bin/false' / fatal: could not
  read Username for 'https://…': terminal prompts disabled (fallback: local)`. It is an auth
  wiring problem, not a username-format problem or a server permission error.

## 2. The script: `import clearflight`

The platform launcher injects a read-only `clearflight` module before the first line of user code.
It is a snapshot taken at step start: mutating the dicts changes nothing in the run.

```python
import clearflight

image = clearflight.var("image", "default")           # workflow vars + run params
sha = clearflight.steps["checkout"].get("stdout", "").strip()
tag = f"{image}:{sha}" if sha else f"{image}:latest"

token = clearflight.credential("registry", "password")  # only credentials declared for this step
headers = {"Authorization": f"Bearer {token}"}

clearflight.log(f"tagging {tag}")                     # run log line (stdout, flushed)
clearflight.set_output("tag", tag)                    # -> {{ tag.outputs.tag }} downstream
clearflight.artifact("out/result.json")               # annotation; collection follows artifacts:
```

### Context API

| Call | Returns / does |
| --- | --- |
| `clearflight.context` | Full read-only snapshot of the context payload (`run`, `workflow`, `stage`, `step`, `vars`, `params`, `env`, `steps`, `stages`, `inputs`, `artifacts`, `workspace`) |
| `clearflight.run` / `clearflight.workflow` / `clearflight.stage` / `clearflight.step` | Metadata dicts for the run, workflow, current stage and current step |
| `clearflight.env` | Built-in run metadata: `run_id`, `workflow`, `workspace`, `artifacts_dir`, `now`, `component`, `application_id`, `user`, and other built-ins |
| `clearflight.vars` / `clearflight.var(name, default=None)` | Workflow `vars` plus launch parameters. Without a default a missing name raises `ClearFlightError` instead of returning `None`; pass a default explicitly when optional |
| `clearflight.params` | The subset the user typed when starting the run |
| `clearflight.steps` / `clearflight.results(name, default=None)` | Results of earlier completed steps (`rc`, `stdout`, `stderr`, `outputs`, `status`, `failed`, `msg`, module fields). `results()` gives a readable error when the step never ran |
| `clearflight.stages` | Step results grouped by stage (`clearflight.stages["<stage>"]["<step>"]`) |
| `clearflight.inputs` / `clearflight.input(key, default=None, stage=None, step=None)` | Values submitted to a manual-input gate. Looks at this step's own submission, then a unique other gate; name the gate when ambiguous |
| `clearflight.credential(name, field=None)` / `clearflight.credential_names()` | A declared credential's whole dict or one field; `credential_names()` returns names only, never values. An undeclared name raises and lists what is bound |
| `clearflight.set_output(key, value)` / `clearflight.set_outputs(**kwargs)` | Publish outputs for later steps; values must be JSON-serialisable (other objects arrive as `str()`) |
| `clearflight.outputs` | Dict of outputs published by this step so far (the same mapping `set_output()` writes); it is returned as the step's `outputs` |
| `clearflight.log(message, level="info")` | Write a line to the run log; `level` is prefixed as `[clearflight:<level>]` and the record is still stdout |
| `clearflight.fail(message, code=1)` | Fail the step now with a readable message and no traceback; raises `clearflight.ClearFlightFailed` |
| `clearflight.artifact(path)` | Record intent and show the file in the step result; actual collection still uses the step's `artifacts:` globs |
| `clearflight.artifacts` / `clearflight.artifact_path(name, timeout=300.0)` | Named artifacts collected earlier in this run (`{stage: {label: [workspace path]}}`), and the absolute path of one: checks the workspace first, otherwise the service restores it from the artifact store (GCS or local) into the workspace and returns the absolute path. `timeout` bounds the wait for the restore |
| `clearflight.workspace` / `clearflight.run_id` / `clearflight.step_name` / `clearflight.stage_name` | Paths and identifiers commonly needed in a script |
| `clearflight.as_dict()` | JSON-serialisable snapshot of everything the script can see, for debugging; lists credential names, never values |
| `clearflight.ClearFlightError` | Base exception raised by the SDK for missing variables, unknown credentials, unwritable paths, failed restores; `clearflight.ClearFlightFailed` is its subclass for `fail()` |

The full public SDK surface is the list above (plus `clearflight.__version__`, currently `"2"`).
The script can only read the context; it cannot rewrite the context of other steps, `vars`,
inputs, built-ins or `context.json`. Use `set_output()` to hand results forward.

### Credentials and redaction

- Declare credential names on the workflow, stage or step (`credentials: [registry]`, or
  `user_credentials: [jira]` for the initiator's personal token). Values arrive only for names the
  step declares: the module reads a 0600 handover file/pipe, unlinks it before user code runs, and
  never puts credentials in argv, environment variables or `context.json`.
- Secret field values are registered with the run's redaction table. Anything written to the run
  log through `clearflight.log()`, `print()` or stderr is masked to `********` before persistence,
  including values read back from a file. Masking is literal value replacement, so transforming a
  secret first (base64, URL encoding, slicing, re-joining) can evade it — never print secrets.
- Writing a secret into a workspace file is allowed (the platform cannot intercept arbitrary file
  writes). If that file is matched by `artifacts:` and contains an original secret value (text file
  up to 1 MB, value at least 8 characters), the whole artifact batch is rejected with
  `ArtifactSecretError`; short secrets and transformed values are not detected. If a temporary
  file is unavoidable, `umask 077`, keep it out of artifact globs, and delete it before the step
  ends.
- Step `env:` receives only explicitly passed variables plus `PATH`, `HOME`, `LANG`, `TZ`; the
  service environment (`CLEARFLIGHT_DB_URL`, keys) never reaches the script. Do not inject
  credential plaintext into `env:` if `clearflight.credential()` can supply it instead.

### Logging and failure conventions

- Prefer `clearflight.log("...", level="warning")` for progress and decisions; `print()` works too
  and lands in the run log line by line. Keep logs factual — no secret values even though logs are
  masked.
- Use `clearflight.fail("deploy check failed: HTTP 503", code=2)` for an expected business
  failure; an uncaught exception fails the step with its traceback.
- Keep stdout bounded (`max_output_bytes`, default 1 MB per stream); truncation is marked on stderr
  and recorded in `security_warnings` so a cut log is not mistaken for a complete one.

## 3. Module options

All options go under `args:` on the step.

| Option | Default | Meaning |
| --- | --- | --- |
| `repo` / `ref` / `script` | required | Git URL (allow-listed host), commit-ish, `.py` path inside the repository |
| `args` | `[]` | Arguments passed to the script, list or shell-like string |
| `context` | `auto` | `auto` injects `import clearflight` when a context exists; `require` fails without it; quote `"off"` to run with no SDK (YAML 1.1 reads bare `off` as false) |
| `token_env` / `token` / `token_user` | empty | Private repository token. Prefer `token_env` pointing at a step `env:` fed by `{{ cred.* }}`; `token` inline stays in the workflow file |
| `allow_unpinned` | `false` | Permit a tag or branch as `ref` (they can move between runs) |
| `protect_system` | `true` | Mount the interpreter, site-packages, `/etc`, `/bin` and service code read-only. Only the workspace and a private `/tmp` stay writable; fails when the host cannot provide the namespace |
| `allow_network` | `true` | `false` puts the script in an empty network namespace (hard guarantee) |
| `allow_subprocess` | `true` | `false` refuses every `subprocess`/audit-hook spawn; direct `os.system`/`os.popen`/`os.exec*`/`os.spawn*`/`os.fork*` are always refused |
| `allow_native` | `false` | Allow `ctypes` native library loading; leave off unless required |
| `writable_paths` | `[]` | Extra writable directories, must resolve inside the workspace |
| `env` | `{}` | Extra environment variables for the script |
| `workdir` | workspace | `workspace` (default) or `repo` (read-only checkout) or a workspace-relative subdirectory |
| `run_as` | current | Run as this user; requires the module process to be root |
| `timeout` / `max_memory_mb` | `300` s / `512` MB | Process-group timeout and `RLIMIT_AS`; also `max_repo_mb` (256), `max_output_bytes` (1 MB) |
| `python` / `expected_sha256` | empty | Interpreter override / fail unless the script file hashes to this sha256 |
| `cleanup` | `false` | Delete the checkout after the step; off so later steps can reuse it |

## 4. Outputs, artifacts and results

- Outputs published by `set_output()` are returned in the step result's `outputs` dict: reference
  them downstream as `{{ <register>.outputs.<key> }}` (e.g. `{{ tag.outputs.tag }}`) or
  `{{ ctx.steps['<step-name>'].outputs.<key> }}`. Hyphenated step names need subscript syntax.
- Files written under the workspace are collected only when matched by the step's or stage's
  `artifacts:` patterns. `workdir: workspace` (the default) makes relative paths land there;
  `workdir: repo` is read-only.
- Read an upstream artifact without re-deriving its path with `clearflight.artifact_path()`. The
  argument is the workspace-relative path: either pass it through `args:` from
  `{{ artifacts.<stage>.<label> }}` or look it up in `clearflight.artifacts`:

```python
rel = clearflight.artifacts["build"]["report"][0]   # e.g. "out/report.json"
path = clearflight.artifact_path(rel)               # absolute path in the workspace
data = open(path, encoding="utf-8").read()
```

  If the workspace no longer has the file (another node, deleted intermediate), the service
  restores it from the configured artifact store (GCS bucket or local artifacts dir) into the
  workspace; the script itself never holds cloud credentials. A missing path, traversal (`..`),
  or artifact that was never collected in this run raises `ClearFlightError` listing candidates.
- Module result fields: `commit`, `repo`, `ref`, `script`, `sha256`, `rc`, `stdout`, `stderr`,
  `outputs`, `artifacts`, `context`, `sandbox`, `network_isolated`, `pinned`.

## Rules that bite

- **The repository is configured centrally and the allow-list is empty by default.** If the step
  fails immediately with "no script repository is configured", set `modules.python_script.repo` /
  `CLEARFLIGHT_PY_SCRIPT_REPO`; with a host refusal, the repository host is not in
  `modules.python_script.allowed_hosts` / `CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS`.
- **Never pass `repo:` in a step's `args:`.** The step is refused; scripts live in the one reviewed
  repository and a workflow only names `ref` and `script`.
- **Pin the commit.** A branch ref without `allow_unpinned: true` is refused; a pin that no longer
  exists fails instead of falling back to the branch head.
- **Only declared credentials exist.** `clearflight.credential("x")` raises unless `x` is in the
  step/stage/workflow `credentials:` (or `user_credentials:` for personal tokens). Reading a
  credential does not widen the log: secret values are masked, but never print them deliberately.
  An application's auto-created SCM credential is not in a step's credentials unless the step (or
  its stage/workflow) lists it explicitly — see the host-derived `scm-<host slug>` naming above.
- **The script runs with the service's Python interpreter.** A shebang line does not choose the
  runtime; relative imports from the repository root need the script's own directory (already on
  `sys.path`).
- **The sandbox is not a container.** `allow_native`, subprocesses and network access hand more
  reach to the code; close `allow_network` / `allow_subprocess` for scripts that do not need them,
  and keep the release policy's `forbid_module` if only some authors may use the module.

## Validate and confirm

```bash
# validate the workflow YAML before installing it
jq -n --rawfile y pipeline.yml '{content: $y}' |
  api -X POST "$BASE/api/v1/workflows/validate" -d @-
# confirm the module is installed and visible
api "$BASE/api/v1/modules" | jq '.[] | select(.name=="clearflight_python_script")'
```

## Checklist

- [ ] Script is in the centrally configured repository (`modules.python_script.repo`) and its host is allow-listed
- [ ] Workflow `args` names only `ref` + `script` (no `repo:`)
- [ ] `ref` is a full commit sha (or `allow_unpinned: true` is intentional)
- [ ] Credential names are declared on the step/stage/workflow, not inlined in `args`/`env`
- [ ] Script reads context through `import clearflight`; no reads of sibling step internals
- [ ] Outputs use `clearflight.set_output()`; downstream uses `{{ reg.outputs.key }}`
- [ ] Upstream artifacts are read via `clearflight.artifact_path()` (not hard-coded artifact-store paths)
- [ ] Artifacts are declared and do not contain credential plaintext
- [ ] Step `timeout:` exceeds the script's expected runtime; workflow YAML validates
- [ ] Network/subprocess/native switches match what the script actually needs

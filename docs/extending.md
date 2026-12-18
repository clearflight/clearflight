# Execution backends and custom modules

> The two execution backends, and how to extend the engine with custom modules
> (including the sandboxed `clearflight_python_script`). Extracted from `README.md`
> in 3.3.0.

---

## Execution backends

| Backend | Notes |
|---|---|
| `ansible` | `ansible_runner.run(module=..., host_pattern=localhost, module_args=...)`, parsing `event_data.res` for the structured result |
| `local` | Built-in executor implementing `command / shell / raw / script / copy / template / file / stat / find / git / uri / set_fact / debug / fail / assert / lineinfile` |

Both backends **support custom modules** (see the next section): ansible finds them through `-M` on
the runner command line (only when the step actually uses a custom module or runs a playbook — a
plain `shell` step does not carry the executor's module search path, and the path is never exported
as `ANSIBLE_LIBRARY`), while the built-in executor follows
ansible's module protocol (`{"ANSIBLE_MODULE_ARGS": {...}}` on stdin, JSON on stdout).

Selection: `CLEARFLIGHT_BACKEND=auto|ansible|local`. With `auto`, ansible is preferred; if the import
fails, the self-check ping fails, no structured result comes back, or it times out, it falls back to
the built-in executor and marks the step `backend=local`. Before falling back it checks whether the
built-in executor actually knows the module: if `local` does not know it either, **no fallback
happens** and ansible's real error is preserved (so "module does not exist" is not disguised as
"unsupported module").

> The ansible backend starts one ansible process per step (roughly 0.6–2s of overhead); for speed set
> `CLEARFLIGHT_BACKEND=local`.
---

## Custom modules (extension point)

When the built-in modules are not enough, drop a **single-file script** into `modules/` (or a directory
named by `CLEARFLIGHT_MODULE_DIRS`) — **the filename is the module name**, so
`clearflight_http_check.py` is called from a workflow as `module: clearflight_http_check`. Names are
matched case-sensitively and verbatim: `Clearflight_http_check` will not resolve.

Put the file in `modules/` and refresh "System → Modules" to see it (with the three documentation
blocks rendered, an options table, and examples); no registration, no restart. A new module can be
copied from `modules/clearflight_hello.py`. For a `.py` module the shebang does not choose the
runtime — Python modules always run on the service's own interpreter (see the pitfalls below).

```yaml
stages:
  - name: gate
    steps:
      - name: homepage
        module: clearflight_http_check
        args: { url: "https://example.com", status: [200], timeout: 10 }
        register: probe
      - name: next
        module: clearflight_version_bump
        args: { version: "1.4.2", part: minor }
        register: ver
      - name: show
        module: debug
        args: { msg: "{{ ver.next_version }} / {{ probe.status_code }}" }
```

### Conventions

| Item | Convention |
|---|---|
| Location | `modules/*.py` or `*.sh` (**no recursion into subdirectories**); files starting with `_` are skipped (reserved for templates / shared code) |
| Naming | Starts with a lowercase letter; the `clearflight_` prefix is the convention (an `af_` prefix is legacy). A name that matches a built-in **uses your version** |
| Documentation | Write `DOCUMENTATION` / `EXAMPLES` / `RETURN` in the module (the ansible community convention); the Modules page (system administrators only) renders them directly |
| Dependencies | Standard library only, so it runs on machines with or without ansible |
| Cache | The directory fingerprint is cached for 10s and invalidated when files change; `POST /api/v1/modules/reload` forces a rescan |

### Module skeleton

`modules/clearflight_hello.py` is the template. It has two parts:

```python
#!/usr/bin/python3          # 1) ignored for .py: the service runs Python modules on its own interpreter

DOCUMENTATION = """          # 2) three documentation blocks: the UI and the API display these
module: clearflight_hello
short_description: Say hello, optionally writing the greeting to a file idempotently
options:
  name: {description: Who to greet, type: str, default: world}
  fail: {description: Fail on purpose when true, type: bool, default: false}
"""
EXAMPLES = """..."""
RETURN = """..."""

try:                        # 3) fixed skeleton, copy it wholesale: with ansible, use the official
    from ansible.module_utils.basic import AnsibleModule   #    AnsibleModule; without it, the minimal shim
except ImportError:
    ...                     #    (reads {"ANSIBLE_MODULE_ARGS": {...}} from stdin, writes JSON to stdout)

def main():                 # 4) business logic: this is the part you change
    module = AnsibleModule(argument_spec={...}, supports_check_mode=True)
    if module.check_mode:   #    check_mode reports "what would happen"; do not actually change anything
        module.exit_json(changed=False, msg="[check] ...")
    module.exit_json(changed=True, msg="...", greeting="...")   # extra fields land in register
```

### Running a Python script from a git repository (`clearflight_python_script`)

`shell` is the lowest common denominator: quoting, escaping, and error handling take twenty lines where
Python takes three. This module adds **custom logic** — the equivalent of a Groovy job in Jenkins: the
script is not a black box, it can read this run's context and the credentials this step declares, and
hand results to later steps.

The script lives in **one centrally configured git repository** (so users can contribute their own
scripts through the repository's review process, and a workflow can never point at an unreviewed
repository). The repository URL is set in `config.yaml` (`modules.python_script.repo`); the workflow
only names `ref + script`, and the module fetches, pins, executes, and records.

```yaml
- name: build-tag
  module: clearflight_python_script
  register: tag
  credentials: [registry]              # the script can read only what is declared here
  args:
    ref: 4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39   # full commit sha
    script: scripts/tag.py
- name: push
  needs: [build-tag]
  module: shell
  args:
    cmd: 'docker push {{ tag.outputs.tag }}'
```

`scripts/tag.py`:

```python
import clearflight

sha = clearflight.steps["checkout"]["commit"][:7]        # results of earlier steps
tag = f"{clearflight.var('image')}:{sha}"                # workflow vars + run parameters
reason = clearflight.input("reason")                     # the approval reason typed by a human (when an input step exists)
token = clearflight.credential("registry", "password")   # only this step's declared credential; the value never reaches the log
clearflight.log(f"tagging {tag}")
clearflight.set_output("tag", tag)                       # -> ctx.steps.<name>.outputs.tag / {{ reg.outputs.tag }}
clearflight.artifact("build.json")                       # annotation only; collection still follows the step's artifacts:
```

`clearflight.input(key)` reads the value a **manual-input gate** submitted. It looks first at
this step's own submission, then at the single other gate in the run that submitted `key` — the
cross-step pattern above works unchanged. When several gates submit the same `key` the lookup is
ambiguous, so it raises and lists the candidate gates; disambiguate by naming the gate:
`clearflight.input("reason", stage="uat", step="sign-off")`.

| What lives in `clearflight` | What it is |
|---|---|
| `clearflight.vars` / `clearflight.params` / `clearflight.var(name, default)` | The variable table (workflow `vars` + run parameters); without a default a missing name raises rather than quietly becoming `None` |
| `clearflight.steps` / `clearflight.results(name)` | Results of completed steps (`rc` / `stdout` / `outputs` / `status`) |
| `clearflight.inputs` / `clearflight.input(key)` / `clearflight.input(key, stage=…, step=…)` | Values submitted through the manual form |
| `clearflight.credential(name, field=None)` / `clearflight.credential_names()` | Credentials declared by this step (field-level reads) |
| `clearflight.set_output(k, v)` / `clearflight.set_outputs(**kw)` | Outputs handed to later steps (JSON values: str / number / bool / list / dict) |
| `clearflight.log()` / `clearflight.fail(msg)` / `clearflight.artifact(path)` | Write a run log line / fail with one sentence (no traceback) / annotate an artifact |
| `clearflight.artifacts` / `clearflight.artifact_path(name)` | Named artifacts already collected (`{stage: {label: [path]}}`) / absolute path of one; returns the workspace file when present, otherwise the service restores it from the artifact store (GCS or local) into the workspace first |
| `clearflight.context` / `clearflight.as_dict()` / `clearflight.workspace` | Full snapshot, introspection for debugging, workspace path |

Outputs are JSON, so a value that is not JSON (`pathlib.Path`, `datetime`, a custom object) is
converted with `str()` when the result is written and arrives downstream as a **string**, not as the
object. That is fine for a path, but convert deliberately — `str(path)` — when you rely on it.

The script's directory is **appended** to the end of `sys.path`: the repository can import its own
modules but cannot shadow `clearflight`, `guard`, or the standard library with a same-named file.

**Configure the repository and allow-list first, or it refuses everything** (deliberate defaults):

```yaml
modules:
  python_script:
    repo: "https://git.example.com/ci/approved-scripts.git"   # the one reviewed repository
    allowed_hosts: "git.example.com, *.corp.com"              # its host must be allowed too
```

Or `CLEARFLIGHT_PY_SCRIPT_REPO=...` / `CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS=git.example.com`. Empty
`repo` means no script step can run; empty `allowed_hosts` means no repository host is allowed.
Workflows cannot pass `repo` (a step that still does is refused with a clear message), so every
script a pipeline runs must have been merged into this reviewed repository.

| Argument | Meaning |
|---|---|
| `ref` / `script` | **full commit sha** (tags and branches need `allow_unpinned: true`) / the `.py` path inside the configured repository (`repo` is not a workflow option) |
| `args` | argv passed to the script (a list or a shell-style string) |
| `context` | `auto` (default, inject when a context exists) / `require` (fail without one) / `off` (no SDK). Write `off` in quotes — `context: "off"`: YAML reads an unquoted `off` as the boolean `false` (the module maps it back, but quoting states the intent) |
| `token_env` | The **environment variable name** holding a private-repo token, injected from a credential via the step's `env:`; do not hard-code it as `token` |
| `protect_system` | Default `true`: mounts the Python installation, `/usr`, `/etc`, `/bin`, and the service's own code **read-only**. The privileges this needs belong to the account the module process runs as — with the ansible backend, ansible's `remote_user` / `run_user`, **not** the account that started the API. When the mount namespace cannot be built the step fails and the message reports the uid and `CapEff` it actually had |
| `allow_network` | Default `true`: the script can reach the network, because calling an API is what this module is for. `false` puts it in an empty network namespace (a hard guarantee: the step fails if the host cannot provide one) |
| `allow_subprocess` | Default `true`: the script may start the CLI tools a pipeline needs through `subprocess`. `false` refuses every spawn at the audit hook; direct `os.system` / `os.popen` / `os.exec*` / `os.spawn*` / `os.fork*` / `os.posix_spawn*` are always refused. A child inherits the read-only system, the rlimits and the user either way |
| `allow_native` | Default `false`: forbids `ctypes` loading native libraries (a channel around the Python-level guard) |
| `writable_paths` | Extra writable directories; must resolve inside the workspace |
| `workdir` | Defaults to the run's workspace (so artifacts are easy to collect); `repo` means the read-only checkout directory |
| `run_as` | Run as the given user (requires the service itself to be root) |
| `max_memory_mb` / `timeout` / `max_repo_mb` | Resource ceilings, default 512 MB / 300 s / 256 MB |
| `max_output_bytes` | Default 1 MB per stream. Truncation is **marked**: a `[clearflight] stdout truncated at N bytes` line goes to stderr and a `security_warnings` entry is recorded, so a cut log cannot be mistaken for a complete one |

A script that writes non-UTF-8 bytes does not lose its log: the bad bytes are replaced with `U+FFFD`,
the rest of the stream is kept, and the step reports that the text is not byte-exact. The same holds
for the commands the built-in backend runs.

Security has **four layers**, each independently verifiable (`tests/test_python_script.py`,
`tests/test_script_context.py`):

1. **Source and code**: host allow-list, full-sha pinning (if the fetch cannot get it, fail — never fall
   back to the branch head), read-only checkout, and `commit/script/sha256` returned; the token travels
   as an environment variable rather than argv/URL, and the process executing the script cannot see it.
2. **Read-only system** (`unshare -m` plus a per-directory `remount,ro,bind`): the Python installation
   and `site-packages`, `/usr`, `/etc`, `/bin`, `/lib*`, the service's own code, the database and key
   files are all read-only — the script cannot modify the interpreter it runs on, nor this platform.
   When the host does not support mount namespaces it **fails outright**, never degrading silently.
3. **Kernel limits**: `prlimit` (CPU / memory / file size / fds / core=0), process-group timeouts, and
   an optional empty network namespace (`allow_network: false`).
4. **Python audit hook**: writes outside the workspace, `ctypes`, and — when a step closes them —
   sockets and spawns are refused **at the call site**, with an error naming the switch to enable;
   symlinks are `realpath`-resolved before the check, so a link pointing at `/etc/shadow` is blocked
   just the same. The hook only sees the Python process: once `subprocess` is in play, the mount
   namespace and the rlimits are the boundary that actually holds. The hook is installed by the
   launcher, so `allow_subprocess: false` is **refused** when a step has no run context instead of
   running unenforced.

**The network and subprocesses are on by default**, deliberately: this module is the admin's escape
hatch — call an internal API, run the tool the vendor only ships as a binary, post a result — and a
script that can neither reach out nor start a process cannot do any of that. What keeps that safe is
not the absence of a socket but the absence of anything worth taking: the service environment never
reaches the script (no `CLEARFLIGHT_DB_URL`, no `SECRET_KEY`), credentials exist only for the ones the
step declares and are redacted from the log, and the system stays read-only. Close either one per step
with `allow_network: false` / `allow_subprocess: false` when a script has no business using it.

Reachability is not the same as authority, and which files the script can *read* is decided by the user
it runs as. Keep `execution.demote: true` (the default): a demoted script cannot read `/etc/clearflight/env`
even though it now has a network. Running the service as root without demote hands the script both.

The credential path is worth spelling out: the engine writes this step's declared credentials to a 0600
file, which the module deletes immediately after reading; the launcher then gets a **process-specific**
copy that the SDK reads and unlinks before the user's first line runs. So a script can only obtain
values through `clearflight.credential()`, and those values are in the redaction registry too — printing
one shows `********` in the log.

> **It is not a container.** Kernel namespaces + rlimits + a Python guard do not equal a VM or seccomp.
> Enabling `allow_native`, or running a subprocess, hands the boundary to the mount namespace and the
> rlimits — the audit hook no longer sees that code. In production still prefer: run the service as
> non-root (`execution.demote: true`), narrow the source allow-list, and use the release standard's
> `forbid_module` to limit who may use it.

### Three verified pitfalls

1. **A `.py` shebang does not choose the runtime.** Python modules always run on the service's own
   interpreter (`sys.executable`), whatever the shebang names: `#!/usr/bin/python3` is 3.6 on
   RHEL 7 / Ubuntu 18.04, where `from __future__ import annotations` fails with "future feature
   annotations is not defined" although the service itself runs on 3.9+. Shell modules still need a
   real absolute shebang (`#!/bin/sh`).
2. **Arguments come from stdin, not argv and not environment variables.** Ansible's `AnsibleModule`
   reads `{"ANSIBLE_MODULE_ARGS": {...}}` from stdin; the built-in executor uses stdin too (with a
   same-named environment variable as a fallback).
3. **Do not import other project files from inside a module.** Ansible copies the module to a temporary
   directory to execute it, so relative imports fail — a module must be self-contained.

### Built-in modules

`clearflight_hello` (the template: arguments / idempotent write / check_mode / failure path),
`clearflight_http_check` (HTTP gate: status code + response body assertions; a failure blocks the whole
stage),
`clearflight_version_bump` (compute the next semantic version for downstream `register` use),
`clearflight_sonar_scan` (a general CI/CD building block: runs `sonar-scanner` and polls the quality
gate, handing the report URL and **the actual value of every gate condition** downstream as a
value-typed artifact for `register`),
`clearflight_sonar_gate` (**checks only** the quality gate without scanning: a gate before deploy, for
when scanning already runs in another CI),
`clearflight_docker_build` (build images with multiple tags / build args / multi-stage targets /
platform / labels, optionally pushing; the registry password goes over stdin, never into argv or the
result),
`clearflight_jenkins_executor` (trigger a Jenkins job, follow the queue item to an executor, wait for the
result and write the console log plus a JSON status report into the workspace so `artifacts:` collects
them; queue timeout and build timeout are separate — keep the step's `timeout:` above their sum, since
the engine kills the module there and a killed module cannot stop the build — and logs are scrubbed of
the token before they are written),
`clearflight_jenkins_log_extract` (read a Jenkins console log from a workspace file, inline text, or
`url` + `job` + `build_number` and return the value of each requested keyword, e.g. `purl`, as clean
register keys; auto matcher for `key=value` / `key: value` / JSON pairs, custom regex per keyword,
ANSI stripping, optional/missing keyword handling, token never returned),
`clearflight_python_script` (fetch a Python script from a git repository **pinned to a commit** and run
it in isolation; see the security notes above).

Example workflows: `examples/workflow-features.yml` (the canonical all-features reference,
including a `clearflight_python_script` step and its SDK script `examples/scripts/status_light.py`),
`examples/quickstart.yml`, `examples/ci.credential-demo.yml`, and `examples/ci.sonar.yml`, all of
which run on both backends; `examples/ci.jenkins.yml` shows the Jenkins integration end to end.

---

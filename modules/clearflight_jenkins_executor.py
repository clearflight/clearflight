#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight_jenkins_executor (custom module): run a Jenkins job and keep the evidence.

Trigger a Jenkins job, wait for it to leave the queue and finish, and leave the console
log plus a status report in the workspace — the step's `artifacts:` then collects them.
With `collect_artifacts: true`, the build's archived Jenkins artifacts (the files on the
build page) are downloaded into `artifact_dir/<build_number>/...` as well:

    - name: jenkins
      module: clearflight_jenkins_executor
      credentials: [jenkins]
      args:
        url: "{{ jenkins_url }}"
        user: "{{ cred.jenkins.user }}"
        api_token: "{{ cred.jenkins.api_token }}"
        job: platform/payments/service
        parameters: {BRANCH: "{{ branch }}", VERSION: "{{ ver.next_version }}"}
      register: jk
      artifacts:
        - {name: console, path: "jenkins/*.log"}
        - {name: status,  path: "jenkins/*.json"}
        - {name: build,   path: "jenkins/artifacts/**/*"}

    - name: show
      module: debug
      args:
        msg: "{{ jk.result }} #{{ jk.build_number }} queue={{ jk.queue_id }} {{ jk.console_log }}"

Design notes (stdlib only, identical on both backends):

- **Queue and build are two different waits.** A Jenkins job can sit in the queue for
  minutes because every executor is busy, and the build itself takes another thirty. One
  timeout for "the whole thing" cannot tell "no executor" from "the tests hang", so
  `queue_timeout` (default 300s) and `build_timeout` (default 3600s) are separate, and the
  failure message says which one expired (with Jenkins' own `why`, e.g. "waiting for next
  available executor").
- **The console log is written to the workspace, not the artifacts dir.** A module only sees
  the workspace; collection is the engine's job (`artifacts:` globs are relative to it). The
  returned `console_log` / `report` are those same relative paths, so a later step can read
  one with `{{ artifacts.<stage>.console | first }}` or just `{{ jk.console_log }}`.
- **Logs are masked before they are written.** `api_token` and the values of secret-looking
  parameters (`*TOKEN*`, `*PASSWORD*`, `*SECRET*`, …) are replaced by `********` in the console
  copy, the report and `log_tail`. Without that, a job printing `curl -u user:$TOKEN` would
  make the engine refuse the whole artifact batch (it scans artifact text for credential
  plaintext) — and the log you need most would be the one missing.
- **Attach, don't re-trigger.** `queue_id` waits on a build a previous step started,
  `build_number` reads an existing build's result and log. Both `changed=false`: nothing was
  triggered. Useful when a build outlives a step, or when re-collecting evidence for a rerun.
- **`wait: false`** triggers and returns immediately with `queue_id`; pair it with a later
  step using `queue_id` when the build is longer than the step's own `timeout` (the engine
  SIGKILLs a module at `timeout`, and a killed module cannot stop the Jenkins build).
- On a build-timeout with `stop_on_timeout=true` (default) the build is stopped through the
  Jenkins API and the step still fails — the console of the aborted build is kept.
"""
from __future__ import annotations

import base64
import fnmatch
import http.cookiejar
import json
import tempfile
import os
import re
import shlex
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DOCUMENTATION = """
module: clearflight_jenkins_executor
short_description: Trigger a Jenkins job, wait for it, and collect the console log as an artifact
description:
  - Triggers a job (with or without parameters), follows the queue item until an executor
    picks it up, then polls the build until it finishes.
  - Writes the console log and a JSON status report into the workspace, so the step's
    C(artifacts:) can collect them (and later steps can read the values via register).
  - Queue timeout and build timeout are separate, because "no free executor" and "the build
    is stuck" need different fixes.
  - Can attach to an existing queue item (C(queue_id)) or build (C(build_number)) instead of
    triggering, in which case changed=false.
  - Fails the step when the result is in C(fail_on) (default FAILURE / UNSTABLE / ABORTED /
    NOT_BUILT). An empty C(fail_on) only reports and never blocks.
options:
  url:
    description: Jenkins base URL, e.g. https://jenkins.example.com
    type: str
    required: true
  job:
    description: Job name; nested folders are written with slashes (platform/payments/service)
    type: str
    required: true
  user:
    description: User name for HTTP basic auth (an API token is the password). Empty means anonymous
    type: str
    default: ""
  api_token:
    description: Jenkins API token. Never returned, and masked in every file this module writes
    type: str
    default: ""
  parameters:
    description: Build parameters (sent as buildWithParameters). A k=v string is also accepted
    type: raw
    default: {}
  queue_id:
    description: Wait on this queue item instead of triggering (pair with C(wait=false) in the
      trigger step)
    type: int
    default: 0
  build_number:
    description: Read this existing build instead of triggering (skips the queue entirely)
    type: int
    default: 0
  wait:
    description: Wait for the build to finish. With false, return right after triggering
    type: bool
    default: true
  queue_timeout:
    description: Seconds to wait for an executor (the "queued" phase); counts against the step
      timeout together with build_timeout
    type: int
    default: 300
  build_timeout:
    description: Seconds to wait for the build itself, after it started. Keep the step's own
      C(timeout:) above queue_timeout + build_timeout -- the engine kills the module at that
      point and a killed module cannot stop the Jenkins build (the platform default step
      timeout is 600s, so a long build needs an explicit `timeout:`)
    type: int
    default: 3600
  poll_interval:
    description: Polling interval in seconds (queue item / build status)
    type: int
    default: 5
  fail_on:
    description: Build results that fail the step; [] reports only
    type: raw
    default: [FAILURE, UNSTABLE, ABORTED, NOT_BUILT]
  stop_on_timeout:
    description: Stop the build through the API when build_timeout expires
    type: bool
    default: true
  log_dir:
    description: Directory (relative to the workspace) for the log and the report
    type: str
    default: jenkins
  tail_lines:
    description: How many console lines to return in log_tail (each line cut at 500 characters,
      the whole tail at 8000)
    type: int
    default: 40
  log_max_bytes:
    description: Cap on the console copy written to the workspace (the tail is kept); 0 disables it
    type: int
    default: 10000000
  collect_artifacts:
    description: Download the build's archived Jenkins artifacts (the files listed on the build
      page) into C(artifact_dir)/<build_number>/... in the workspace; the step's C(artifacts:)
      can then collect them like any other workspace file
    type: bool
    default: false
  artifact_dir:
    description: Directory (relative to the workspace) for downloaded Jenkins artifacts
    type: str
    default: jenkins/artifacts
  artifact_include:
    description: Only download Jenkins artifacts whose relativePath matches one of these globs
      (a list or comma/newline separated string); empty means all. A pattern without a slash
      also matches the file name only
    type: raw
    default: ""
  artifact_max_bytes:
    description: Refuse an individual artifact larger than this many bytes; 0 disables the cap
    type: int
    default: 100000000
  verify_ssl:
    description: Verify the TLS certificate (false for a self-signed internal Jenkins)
    type: bool
    default: true
author: clearflight
"""

EXAMPLES = """
# 1) the normal case: trigger, wait, keep the log as an artifact
- name: integration
  module: clearflight_jenkins_executor
  credentials: [jenkins]                    # user + api_token come from the credential
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.api_token }}"
    job: platform/payments/service
    parameters:
      BRANCH: "{{ branch }}"
      VERSION: "{{ ver.next_version }}"
      DRY_RUN: false
  register: jk
  artifacts:
    - {name: console, path: "jenkins/*.log"}
    - {name: status,  path: "jenkins/*.json"}

# 2) no failure on a flaky test result, but the result is still visible downstream
- name: nightly
  module: clearflight_jenkins_executor
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.api_token }}"
    job: nightly/regression
    fail_on: [FAILURE]                      # UNSTABLE passes
  register: night

# 3) a build longer than a step may live: trigger in one step, wait in another
- name: trigger-e2e
  module: clearflight_jenkins_executor
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.api_token }}"
    job: e2e/full-suite
    wait: false
  register: fired

- name: wait-e2e
  needs: [trigger-e2e]
  module: clearflight_jenkins_executor
  timeout: 7200                             # engine kills the module at this point
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.api_token }}"
    job: e2e/full-suite
    queue_id: "{{ fired.queue_id }}"
    queue_timeout: 600
    build_timeout: 6600                     # keep this below the step timeout
    log_dir: jenkins/e2e

# 4) collect the evidence of a build that already ran (rerun / audit)
- name: evidence
  module: clearflight_jenkins_executor
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.api_token }}"
    job: platform/payments/service
    build_number: 1042
    wait: false                             # already finished: read and return
  artifacts: ["jenkins/*.log", "jenkins/*.json"]
"""

RETURN = """
queue_id:
  description: Queue item id Jenkins assigned (0 when attaching to a build)
  type: int
  returned: always
build_number:
  description: Build number (0 while still queued, or with wait=false)
  type: int
  returned: always
phase:
  description: queued / running / finished / timed_out / cancelled / planned (check mode)
  type: str
  returned: always
result:
  description: Jenkins build result (SUCCESS / FAILURE / UNSTABLE / ABORTED / NOT_BUILT); empty while running
  type: str
  returned: always
passed:
  description: Whether the build itself succeeded (result SUCCESS); whether the step fails is up to fail_on
  type: bool
  returned: always
duration_ms:
  description: Build duration as reported by Jenkins
  type: int
  returned: always
build_url:
  description: URL of the build page
  type: str
  returned: always
queue_url:
  description: URL of the queue item
  type: str
  returned: always
parameters:
  description: Parameters actually sent, with secret-looking values masked
  type: dict
  returned: always
console_log:
  description: Console log path relative to the workspace (empty when it could not be fetched)
  type: str
  returned: always
report:
  description: JSON status report path relative to the workspace
  type: str
  returned: always
log_tail:
  description: Last tail_lines lines of the console log (masked)
  type: str
  returned: always
msg:
  description: One-line summary; on failure it names the phase that expired and the last log line
  type: str
  returned: always
"""

# ---------------------------------------------------------------------------
# Compatibility shim: use the official AnsibleModule when ansible is available,
# otherwise a minimal stand-in. Do not modify this block.
# ---------------------------------------------------------------------------
try:
    from ansible.module_utils.basic import AnsibleModule
except ImportError:  # pragma: no cover - only used when ansible is absent

    def _load_args() -> dict:
        raw = os.environ.get("ANSIBLE_MODULE_ARGS", "")
        if not raw and not sys.stdin.isatty():
            raw = sys.stdin.read()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(data, dict):
            return data.get("ANSIBLE_MODULE_ARGS") or data
        return {}

    class AnsibleModule:  # type: ignore[no-redef]
        """Minimal AnsibleModule: read args from stdin/env, emit JSON on stdout."""

        def __init__(self, argument_spec=None, supports_check_mode=False, **_kw):
            args = _load_args()
            self.check_mode = bool(args.get("_ansible_check_mode", False))
            self.params = {}
            for key, opt in (argument_spec or {}).items():
                opt = opt or {}
                if key not in args or args[key] is None:
                    if opt.get("required"):
                        self._emit(failed=True, msg=f"Missing required argument: {key}")
                    self.params[key] = opt.get("default")
                    continue
                val = args[key]
                if "choices" in opt and val not in opt["choices"]:
                    self._emit(failed=True, msg=f"{key} must be one of {opt['choices']}, got {val!r}")
                self.params[key] = val

        def _emit(self, **kw):
            kw.setdefault("changed", False)
            print(json.dumps(kw, ensure_ascii=False))
            raise SystemExit(1 if kw.get("failed") else 0)

        def exit_json(self, **kw):
            self._emit(failed=False, **kw)

        def fail_json(self, **kw):
            self._emit(failed=True, **kw)


# ---------------------------------------------------------------------------
# Pure helpers: paths, parameter handling, masking, failure decision
# ---------------------------------------------------------------------------

#: Parameter names that must never reach a file or a return value in clear text.
_SECRET_KEY = re.compile(r"(token|passw|secret|credential|api[-_]?key|private)", re.I)

DEFAULT_FAIL_ON = ["FAILURE", "UNSTABLE", "ABORTED", "NOT_BUILT"]


class JenkinsError(Exception):
    """A failure with the facts the step should still report (queue id, build url, …)."""

    def __init__(self, message: str, **fields: Any) -> None:
        super().__init__(message)
        self.fields = fields


def job_path_for(job: str) -> str:
    """`platform/payments/service` -> `/job/platform/job/payments/job/service`.

    Folder jobs are addressed with a `job` segment per level; users write the plain path.
    A literal `job` segment is dropped so both spellings land on the same URL.
    """
    raw = str(job or "").strip()
    if raw.lower().startswith(("http://", "https://")):
        raise JenkinsError(
            f"job takes a name, not a URL: {raw!r} (put the host in `url`)")
    parts = [p for p in raw.strip("/").split("/") if p and p.lower() != "job"]
    if not parts:
        raise JenkinsError("job is required")
    return "".join(f"/job/{urllib.parse.quote(p, safe='')}" for p in parts)


def file_slug(job: str) -> str:
    """A filesystem-safe stem for the log name: `platform/payments/service` -> `platform-…`."""
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(job or "").strip("/"))
    return text.strip("-") or "job"


def as_parameters(value: Any) -> Dict[str, Any]:
    """Accept a dict, a JSON object or an ansible-style `k=v k=v` string."""
    if value in (None, "", {}):
        return {}
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    text = str(value).strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise JenkinsError(f"parameters is not valid JSON: {exc}") from None
        if not isinstance(data, dict):
            raise JenkinsError("parameters JSON must be an object")
        return {str(k): v for k, v in data.items()}
    out: Dict[str, Any] = {}
    for token in shlex.split(text):
        key, sep, val = token.partition("=")
        if not sep or not key:
            raise JenkinsError(f"parameters must be k=v pairs, got {token!r}")
        out[key] = val
    return out


def param_text(value: Any) -> str:
    """Jenkins takes strings; a Python bool must become `true`/`false`, not `True`."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def normalize_fail_on(value: Any) -> List[str]:
    if value is None:
        return list(DEFAULT_FAIL_ON)
    if isinstance(value, str):
        items = [x for x in re.split(r"[,\s]+", value) if x]
    elif isinstance(value, (list, tuple, set)):
        items = [str(x) for x in value]
    else:
        items = [str(value)]
    return [x.strip().upper() for x in items if str(x).strip()]


def decide_failure(result: str, fail_on: List[str]) -> bool:
    return str(result or "").upper() in set(fail_on)


def mask_parameters(params: Dict[str, Any]) -> Dict[str, Any]:
    """Mask values whose *name* says they are secret. Types are kept as sent (strings)."""
    out: Dict[str, Any] = {}
    for key, value in (params or {}).items():
        text = param_text(value)
        out[str(key)] = "********" if _SECRET_KEY.search(str(key)) else text
    return out


def secret_values(params: Dict[str, Any], api_token: str = "") -> List[str]:
    """Concrete strings to scrub from the console copy, longest first.

    Longest first matters: masking `abc` before `abcdef` would leave `******def` behind.
    """
    found: List[str] = []
    if api_token:
        found.append(str(api_token))
    for key, value in (params or {}).items():
        if _SECRET_KEY.search(str(key)):
            text = param_text(value)
            if text:
                found.append(text)
    return sorted({v for v in found if len(v) >= 4}, key=len, reverse=True)


def scrub(text: str, secrets: List[str]) -> str:
    out = str(text or "")
    for value in secrets:
        out = out.replace(value, "********")
    return out


def tail_lines(text: str, count: int, line_limit: int = 500,
               total_limit: int = 8000) -> str:
    """The last `count` lines, flattened so one 50 KB line cannot bloat the step result.

    The module's JSON is written to a 1 MB-capped pipe by the engine; a log line carrying a
    whole JSON payload would otherwise push the result past that cap and break the step.
    """
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if count <= 0:
        return ""
    kept = [(ln[:line_limit] + " …") if len(ln) > line_limit else ln
            for ln in lines[-count:]]
    out = "\n".join(kept)
    if len(out) > total_limit:
        out = "…\n" + out[-total_limit:]
    return out


def truncate_log(text: str, limit: int) -> Tuple[str, bool]:
    """Keep the *tail* of an oversized console: the reason a build failed lives at the end.

    Returns (text, truncated). `limit <= 0` disables the cap.
    """
    raw = str(text or "")
    if limit <= 0:
        return raw, False
    data = raw.encode("utf-8")
    if len(data) <= limit:
        return raw, False
    kept = data[-limit:].decode("utf-8", "replace")
    head = f"[... truncated to the last {limit} bytes by clearflight_jenkins_executor ...]\n"
    return head + kept, True


#: Jenkins' own end-of-build noise: naming "Finished: FAILURE" as the reason explains nothing,
#: the line that matters is the one above it.
_TRAILER = re.compile(r"^(Finished:|ERROR: script returned exit code|\[Pipeline\]|Archiving "
                      r"artifacts|Recording test results)", re.I)


def last_meaningful_line(text: str, limit: int = 200) -> str:
    lines = [ln.strip() for ln in str(text or "").splitlines()]
    for line in reversed(lines):
        if line and not _TRAILER.match(line):
            return line[:limit]
    for line in reversed(lines):
        if line:
            return line[:limit]
    return ""


def queue_id_from_location(location: str) -> int:
    """`http://jenkins/queue/item/17/` -> 17 (0 when the header is absent/odd)."""
    match = re.search(r"/queue/item/(\d+)", str(location or ""))
    return int(match.group(1)) if match else 0


def iso_time(ms: Any) -> str:
    try:
        value = int(ms)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.fromtimestamp(value / 1000).astimezone().isoformat(timespec="seconds")


def human_job(job_path: str) -> str:
    """`/job/platform/job/payments` -> `platform/payments` (for error messages)."""
    return str(job_path or "").replace("/job/", "/").strip("/")


def explain_http(exc: urllib.error.HTTPError, job_path: str) -> str:
    """Turn Jenkins' status codes into the thing the operator has to change."""
    code = int(getattr(exc, "code", 0) or 0)
    job = human_job(job_path)
    if code == 401:
        return ("Jenkins rejected the credentials (401). Check user / api_token: the password "
                "must be an API token, not the account password")
    if code == 403:
        return ("Jenkins returned 403: the account may not build this job, or the CSRF crumb "
                "was refused (anonymous accounts usually cannot read /crumbIssuer)")
    if code == 404:
        return (f"Jenkins returned 404 for job {job!r}: check the name and the folder levels "
                "(platform/payments/service), and that the job still exists")
    if code >= 500:
        return f"Jenkins returned {code} (server error); retry or check the Jenkins logs"
    return f"Jenkins returned HTTP {code}: {getattr(exc, 'reason', '')}"


# ---------------------------------------------------------------------------
# HTTP client: basic auth, CSRF crumb with its session cookie, queue/build reads
# ---------------------------------------------------------------------------


class Jenkins:
    def __init__(self, url: str, user: str = "", api_token: str = "",
                 verify_ssl: bool = True, timeout: int = 30) -> None:
        self.base = str(url or "").strip().rstrip("/")
        if not self.base.lower().startswith(("http://", "https://")):
            raise JenkinsError(f"url must start with http:// or https://, got {url!r}")
        self.user = user
        self.timeout = max(5, int(timeout or 30))
        self._auth = ""
        if user or api_token:
            raw = f"{user}:{api_token}".encode("utf-8")
            self._auth = "Basic " + base64.b64encode(raw).decode("ascii")
        handlers: List[Any] = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
        if self.base.lower().startswith("https://"):
            context = ssl.create_default_context()
            if not verify_ssl:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self._opener = urllib.request.build_opener(*handlers)
        # None = not asked yet, {} = asked and there is no crumb (CSRF disabled / not readable)
        self._crumb: Optional[Dict[str, str]] = None

    # -- low level ---------------------------------------------------------

    def _open(self, method: str, path: str, data: Optional[bytes] = None,
              headers: Optional[Dict[str, str]] = None, timeout: Optional[int] = None):
        url = path if path.startswith(("http://", "https://")) else self.base + path
        req = urllib.request.Request(url, data=data, method=method)
        if self._auth:
            req.add_header("Authorization", self._auth)
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        return self._opener.open(req, timeout=timeout or self.timeout)

    def get_json(self, path: str) -> Dict[str, Any]:
        with self._open("GET", path, headers={"Accept": "application/json"}) as resp:
            body = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(body or "{}")
        except ValueError as exc:
            raise JenkinsError(f"Jenkins returned non-JSON for {path}: {exc}") from None
        return data if isinstance(data, dict) else {}

    def get_text(self, path: str, timeout: Optional[int] = None) -> str:
        with self._open("GET", path, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    # -- endpoints ---------------------------------------------------------

    def crumb_headers(self) -> Dict[str, str]:
        """CSRF crumb for POSTs. Missing issuer (404) or a refusal (403) just means "no crumb"."""
        if self._crumb is None:
            self._crumb = {}
            try:
                body = self.get_json("/crumbIssuer/api/json")
                field = str(body.get("crumbRequestField") or "Jenkins-Crumb")
                value = str(body.get("crumb") or "")
                if value:
                    self._crumb = {field: value}
            except urllib.error.HTTPError:
                pass
            except Exception:  # noqa: BLE001 - a crumb problem must not block the trigger
                pass
        return dict(self._crumb)

    def trigger(self, job_path: str, params: Dict[str, Any]) -> int:
        """Start a build; returns the queue id (0 when Jenkins sent no Location header)."""
        path = f"{job_path}/buildWithParameters" if params else f"{job_path}/build"
        data = b""
        headers = dict(self.crumb_headers())
        if params:
            data = urllib.parse.urlencode(
                {k: param_text(v) for k, v in params.items()}).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            with self._open("POST", path, data=data, headers=headers) as resp:
                location = resp.headers.get("Location", "") or ""
                return queue_id_from_location(location)
        except urllib.error.HTTPError as exc:
            raise JenkinsError(explain_http(exc, job_path)) from None
        except urllib.error.URLError as exc:
            raise JenkinsError(f"Cannot reach Jenkins at {self.base}: {exc.reason}") from None

    def queue_item(self, queue_id: int) -> Dict[str, Any]:
        return self.get_json(f"/queue/item/{int(queue_id)}/api/json")

    def build_info(self, job_path: str, number: int) -> Dict[str, Any]:
        return self.get_json(f"{job_path}/{int(number)}/api/json")

    def console(self, job_path: str, number: int) -> str:
        # A big log on a slow link needs more than the 30s a JSON call gets.
        return self.get_text(f"{job_path}/{int(number)}/consoleText", timeout=120)

    def build_artifacts(self, job_path: str, number: int) -> List[Dict[str, Any]]:
        """Archived artifacts of a build: [{fileName, relativePath, size?}] as Jenkins lists them."""
        tree = urllib.parse.quote("artifacts[fileName,relativePath,size]", safe="")
        data = self.get_json(f"{job_path}/{int(number)}/api/json?tree={tree}")
        out: List[Dict[str, Any]] = []
        for item in data.get("artifacts") or []:
            if isinstance(item, dict) and str(item.get("relativePath") or "").strip():
                out.append(item)
        return out

    def download_artifact(self, job_path: str, number: int, relative_path: str,
                          dest, max_bytes: int = 0) -> int:
        """Stream one archived artifact to `dest`; returns the byte count written.

        Written atomically through a temp file in the same directory, like the console copy:
        a crash or a capped download must not leave a truncated file under the real name.
        """
        quoted = urllib.parse.quote(str(relative_path), safe="/")
        path = f"{job_path}/{int(number)}/artifact/{quoted}"
        tmp_name = ""
        fd = None
        total = 0
        try:
            with self._open("GET", path, timeout=120) as resp:
                fd, tmp_name = tempfile.mkstemp(prefix=".artifact-", dir=str(dest.parent))
                with os.fdopen(fd, "wb") as fh:
                    fd = None
                    while True:
                        chunk = resp.read(64 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if max_bytes and total > max_bytes:
                            raise JenkinsError(
                                f"artifact {relative_path!r} is larger than "
                                f"artifact_max_bytes ({max_bytes})")
                        fh.write(chunk)
                os.chmod(tmp_name, 0o644)
                os.replace(tmp_name, str(dest))
                tmp_name = ""
                return total
        except urllib.error.HTTPError as exc:
            raise JenkinsError(explain_http(exc, job_path)) from None
        except urllib.error.URLError as exc:
            raise JenkinsError(
                f"Cannot reach Jenkins at {self.base}: {exc.reason}") from None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def stop(self, job_path: str, number: int) -> None:
        headers = self.crumb_headers()
        with self._open("POST", f"{job_path}/{int(number)}/stop", data=b"",
                        headers=headers):
            pass

    def build_for_queue(self, job_path: str, queue_id: int, lookback: int = 25) -> int:
        """The build Jenkins created for this queue item, matched on the build's own C(queueId).

        Needed when a *later* step picks the queue item up: by then Jenkins may have dropped the
        queue item (~5 minutes), and `lastBuild` could already belong to a newer trigger. Reporting
        that build's result as this queue id's would be wrong, so only an exact queueId match counts.
        """
        tree = urllib.parse.quote(f"builds[number,queueId]{{0,{max(1, int(lookback))}}}", safe="")
        try:
            data = self.get_json(f"{job_path}/api/json?tree={tree}")
        except Exception:  # noqa: BLE001 - an old Jenkins (no queueId in builds) must not break this
            return 0
        for build in data.get("builds") or []:
            if not isinstance(build, dict):
                continue
            if int(build.get("queueId") or 0) == int(queue_id):
                return int(build.get("number") or 0)
        return 0

    def recent_build(self, job_path: str, since_epoch: float, window: int = 5) -> int:
        """`lastBuild` that started at/after `since_epoch` (fallback when the queue item is gone).

        Jenkins drops the queue item once the build starts (and after ~5 minutes anyway), so a
        404 on the queue item is normal. The timestamp guard keeps us from attaching to an
        unrelated older build when the job never actually started.
        """
        try:
            info = self.get_json(f"{job_path}/lastBuild/api/json?tree=number,timestamp")
        except Exception:  # noqa: BLE001 - no lastBuild is a valid answer
            return 0
        number = int(info.get("number") or 0)
        stamp = float(info.get("timestamp") or 0) / 1000.0
        if number and stamp and stamp >= since_epoch - window:
            return number
        return 0


# ---------------------------------------------------------------------------
# Waiting: queue -> build, with distinct timeouts and messages
# ---------------------------------------------------------------------------


#: Consecutive request failures a poll loop tolerates before giving up. A Jenkins restart or a
#: load-balancer blip during a one-hour build must not lose the step's link to the build.
MAX_POLL_FAILURES = 5


def wait_for_executor(jk: Jenkins, job_path: str, queue_id: int, timeout_s: int,
                      interval: int, since_epoch: float) -> int:
    """Poll the queue item until a build number appears; returns that number."""
    deadline = time.time() + max(1, timeout_s)
    reason = ""
    failures = 0
    last_error = ""
    while True:
        try:
            item = jk.queue_item(queue_id)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                # Jenkins drops the queue item once the build starts (and after ~5 minutes). Ask
                # which build carries this queueId; only for a trigger of our own is "the newest
                # build" a safe second guess, since nothing else bounds the time window.
                number = jk.build_for_queue(job_path, queue_id) if queue_id else 0
                if not number and since_epoch:
                    number = jk.recent_build(job_path, since_epoch)
                if number:
                    return number
                raise JenkinsError(
                    f"queue item {queue_id} is gone and no build in {job_path} records it; the "
                    "job may have been deleted or renamed, or the build was cancelled before it "
                    "started. Pass build_number to pin an existing build") from None
            if exc.code < 500:
                raise JenkinsError(explain_http(exc, job_path)) from None
            failures += 1
            last_error = explain_http(exc, job_path)
        except urllib.error.URLError as exc:
            failures += 1
            last_error = f"Cannot reach Jenkins at {jk.base}: {exc.reason}"
        else:
            failures = 0
            if item.get("cancelled"):
                raise JenkinsError(f"the build was cancelled while still in the queue "
                                   f"(queue_id={queue_id})")
            executable = item.get("executable") or {}
            if executable.get("number"):
                return int(executable["number"])
            reason = str(item.get("why") or "").strip() or reason
        if failures >= MAX_POLL_FAILURES:
            raise JenkinsError(f"{last_error} (after {failures} consecutive failures)")
        if time.time() >= deadline:
            detail = f"; Jenkins says: {reason}" if reason else ""
            if last_error:
                detail += f"; last error: {last_error}"
            raise JenkinsError(
                f"still queued after {timeout_s}s (queue_id={queue_id}){detail}. "
                "Raise queue_timeout, or free an executor on the Jenkins side")
        time.sleep(max(1, interval))


def wait_for_result(jk: Jenkins, job_path: str, number: int, timeout_s: int,
                    interval: int) -> Dict[str, Any]:
    """Poll the build until it finishes. Returns the last build info seen (result may be '')."""
    deadline = time.time() + max(1, timeout_s)
    info: Dict[str, Any] = {}
    failures = 0
    last_error = ""
    while True:
        try:
            info = jk.build_info(job_path, number)
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise JenkinsError(explain_http(exc, job_path)) from None
            failures += 1
            last_error = explain_http(exc, job_path)
        except urllib.error.URLError as exc:
            failures += 1
            last_error = f"Cannot reach Jenkins at {jk.base}: {exc.reason}"
        else:
            failures = 0
            if not info.get("building") and info.get("result"):
                return info
        if failures >= MAX_POLL_FAILURES:
            raise JenkinsError(f"{last_error} (after {failures} consecutive failures)")
        if time.time() >= deadline:
            if last_error and not info:
                raise JenkinsError(f"{last_error} (while waiting for build #{number})")
            return info
        time.sleep(max(1, interval))


# ---------------------------------------------------------------------------
# Output files
# ---------------------------------------------------------------------------


def _target_dir(workspace: Path, rel_dir: str) -> Path:
    target = (workspace / str(rel_dir or "")).resolve()
    if target != workspace and workspace not in target.parents:
        raise JenkinsError(f"log_dir must stay inside the workspace: {rel_dir!r}")
    target.mkdir(parents=True, exist_ok=True)
    return target


def _write_text_atomic(path: Path, text: str) -> None:
    """Write via a temp file in the same directory, then replace.

    A rerun overwrites `<stem>.log` / `<stem>.json` from the previous attempt. After a partial
    run (or a deployment that once executed a step as root) that file can belong to another
    user and be read-only for us, even though the directory itself is writable: opening the
    existing path for writing fails with EACCES, while creating a fresh entry and renaming it
    over the old one only needs write permission on the directory. The rename also makes a
    crash mid-write leave the previous report intact instead of a half-written JSON file.
    """
    tmp_name = ""
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".write-", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, str(path))
        tmp_name = ""
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def artifact_include_patterns(raw: Any) -> List[str]:
    """Normalise `artifact_include` (list, comma/newline string, or empty) into globs."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,\n]", raw)
    elif isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        parts = [str(raw)]
    return [p.strip() for p in parts if p.strip()]


def artifact_selected(rel_path: str, patterns: List[str]) -> bool:
    """True when Jenkins' relativePath matches one of the include globs (empty = all)."""
    if not patterns:
        return True
    base = rel_path.rsplit("/", 1)[-1]
    for pattern in patterns:
        if fnmatch.fnmatchcase(rel_path, pattern):
            return True
        if "/" not in pattern and fnmatch.fnmatchcase(base, pattern):
            return True
    return False


def artifact_rel_path(value: str) -> str:
    """Validate a Jenkins artifact relativePath before using it as a local path segment.

    Jenkins normally returns clean paths, but this value decides where files are written in
    the workspace: reject absolute paths, `.`/`..`, NUL and backslash separators instead of
    trusting the remote.
    """
    raw = str(value or "")
    if "\x00" in raw or raw.startswith(("/", "\\")):
        raise JenkinsError(f"unsafe artifact path from Jenkins: {value!r}")
    parts = [p for p in raw.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise JenkinsError(f"unsafe artifact path from Jenkins: {value!r}")
    return "/".join(parts)


def collect_job_artifacts(jk: Jenkins, job_path: str, number: int, workspace: Path,
                          rel_dir: str, patterns: List[str],
                          max_bytes: int) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Download the build's archived artifacts into `<workspace>/<rel_dir>/<number>/...`.

    Returns (collected, errors). A single failed download is recorded in errors and does not
    hide the rest: the build result and console are evidence too.
    """
    root = _target_dir(workspace, rel_dir)
    root_resolved = root.resolve()
    build_root = root / str(int(number))
    build_root.mkdir(parents=True, exist_ok=True)
    collected: List[Dict[str, Any]] = []
    errors: List[str] = []
    for item in jk.build_artifacts(job_path, number):
        rel = str(item.get("relativePath") or "")
        if not artifact_selected(rel, patterns):
            continue
        try:
            safe = artifact_rel_path(rel)
            dest = build_root / safe
            resolved = dest.resolve()
            if resolved != root_resolved and root_resolved not in resolved.parents:
                raise JenkinsError(f"artifact path escapes {rel_dir!r}: {rel!r}")
            declared = item.get("size")
            if max_bytes and declared:
                try:
                    if int(declared) > max_bytes:
                        raise JenkinsError(
                            f"artifact {rel!r} is larger than artifact_max_bytes ({max_bytes})")
                except (TypeError, ValueError):
                    pass
            dest.parent.mkdir(parents=True, exist_ok=True)
            size = jk.download_artifact(job_path, number, rel, dest, max_bytes=max_bytes)
            collected.append({
                "relative_path": rel,
                "path": resolved.relative_to(workspace).as_posix(),
                "size": size,
            })
        except Exception as exc:  # noqa: BLE001 - one bad artifact must not drop the evidence
            errors.append(f"{rel}: {exc}")
    return collected, errors


def write_outputs(workspace: Path, rel_dir: str, stem: str, console: str,
                  report: Dict[str, Any]) -> Tuple[str, str]:
    """Write `<stem>.log` (when there is a console) and `<stem>.json`; return relative paths."""
    root = _target_dir(workspace, rel_dir)
    log_rel = ""
    if console:
        path = root / f"{stem}.log"
        _write_text_atomic(path, console)
        log_rel = path.relative_to(workspace).as_posix()
    report = dict(report)
    report["console_log"] = log_rel
    path = root / f"{stem}.json"
    _write_text_atomic(path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return log_rel, path.relative_to(workspace).as_posix()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _workspace() -> Path:
    return Path(os.environ.get("CLEARFLIGHT_WORKSPACE") or os.getcwd()).resolve()


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "url": {"type": "str", "required": True},
            "job": {"type": "str", "required": True},
            "user": {"type": "str", "default": ""},
            "api_token": {"type": "str", "default": "", "no_log": True},
            "parameters": {"type": "raw", "default": {}},
            "queue_id": {"type": "int", "default": 0},
            "build_number": {"type": "int", "default": 0},
            "wait": {"type": "bool", "default": True},
            "queue_timeout": {"type": "int", "default": 300},
            "build_timeout": {"type": "int", "default": 3600},
            "poll_interval": {"type": "int", "default": 5},
            "fail_on": {"type": "raw", "default": list(DEFAULT_FAIL_ON)},
            "stop_on_timeout": {"type": "bool", "default": True},
            "log_dir": {"type": "str", "default": "jenkins"},
            "tail_lines": {"type": "int", "default": 40},
            "log_max_bytes": {"type": "int", "default": 10000000},
            "collect_artifacts": {"type": "bool", "default": False},
            "artifact_dir": {"type": "str", "default": "jenkins/artifacts"},
            "artifact_include": {"type": "raw", "default": ""},
            "artifact_max_bytes": {"type": "int", "default": 100000000},
            "verify_ssl": {"type": "bool", "default": True},
        },
        supports_check_mode=True,
    )
    p = module.params
    url = str(p.get("url") or "").strip()
    job = str(p.get("job") or "").strip()
    user = str(p.get("user") or "")
    # no_log keeps the token out of ansible's failure output; the module keeps it only to
    # authenticate and to scrub it from the console copy.
    api_token = str(p.get("api_token") or "")
    wait = bool(p.get("wait", True))
    queue_timeout = int(p.get("queue_timeout") or 300)
    build_timeout = int(p.get("build_timeout") or 3600)
    interval = max(1, int(p.get("poll_interval") or 5))
    fail_on = normalize_fail_on(p.get("fail_on"))
    log_dir = str(p.get("log_dir") or "jenkins")
    tail = int(p.get("tail_lines") if p.get("tail_lines") is not None else 40)
    log_max_bytes = int(p.get("log_max_bytes") if p.get("log_max_bytes") is not None else 10000000)
    collect_artifacts = bool(p.get("collect_artifacts", False))
    artifact_dir = str(p.get("artifact_dir") or "jenkins/artifacts")
    artifact_patterns = artifact_include_patterns(p.get("artifact_include"))
    artifact_max_bytes = int(p.get("artifact_max_bytes")
                             if p.get("artifact_max_bytes") is not None else 100000000)

    state: Dict[str, Any] = {
        "queue_id": int(p.get("queue_id") or 0),
        "build_number": int(p.get("build_number") or 0),
        "phase": "queued",
        "info": {},
        "triggered": False,
        "parameters": {},
        "queue_url": "",
    }

    try:
        job_path = job_path_for(job)
        params = as_parameters(p.get("parameters"))
        jk = Jenkins(url, user=user, api_token=api_token,
                     verify_ssl=bool(p.get("verify_ssl", True)))
    except JenkinsError as exc:
        module.fail_json(msg=str(exc))
        return

    state["parameters"] = mask_parameters(params)
    if state["queue_id"]:
        state["queue_url"] = f"{jk.base}/queue/item/{state['queue_id']}/"

    if module.check_mode:
        module.exit_json(
            changed=False, msg=f"[check] would trigger {job} with {len(params)} parameter(s)",
            phase="planned", job=job, queue_id=0, build_number=0, result="", passed=False,
            duration_ms=0, build_url="", queue_url="", parameters=state["parameters"],
            console_log="", report="", log_tail="", artifacts=[], artifact_errors=[])
        return

    secrets = secret_values(params, api_token)
    workspace = _workspace()
    stem = file_slug(job)

    def finish(failed: bool, message: str, info: Optional[Dict[str, Any]] = None) -> None:
        """Write log + report (always), then exit with the same facts the report carries."""
        info = dict(info if info is not None else (state["info"] or {}))
        number = int(state["build_number"] or 0)
        queue_id = int(state["queue_id"] or 0)
        console = ""
        truncated = False
        if number:
            try:
                console = scrub(jk.console(job_path, number), secrets)
                console, truncated = truncate_log(console, log_max_bytes)
            except Exception as exc:  # noqa: BLE001 - a missing log must not hide the result
                message += f" (console log unavailable: {type(exc).__name__})"
        result = str(info.get("result") or "")
        # "passed" is the build's own verdict (SUCCESS or nothing); whether the *step* fails is
        # fail_on's decision, so `fail_on: []` can report a FAILURE without blocking the run.
        passed = result.upper() == "SUCCESS"
        if failed:
            line = last_meaningful_line(tail_lines(console, 40))
            if line and "last log line" not in message:
                message += f" — last log line: {line}"
        artifact_rows: List[Dict[str, Any]] = []
        artifact_errors: List[str] = []
        if collect_artifacts and number:
            try:
                artifact_rows, artifact_errors = collect_job_artifacts(
                    jk, job_path, number, workspace, artifact_dir,
                    artifact_patterns, artifact_max_bytes)
            except Exception as exc:  # noqa: BLE001 - the build result stands on its own
                artifact_errors = [f"{type(exc).__name__}: {exc}"]
            if artifact_errors:
                message += (f" ({len(artifact_errors)} Jenkins artifact(s) not collected: "
                            f"{artifact_errors[0]})")
        state["info"] = info
        report = {
            "jenkins_url": jk.base,
            "job": job,
            "job_path": job_path,
            "queue_id": queue_id,
            "queue_url": state["queue_url"],
            "build_number": number,
            "phase": state["phase"],
            "result": result,
            "passed": passed,
            "building": bool(info.get("building")),
            "waited": wait,
            "duration_ms": int(info.get("duration") or 0),
            "started_at": iso_time(info.get("timestamp")),
            "build_url": str(info.get("url") or ""),
            "parameters": state["parameters"],
            "log_tail": tail_lines(console, tail),
            "log_bytes": len(console.encode("utf-8")),
            "log_truncated": truncated,
            "artifacts": artifact_rows,
            "artifact_errors": artifact_errors,
            "message": message,
            "collected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        name = f"{stem}-{number}" if number else f"{stem}-queue-{queue_id or 'unknown'}"
        try:
            log_rel, report_rel = write_outputs(workspace, log_dir, name, console, report)
        except (OSError, JenkinsError) as exc:
            log_rel, report_rel = "", ""
            message += f" (could not write artifacts: {exc})"
        payload = dict(
            job=job, queue_id=queue_id, build_number=number, phase=state["phase"],
            result=result, passed=passed, duration_ms=report["duration_ms"],
            build_url=report["build_url"], queue_url=state["queue_url"],
            parameters=state["parameters"], console_log=log_rel, report=report_rel,
            log_tail=report["log_tail"],
            artifacts=[row["path"] for row in artifact_rows],
            artifact_errors=artifact_errors,
        )
        if failed:
            module.fail_json(msg=message, changed=state["triggered"], **payload)
        else:
            module.exit_json(msg=message, changed=state["triggered"], **payload)

    started = time.time()
    if not state["queue_id"] and not state["build_number"]:
        try:
            queue_id = jk.trigger(job_path, params)
        except JenkinsError as exc:
            module.fail_json(msg=str(exc))
            return
        state.update(triggered=True, queue_id=queue_id)
        if queue_id:
            state["queue_url"] = f"{jk.base}/queue/item/{queue_id}/"
        elif wait:
            # A proxy may strip Location; fall back to "the build this trigger created".
            number = jk.recent_build(job_path, started)
            if number:
                state["build_number"] = number

    # -- trigger only -------------------------------------------------------
    if not wait:
        if state["build_number"]:
            # Attach to an existing build: read it once, do not poll.
            try:
                state["info"] = jk.build_info(job_path, state["build_number"])
            except JenkinsError as exc:
                finish(True, str(exc))
                return
            result = str(state["info"].get("result") or "")
            state["phase"] = "finished" if result else "running"
            finish(decide_failure(result, fail_on),
                   f"jenkins {job} #{state['build_number']} {result or 'running'} "
                   f"(attached, not waited)")
            return
        state["phase"] = "queued"
        if state["triggered"]:
            message = (f"jenkins {job} triggered, queue_id={state['queue_id']} "
                       "(not waited; attach later with queue_id)")
        else:
            message = f"jenkins {job} queue_id={state['queue_id']} (not waited)"
        finish(False, message, {})
        return

    # -- wait for an executor, then for the build ---------------------------
    try:
        if not state["build_number"]:
            state["phase"] = "queued"
            state["build_number"] = wait_for_executor(
                jk, job_path, state["queue_id"], queue_timeout, interval,
                started if state["triggered"] else 0)
        state["phase"] = "running"
        info = wait_for_result(jk, job_path, state["build_number"], build_timeout, interval)
    except JenkinsError as exc:
        finish(True, str(exc))
        return

    state["info"] = info
    result = str(info.get("result") or "")

    if not result:
        # Still building at the deadline: stop it (optional), give Jenkins a moment to record
        # ABORTED, and keep whatever console exists — that is why the build was stopped.
        stopped = False
        if p.get("stop_on_timeout", True):
            try:
                jk.stop(job_path, state["build_number"])
                stopped = True
            except Exception as exc:  # noqa: BLE001 - stopping is best effort
                info["stop_error"] = f"{type(exc).__name__}: {exc}"
        if stopped:
            deadline = time.time() + 20
            while time.time() < deadline and not result:
                time.sleep(2)
                try:
                    info = jk.build_info(job_path, state["build_number"])
                except Exception:  # noqa: BLE001 - keep the last known state
                    break
                result = str(info.get("result") or "")
        state["phase"] = "timed_out"
        message = (f"jenkins {job} #{state['build_number']} did not finish within "
                   f"{build_timeout}s (queue_id={state['queue_id']})")
        if stopped:
            message += "; stop requested"
        finish(True, message, info)
        return

    state["phase"] = "finished"
    seconds = round(int(info.get("duration") or 0) / 1000)
    blocked = decide_failure(result, fail_on)
    finish(blocked,
           f"jenkins {job} #{state['build_number']} {result} in {seconds}s "
           f"(queue_id={state['queue_id']})")


if __name__ == "__main__":
    main()

#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight custom module: clearflight_sonar_gate

**Only reads the quality gate, never runs a scan.** Division of labour with `clearflight_sonar_scan`:

    clearflight_sonar_scan   scan + wait for the CE task + read the quality gate (all in one)
    clearflight_sonar_gate   only read the quality gate (the scan was done by another step / external CI)

Typical scenarios:

    build --> sonar_scan (dedicated scanner host) --> package --> [gate] --> deploy

    # or the scan already ran in Jenkins and this is the last gate before deploy
    - name: gate
      module: clearflight_sonar_gate
      args:
        host_url: "{{ sonar_host }}"
        token: "{{ sonar_token }}"
        project_key: my-service
        branch: "{{ git_branch }}"
        fail_on: ERROR

**Why it deserves its own module**:

- Deploy nodes usually have no sonar-scanner, and should not install one just to read a result
- Reading the gate is pure HTTP and read-only, so it fits in any lightweight step
- It returns **per-condition details** (metric / actual / threshold / status), so on failure it can
  say "coverage 72.5% < 80%" instead of just "quality gate failed"

Wait semantics: the quality gate can lag (the CE task is still computing). With `wait=true`
(default), status `NONE` (no analysis yet) keeps polling until timeout; an existing
`OK/WARN/ERROR` returns immediately.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DOCUMENTATION = """
module: clearflight_sonar_gate
short_description: Query the SonarQube / SonarCloud quality gate (no scan)
description:
  - Reads the quality gate status by projectKey (or analysisId) and returns the
      actual value/threshold of every condition.
  - With wait=true, if there is no analysis result yet (NONE) it keeps polling until the
    result appears -- good for "scan just submitted, result not computed yet".
  - When fail_on is hit the step fails, acting as a gate before deploy.
  - Pure read-only operation, always changed=false.
options:
  host_url:
    description: SonarQube / SonarCloud base URL
    type: str
    required: true
  token:
    description: Auth token (passed as the Basic user name). Used for requests only, never in the return value
    type: str
    default: ""
  project_key:
    description: Project key; can be omitted when analysis_id is given
    type: str
    default: ""
  branch:
    description: Branch name. Used to locate the gate of a specific branch in multi-branch analysis
    type: str
    default: ""
  pull_request:
    description: PR number (Sonar pullRequest parameter), alternative to branch
    type: str
    default: ""
  analysis_id:
    description: Query directly by analysis id (most precise, takes precedence over project_key)
    type: str
    default: ""
  ce_task_id:
    description: Optional. Wait for this CE task to finish before reading the gate
    type: str
    default: ""
  wait:
    description: Whether to keep polling while the status is NONE (waiting for
          the latest analysis to take effect)
    type: bool
    default: true
  poll_timeout:
    description: Max seconds to wait
    type: int
    default: 300
  poll_interval:
    description: Polling interval in seconds
    type: int
    default: 5
  fail_on:
    description: Quality gate level at which the step fails (NEVER only reports, never blocks)
    type: str
    default: ERROR
    choices: [ERROR, WARN, NEVER]
author: clearflight
"""

EXAMPLES = """
# gate before deploy: read the result only, no scan
- name: quality-gate
  module: clearflight_sonar_gate
  args:
    host_url: "{{ sonar_host }}"
    token: "{{ sonar_token }}"
    project_key: "{{ app_name }}"
    branch: "{{ git_branch }}"
    fail_on: ERROR

# scan just submitted, wait for the result before deciding
- name: gate-after-scan
  module: clearflight_sonar_gate
  args:
    host_url: "{{ sonar_host }}"
    token: "{{ sonar_token }}"
    project_key: "{{ app_name }}"
    ce_task_id: "{{ sonar.task_id }}"
    poll_timeout: 600

# downstream uses the failure reason directly in a notification
- name: notify
  module: debug
  needs: [quality-gate]
  args:
    msg: "Gate {{ quality-gate.quality_gate_status }}: {{ quality-gate.summary }}"
"""

RETURN = """
quality_gate_status:
  description: Quality gate status OK / WARN / ERROR / NONE
  type: str
  returned: always
passed:
  description: Whether the quality gate itself passed (status OK / NONE); unrelated to fail_on
  type: bool
  returned: always
blocked:
  description: Whether the current fail_on threshold blocks it (this is what decides the step outcome)
  type: bool
  returned: always
conditions:
  description: Per-condition details of the gate (metric / status / actual / threshold / comparator)
  type: list
  returned: always
failed_conditions:
  description: Only the failed conditions, ready to be used in notifications
  type: list
  returned: always
summary:
  description: One-line summary, e.g. "2 failed -- new_coverage 72.5% (requires >=80)"
  type: str
  returned: always
report_url:
  description: Project dashboard URL (with branch / PR parameters)
  type: str
  returned: always
project_key:
  description: The project key actually used
  type: str
  returned: always
analysis_id:
  description: Analysis id used for the query (when available)
  type: str
  returned: always
ce_status:
  description: Status of the CE task, when ce_task_id was given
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
# Pure functions: URL building / condition normalization / decision (no network, easy to unit test)
# ---------------------------------------------------------------------------

_LEVEL = {"NONE": 0, "OK": 0, "WARN": 1, "ERROR": 2}


def decide_failure(status: str, fail_on: str) -> bool:
    """Decide by the fail_on threshold whether it should fail. NEVER never fails."""
    threshold = {"NEVER": 99, "WARN": 1, "ERROR": 2}.get(str(fail_on).upper(), 2)
    return _LEVEL.get(str(status).upper(), 0) >= threshold


def build_report_url(host_url: str, project_key: str, branch: str = "",
                     pull_request: str = "") -> str:
    host = str(host_url).rstrip("/")
    url = f"{host}/dashboard?id={urllib.parse.quote(str(project_key or ''), safe='')}"
    if branch:
        url += f"&branch={urllib.parse.quote(str(branch), safe='')}"
    if pull_request:
        url += f"&pullRequest={urllib.parse.quote(str(pull_request), safe='')}"
    return url


def build_gate_path(project_key: str, branch: str = "", pull_request: str = "",
                    analysis_id: str = "") -> str:
    """Build the project_status query path. analysisId is the most precise, so prefer it."""
    if analysis_id:
        return f"/api/qualitygates/project_status?analysisId={urllib.parse.quote(str(analysis_id), safe='')}"
    parts = [f"projectKey={urllib.parse.quote(str(project_key), safe='')}"]
    if branch:
        parts.append(f"branch={urllib.parse.quote(str(branch), safe='')}")
    if pull_request:
        parts.append(f"pullRequest={urllib.parse.quote(str(pull_request), safe='')}")
    return "/api/qualitygates/project_status?" + "&".join(parts)


def normalize_condition(raw: dict) -> dict:
    """Map a Sonar condition to a readable structure (original field names + two aliases)."""
    def num(v):
        # Sonar's actualValue is a string ("72.5"); convert to a number when possible
        # so downstream comparisons compare numbers, not text
        try:
            f = float(v)
            return int(f) if f.is_integer() else f
        except (TypeError, ValueError):
            return v

    return {
        "metric": raw.get("metricKey") or "",
        "status": str(raw.get("status") or "").upper(),
        "comparator": raw.get("comparator") or "",
        "actual": num(raw.get("actualValue")),
        "threshold": num(raw.get("errorThreshold")),
        "period": raw.get("periodIndex"),
    }


def collect_conditions(project_status: dict) -> list:
    conds = (project_status or {}).get("conditions") or []
    return [normalize_condition(c) for c in conds if isinstance(c, dict)]


def summarize(conditions: list) -> str:
    """One-line summary: list only the failed conditions."""
    bad = [c for c in conditions if c.get("status") not in ("OK",)]
    if not bad:
        return "All gate conditions passed"
    bits = []
    for c in bad[:3]:
        cmp_ = ">=" if c.get("comparator") == "LT" else (
            "<=" if c.get("comparator") == "GT" else "vs")
        bits.append(f"{c['metric']} {c['actual']}% (requires {cmp_}{c['threshold']})"
                    if c.get("threshold") not in (None, "") else
                    f"{c['metric']}={c['actual']}")
    more = f" and {len(bad)} more" if len(bad) > 3 else ""
    return "Failed: " + "; ".join(bits) + more


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _api_get(host_url: str, token: str, path: str, timeout: int = 30) -> dict:
    url = f"{str(host_url).rstrip('/')}{path}"
    req = urllib.request.Request(url)
    if token:
        basic = base64.b64encode(f"{token}:".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {basic}")
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _wait_ce(host_url: str, token: str, task_id: str,
             poll_timeout: int, poll_interval: int) -> str:
    """Wait for the CE task to finish and return its final state (SUCCESS / FAILED / CANCELED / TIMEOUT)."""
    deadline = time.time() + max(1, poll_timeout)
    status = "PENDING"
    while time.time() < deadline:
        try:
            body = _api_get(host_url, token, f"/api/ce/task?id={urllib.parse.quote(task_id, safe='')}")
            status = str((body.get("task") or {}).get("status") or "PENDING")
        except Exception:
            time.sleep(poll_interval)
            continue
        if status in ("SUCCESS", "FAILED", "CANCELED"):
            return status
        time.sleep(poll_interval)
    return "TIMEOUT"


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "host_url": {"type": "str", "required": True},
            "token": {"type": "str", "default": ""},
            "project_key": {"type": "str", "default": ""},
            "branch": {"type": "str", "default": ""},
            "pull_request": {"type": "str", "default": ""},
            "analysis_id": {"type": "str", "default": ""},
            "ce_task_id": {"type": "str", "default": ""},
            "wait": {"type": "bool", "default": True},
            "poll_timeout": {"type": "int", "default": 300},
            "poll_interval": {"type": "int", "default": 5},
            "fail_on": {"type": "str", "default": "ERROR",
                        "choices": ["ERROR", "WARN", "NEVER"]},
        },
        supports_check_mode=True,
    )
    p = module.params
    if not p.get("project_key") and not p.get("analysis_id"):
        module.fail_json(msg="At least one of project_key and analysis_id is required")

    report_url = build_report_url(p["host_url"], p.get("project_key") or "",
                                  p.get("branch") or "", p.get("pull_request") or "")
    base = dict(changed=False, report_url=report_url,
                project_key=p.get("project_key") or "", analysis_id="",
                ce_status="", conditions=[], failed_conditions=[],
                quality_gate_status="NONE", passed=False, blocked=False,
                summary="Not queried")

    if module.check_mode:
        base.update(
                    msg=f"[check] would query quality gate "
                        f"{p.get('project_key') or p.get('analysis_id')} -> {report_url}",
                    summary="check-mode, not queried")
        module.exit_json(**base)

    # Optional: wait for the CE task first
    if p.get("ce_task_id"):
        ce = _wait_ce(p["host_url"], p.get("token") or "", p["ce_task_id"],
                      int(p.get("poll_timeout") or 300), int(p.get("poll_interval") or 5))
        base["ce_status"] = ce
        if ce != "SUCCESS":
            module.fail_json(msg=f"CE task did not succeed: {ce}", **base)

    path = build_gate_path(p.get("project_key") or "", p.get("branch") or "",
                           p.get("pull_request") or "", p.get("analysis_id") or "")
    deadline = time.time() + max(1, int(p.get("poll_timeout") or 300))
    interval = max(1, int(p.get("poll_interval") or 5))
    last_err = ""
    status = "NONE"
    conditions: list = []
    analysis_id = p.get("analysis_id") or ""

    while True:
        try:
            body = _api_get(p["host_url"], p.get("token") or "", path)
            ps = body.get("projectStatus") or {}
            status = str(ps.get("status") or "NONE").upper()
            conditions = collect_conditions(ps)
            analysis_id = analysis_id or str(ps.get("analysisId") or "")
            last_err = ""
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}: {exc.reason}"
        except Exception as exc:  # network problem: do not fail immediately, wait until timeout
            last_err = f"{type(exc).__name__}: {exc}"

        if status != "NONE":
            break
        if not p.get("wait") or time.time() >= deadline:
            break
        time.sleep(interval)

    base.update(quality_gate_status=status, conditions=conditions,
                analysis_id=analysis_id,
                failed_conditions=[c for c in conditions if c.get("status") != "OK"])

    if not last_err and status == "NONE":
        base["summary"] = ("No analysis result yet (wait=false or timed out)"
                           if p.get("wait") else "No analysis result yet (not waited)")
        # NONE means "no result yet", not "failed": neither blocked nor claimed as passed
        base["passed"] = False
        base["blocked"] = decide_failure("NONE", p.get("fail_on") or "ERROR")
        module.exit_json(msg=f"Quality gate not ready: {base['summary']} -> {report_url}", **base)

    if last_err and not conditions:
        base["summary"] = f"Query failed: {last_err}"
        base["passed"] = False
        base["blocked"] = bool(p.get("wait"))
        if p.get("wait"):
            module.fail_json(msg=f"Failed to query quality gate: {last_err}", **base)
        module.exit_json(msg=f"Quality gate query failed but not waited: {last_err}", **base)

    blocked = decide_failure(status, p.get("fail_on") or "ERROR")
    # passed describes the gate itself, blocked describes "would it be blocked under this fail_on" --
    # keeping them separate lets the NEVER level report ERROR truthfully without blocking releases
    base["passed"] = status in ("OK", "NONE")
    base["blocked"] = blocked
    base["summary"] = summarize(conditions) if conditions else f"Quality gate {status}"

    if blocked:
        module.fail_json(
            msg=f"Quality gate failed ({status}, fail_on={p.get('fail_on')}): "
                f"{base['summary']} -> {report_url}",
            **base,
        )
        return
    module.exit_json(
        msg=f"Quality gate passed ({status}): {base['summary']} -> {report_url}", **base)


if __name__ == "__main__":
    main()

#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight custom module: clearflight_sonar_scan

One of the generic CI/CD building blocks: invokes ``sonar-scanner`` to upload the
code analysis to SonarQube / SonarCloud and **polls the Quality Gate result**,
exposing the report URL as a **value artifact** via register for downstream steps:

    - name: sonar
      module: clearflight_sonar_scan
      args:
        host_url: "{{ sonar_host }}"
        token: "{{ sonar_token }}"
        project_key: "{{ product }}"
      register: sonar
    - name: notify
      module: debug
      needs: [sonar]
      args: { msg: "Report: {{ sonar.report_url }}, quality gate: {{ sonar.quality_gate_status }}" }

Design notes (runs on both backends, stdlib only, no third-party dependencies):

- Runs ``sonar-scanner`` as a subprocess and extracts the CE task id and dashboard URL from its output.
- With ``wait=true`` (default) it polls the SonarQube API for the quality gate status; a hit on
  ``fail_on`` fails the step and blocks the whole stage -- that is the quality gate.
- The token is never written into the return value (security: the token is stripped from the returned dict).
- check_mode only validates arguments and returns the expected report_url, without running the scan.

Security convention: the token is passed to the scanner via ``-Dsonar.login`` (the scanner requires it);
every log/message in this module masks the token as ``***``, and the return value never contains it.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DOCUMENTATION = """
module: clearflight_sonar_scan
short_description: Run sonar-scanner and wait for the quality gate result (CI quality gate)
description:
  - Invokes sonar-scanner to upload the code analysis to SonarQube / SonarCloud.
  - By default it polls the CE task and quality gate -- when the gate hits the fail_on
    threshold the step fails and can block the whole stage.
  - Returns report_url and quality_gate_status on success and on failure, for downstream steps to reference.
  - Read-only artifact operation, always returns changed=false; it never modifies any
    repository or server configuration.
options:
  host_url:
    description: SonarQube / SonarCloud base URL, e.g. https://sonarqube.example.com
    type: str
    required: true
  token:
    description: Auth token (sonar.login). Used for calls only, never included in the return value
    type: str
    required: true
  project_key:
    description: sonar.projectKey
    type: str
    required: true
  project_name:
    description: Optional. sonar.projectName (display name)
    type: str
    default: ""
  sources:
    description: Source root (sonar.sources)
    type: str
    default: "."
  organization:
    description: Optional. SonarCloud organization (sonar.organization)
    type: str
    default: ""
  branch:
    description: Optional. Branch name (sonar.branch.name); adds a branch parameter to report_url
    type: str
    default: ""
  scanner_path:
    description: Path or command of the sonar-scanner executable
    type: str
    default: sonar-scanner
  properties:
    description: Extra -D property key/value pairs, e.g. sonar.python.version, sonar.tests
    type: dict
    default: {}
  extra_args:
    description: Raw extra arguments appended directly to the scanner command
    type: list
    default: []
  wait:
    description: Whether to wait for the analysis and read the quality gate;
      false starts the scan and returns task_id immediately
    type: bool
    default: true
  fail_on:
    description: Quality gate level at which the step fails
    type: str
    default: ERROR
    choices: [ERROR, WARN, NEVER]
  poll_timeout:
    description: Max seconds to wait for the CE task plus quality gate
    type: int
    default: 300
  poll_interval:
    description: Polling interval in seconds
    type: int
    default: 5
  scanner_timeout:
    description: Hard timeout for a single sonar-scanner subprocess (seconds)
    type: int
    default: 600
author: clearflight
"""

EXAMPLES = """
# minimal usage: scan and hand the report URL to downstream steps
- name: sonar
  module: clearflight_sonar_scan
  args:
    host_url: "{{ sonar_host }}"
    token: "{{ sonar_token }}"
    project_key: my-service
  register: sonar

# full usage: pick a branch, add extra properties, and let WARN fail too
- name: sonar
  module: clearflight_sonar_scan
  args:
    host_url: "https://sonarqube.example.com"
    token: "{{ sonar_token }}"
    project_key: my-service
    branch: "{{ git_branch }}"
    properties:
      sonar.python.version: "3.11"
      sonar.tests: tests
    fail_on: WARN
    poll_timeout: 600
  register: sonar

# downstream use of the value artifact (report URL + quality gate status)
- name: report
  module: debug
  needs: [sonar]
  args:
    msg: "Quality gate {{ sonar.quality_gate_status }} -> {{ sonar.report_url }}"
"""

RETURN = """
report_url:
  description: Dashboard URL of the report (with project_key / branch), can be opened
    in a browser or sent in notifications
  type: str
  returned: always
dashboard_url:
  description: Alias of report_url
  type: str
  returned: always
project_key:
  description: The project_key actually used
  type: str
  returned: always
quality_gate_status:
  description: Quality gate status OK / WARN / ERROR / NONE (NONE when wait=false)
  type: str
  returned: always
ce_status:
  description: CE compute task status SUCCESS / FAILED / CANCELED / PENDING / IN_PROGRESS
  type: str
  returned: always
task_id:
  description: CE task id (for later queries or troubleshooting)
  type: str
  returned: always
analysis_id:
  description: Analysis id of this run (only with wait=true and after success)
  type: str
  returned: always
scanner_rc:
  description: Exit code of the sonar-scanner subprocess
  type: int
  returned: always
conditions:
  description: Per-condition details of the quality gate (metric / status / actual / threshold / comparator)
  type: list
  returned: always
failed_conditions:
  description: Only the failed conditions, ready to be used in notifications
  type: list
  returned: always
summary:
  description: One-line summary, e.g. "Failed -- new_coverage 72.5 (requires >=80)"
  type: str
  returned: always
"""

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
# Pure functions: command building / output parsing / gate decision (no network, easy to unit test)
# ---------------------------------------------------------------------------

_CE_TASK_RE = re.compile(r"/api/ce/task\?id=([A-Za-z0-9_-]+)")
_DASHBOARD_RE = re.compile(r"browse\s+(https?://\S+/dashboard\?id=\S+)")
_ERR_RE = re.compile(r"ERROR", re.IGNORECASE)


def _mask(token: str) -> str:
    return "***" if token else token


def _build_scanner_args(p: dict) -> list:
    """Build the full sonar-scanner command line (see _log_args for the token-masked copy used in logs)."""
    cmd = [str(p["scanner_path"])]
    cmd.append(f"-Dsonar.host.url={p['host_url']}")
    cmd.append(f"-Dsonar.login={p['token']}")
    cmd.append(f"-Dsonar.projectKey={p['project_key']}")
    if p.get("project_name"):
        cmd.append(f"-Dsonar.projectName={p['project_name']}")
    cmd.append(f"-Dsonar.sources={p.get('sources') or '.'}")
    if p.get("organization"):
        cmd.append(f"-Dsonar.organization={p['organization']}")
    if p.get("branch"):
        cmd.append(f"-Dsonar.branch.name={p['branch']}")
    for key, val in (p.get("properties") or {}).items():
        cmd.append(f"-D{key}={val}")
    for extra in (p.get("extra_args") or []):
        cmd.append(str(extra))
    return cmd


def _log_args(p: dict) -> list:
    """Command line for logs, with the token masked."""
    return [c if "sonar.login=" not in c else "sonar.login=***" for c in _build_scanner_args(p)]


def parse_ce_task_id(text: str) -> str:
    """Extract the CE task id (ce/task?id=...) from the scanner output."""
    if not text:
        return ""
    m = _CE_TASK_RE.search(text)
    return m.group(1) if m else ""


def parse_dashboard_url(text: str) -> str:
    """Extract the dashboard URL from the scanner output (fallback; normally built locally)."""
    if not text:
        return ""
    m = _DASHBOARD_RE.search(text)
    return m.group(1).rstrip("'\"") if m else ""


def build_report_url(host_url: str, project_key: str, branch: str = "") -> str:
    """Build the report dashboard URL."""
    host = str(host_url).rstrip("/")
    url = f"{host}/dashboard?id={urllib.parse.quote(str(project_key), safe='')}"
    if branch:
        url += f"&branch={urllib.parse.quote(str(branch), safe='')}"
    return url


def decide_failure(quality_gate_status: str, fail_on: str) -> bool:
    """Decide from fail_on whether the quality gate should fail the step.

    NEVER is treated as threshold 99 (never fails); WARN=1 / ERROR=2 are severity thresholds.
    """
    status = str(quality_gate_status).upper()
    level = {"NONE": 0, "OK": 0, "WARN": 1, "ERROR": 2}
    threshold = {"NEVER": 99, "WARN": 1, "ERROR": 2}.get(str(fail_on).upper(), 2)
    return level.get(status, 0) >= threshold


def normalize_conditions(project_status: dict) -> list:
    """Map gate conditions to a readable structure: metric / actual / threshold / status.

    Without it, a failure can only say "quality gate ERROR" and cannot tell which metric blocked it.
    """
    def num(v):
        try:
            f = float(v)
            return int(f) if f.is_integer() else f
        except (TypeError, ValueError):
            return v

    out = []
    for c in (project_status or {}).get("conditions") or []:
        if not isinstance(c, dict):
            continue
        out.append({
            "metric": c.get("metricKey") or "",
            "status": str(c.get("status") or "").upper(),
            "comparator": c.get("comparator") or "",
            "actual": num(c.get("actualValue")),
            "threshold": num(c.get("errorThreshold")),
        })
    return out


def summarize_conditions(conditions: list) -> str:
    bad = [c for c in conditions if c.get("status") not in ("OK",)]
    if not bad:
        return "All gate conditions passed"
    bits = []
    for c in bad[:3]:
        cmp_ = ">=" if c.get("comparator") == "LT" else (
            "<=" if c.get("comparator") == "GT" else "vs")
        if c.get("threshold") not in (None, ""):
            bits.append(f"{c['metric']} {c['actual']} (requires {cmp_}{c['threshold']})")
        else:
            bits.append(f"{c['metric']}={c['actual']}")
    more = f" and {len(bad)} more" if len(bad) > 3 else ""
    return "Failed: " + "; ".join(bits) + more


# ---------------------------------------------------------------------------
# HTTP: poll the SonarQube API (pure urllib, runs on both backends)
# ---------------------------------------------------------------------------


def _api_get(host_url: str, token: str, path: str, timeout: int = 30) -> dict:
    """GET a SonarQube API endpoint and return the parsed JSON dict; exceptions are left to the caller."""
    url = f"{str(host_url).rstrip('/')}{path}"
    req = urllib.request.Request(url)
    if token:
        basic = base64.b64encode(f"{token}:".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {basic}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _wait_for_result(host_url: str, token: str, task_id: str,
                     project_key: str, branch: str,
                     poll_timeout: int, poll_interval: int) -> dict:
    """Poll the CE task until it finishes, then read the quality gate.

    Returns {ce_status, analysis_id, quality_gate_status}.
    """
    deadline = time.time() + max(1, poll_timeout)
    ce_status = "PENDING"
    analysis_id = ""
    while time.time() < deadline:
        try:
            ce = _api_get(host_url, token, f"/api/ce/task?id={task_id}", timeout=30)
            ce_status = str((ce.get("task") or {}).get("status") or "PENDING")
            analysis_id = str((ce.get("task") or {}).get("analysisId") or "")
        except Exception as exc:  # network blip: log it and keep polling
            time.sleep(poll_interval)
            if time.time() >= deadline:
                return {"ce_status": "ERROR", "analysis_id": "", "quality_gate_status": "NONE",
                        "error": f"Failed to query CE task: {type(exc).__name__}: {exc}"}
            continue

        if ce_status in ("SUCCESS", "FAILED", "CANCELED"):
            break
        time.sleep(poll_interval)

    if ce_status != "SUCCESS":
        return {"ce_status": ce_status, "analysis_id": analysis_id,
                "quality_gate_status": "NONE"}

    # Query the quality gate: prefer analysisId, otherwise projectKey (+branch)
    qg_path = (f"/api/qualitygates/project_status?analysisId={analysis_id}"
               if analysis_id else
               f"/api/qualitygates/project_status?projectKey={urllib.parse.quote(project_key, safe='')}"
               + (f"&branch={urllib.parse.quote(branch, safe='')}" if branch else ""))
    try:
        qg = _api_get(host_url, token, qg_path, timeout=30)
        ps = qg.get("projectStatus") or {}
        qg_status = str(ps.get("status") or "NONE")
    except Exception as exc:
        return {"ce_status": ce_status, "analysis_id": analysis_id,
                "quality_gate_status": "NONE", "conditions": [],
                "error": f"Failed to query quality gate: {type(exc).__name__}: {exc}"}
    return {"ce_status": ce_status, "analysis_id": analysis_id,
            "quality_gate_status": qg_status,
            "conditions": normalize_conditions(ps)}


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "host_url": {"type": "str", "required": True},
            "token": {"type": "str", "required": True},
            "project_key": {"type": "str", "required": True},
            "project_name": {"type": "str", "default": ""},
            "sources": {"type": "str", "default": "."},
            "organization": {"type": "str", "default": ""},
            "branch": {"type": "str", "default": ""},
            "scanner_path": {"type": "str", "default": "sonar-scanner"},
            "properties": {"type": "dict", "default": {}},
            "extra_args": {"type": "list", "default": []},
            "wait": {"type": "bool", "default": True},
            "fail_on": {"type": "str", "default": "ERROR",
                        "choices": ["ERROR", "WARN", "NEVER"]},
            "poll_timeout": {"type": "int", "default": 300},
            "poll_interval": {"type": "int", "default": 5},
            "scanner_timeout": {"type": "int", "default": 600},
        },
        supports_check_mode=True,
    )
    p = module.params
    report_url = build_report_url(p["host_url"], p["project_key"], p.get("branch") or "")

    # check_mode: only report "what would be scanned", never actually run the scanner
    if module.check_mode:
        module.exit_json(
            changed=False,
            msg=f"[check] would scan {_mask(p['token'])} @ {p['project_key']} -> {report_url}",
            report_url=report_url, dashboard_url=report_url,
            project_key=p["project_key"], quality_gate_status="NONE",
            ce_status="NONE", task_id="", analysis_id="", scanner_rc=0,
            conditions=[], failed_conditions=[], summary="check-mode, not scanned",
        )
        return

    # 1) run sonar-scanner
    cmd = _build_scanner_args(p)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=int(p.get("scanner_timeout") or 600))
    except FileNotFoundError:
        module.fail_json(
            msg=f"sonar-scanner not found: {p['scanner_path']} (make sure it is installed and on PATH)",
            report_url=report_url, dashboard_url=report_url,
            project_key=p["project_key"], quality_gate_status="NONE",
            ce_status="NONE", task_id="", analysis_id="", scanner_rc=127,
        )
        return
    except subprocess.TimeoutExpired:
        module.fail_json(
            msg=f"sonar-scanner timed out (>{p.get('scanner_timeout')}s)",
            report_url=report_url, dashboard_url=report_url,
            project_key=p["project_key"], quality_gate_status="NONE",
            ce_status="NONE", task_id="", analysis_id="", scanner_rc=124,
        )
        return

    out = (proc.stdout or "") + (proc.stderr or "")
    task_id = parse_ce_task_id(out)
    if not task_id and proc.returncode != 0:
        # the scanner itself failed (bad config / compile error / network error)
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-5:]
        module.fail_json(
            msg=f"sonar-scanner failed (rc={proc.returncode}): {_err_tail(detail)}",
            report_url=report_url, dashboard_url=report_url,
            project_key=p["project_key"], quality_gate_status="NONE",
            ce_status="NONE", task_id=task_id, analysis_id="",
            scanner_rc=proc.returncode,
        )
        return

    # 2) do not wait for the result: return task_id and let the caller query later
    if not p.get("wait"):
        module.exit_json(
            changed=False,
            msg=f"Scan submitted, task_id={task_id} (wait=false, quality gate not awaited)",
            report_url=report_url, dashboard_url=report_url,
            project_key=p["project_key"], quality_gate_status="NONE",
            ce_status="SUBMITTED", task_id=task_id, analysis_id="",
            scanner_rc=proc.returncode,
            conditions=[], failed_conditions=[], summary="Quality gate not awaited",
        )
        return

    # 3) poll the CE task and quality gate
    if not task_id:
        module.fail_json(
            msg="No CE task id found in the scanner output, cannot poll the quality gate "
                "(check scanner version/logs)",
            report_url=report_url, dashboard_url=report_url,
            project_key=p["project_key"], quality_gate_status="NONE",
            ce_status="NONE", task_id="", analysis_id="", scanner_rc=proc.returncode,
        )
        return

    poll = _wait_for_result(
        p["host_url"], p["token"], task_id, p["project_key"], p.get("branch") or "",
        int(p.get("poll_timeout") or 300), int(p.get("poll_interval") or 5),
    )
    qg = poll.get("quality_gate_status", "NONE")
    ce = poll.get("ce_status", "NONE")
    conditions = poll.get("conditions") or []
    summary = summarize_conditions(conditions) if conditions else f"Quality gate {qg}"

    base = dict(
        changed=False,
        report_url=report_url, dashboard_url=report_url,
        project_key=p["project_key"], quality_gate_status=qg,
        ce_status=ce, task_id=task_id,
        analysis_id=poll.get("analysis_id", ""), scanner_rc=proc.returncode,
        conditions=conditions,
        failed_conditions=[c for c in conditions if c.get("status") != "OK"],
        summary=summary,
    )
    if ce != "SUCCESS":
        module.fail_json(msg=f"CE task did not succeed: {ce}", **base)
        return
    if decide_failure(qg, p.get("fail_on") or "ERROR"):
        module.fail_json(
            msg=f"Quality gate failed ({qg}, fail_on={p.get('fail_on')}): {summary} -> {report_url}",
            **base,
        )
        return
    module.exit_json(
        msg=f"Scan finished, quality gate {qg} ({ce}): {summary} -> {report_url}", **base,
    )


def _err_tail(lines: list) -> str:
    if not lines:
        return "(no output)"
    return " | ".join(str(ln).strip() for ln in lines[-3:])[:400]


if __name__ == "__main__":
    main()
